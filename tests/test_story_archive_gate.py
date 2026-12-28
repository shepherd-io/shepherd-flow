"""归档闸门（智能体发起）· Archive gate — 验收单测（看板卡：归档闸门）.

事故：``story-b483744f`` —— 机制层自动建 Story（07:48:53），**4 秒后**（07:48:57）
模型 turn 1 就调 ``story_archive`` 把它归档了（``status=open``、**零进展**）。

裁定（三条，本文件逐条锁）：

1. **未完成**（``open`` / ``assigned`` / ``in_progress``）的 Story 被归档 ⇒ **必须进入授权**
2. **同一会话创建**（新鲜度窗口内）的 Story ⇒ 不得自动归档（**必须确认**）
3. 人类显式 ``/archive`` ⇒ 天然显式 ⇒ **放行**，但未完成要**提示**

0.4.1 / #305（撤销 037 卡 2 把 ``resolved`` 并入 ``UNFINISHED_STATUSES`` 的口径）：
状态分两类 —— **未完成**（``open`` / ``assigned`` / ``in_progress``）走上面的授权闸门；
**已交接**（``resolved`` / ``reviewed`` / ``accepted``）已交付给下游（Review / QA / 验收）
⇒ ``story_archive(action='archive')`` 不发卡、不归档，直接回报 ``status='handoff_pending'``
+ ``current_responsible``（当前负责方投影）。见本文件第 ⑤ 节。

判据实现：``shepherd.tools.issue_archive.archive_gate``（工具层闸门，只作用于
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


#: 审批卡决策人 ``ou_user`` 在身份账本里的 uid。
#:
#: 契约变更（#405 · 0.8.0）：归档回执 ``approved_by`` 写**规范人类 uid**（不再回显
#: 原始渠道键）；解析不到 ⇒ 留空。这里给 ``ou_user`` 落一条绑定（无链接 ⇒ 聊天 uid）。
APPROVER_UID = "0000000000000043"


@pytest.fixture
def engine(tmp_path):
    from shepherd.approval.engine import ApprovalEngine

    return ApprovalEngine(db_path=str(tmp_path / "approval.db"))


@pytest.fixture(autouse=True)
def archive_approver_ledger(tmp_path, monkeypatch):
    """#405 · 0.8.0：回执 approved_by 解析走身份账本（ou_user → 人类 uid）."""
    from shepherd.identity_store import IdentityStore

    identity_path = str(tmp_path / "identity.db")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", identity_path)
    with IdentityStore(identity_path) as store:
        store.create_identity("human", uid=APPROVER_UID, handle="archive-approver")
        store.bind("feishu", "open_id", "ou_user", APPROVER_UID)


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
        "INSERT INTO issues (id, title, status, created_at) "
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
        assert out["approved_by"] == APPROVER_UID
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
            "get_issue": flow_db.get_issue,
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


# ══ ⑤ 状态分两类：未完成 vs 已交接（0.4.1 / #305）════════════════════════


def _set_gate_policy(
    story_id: str,
    *,
    review: str = "inherit",
    qa: str = "inherit",
    reviewer_uid: str = "",
    qa_uid: str = "",
) -> None:
    """给 Story 设 Issue 级门禁开关 / 判定人槽位（复用现成的 review_policy 覆盖逻辑）."""
    conn = sqlite3.connect(flow_db.DB_PATH)
    conn.execute(
        "UPDATE issues SET review_policy = ?, qa_policy = ?, reviewer_uid = ?, qa_uid = ?"
        " WHERE id = ?",
        (review, qa, reviewer_uid, qa_uid, story_id),
    )
    conn.commit()
    conn.close()


def _archived_at(story_id: str) -> str:
    return flow_db.get_story(story_id).archived_at or ""


class TestStatusClasses:
    """状态集合与分类（纯函数口径）—— `resolved` 不再算「未完成」."""

    def test_status_sets_split(self):
        # 0.5.4 · #406：新增独立 reopen（打回待返工）⇒ 归未完成档（工作回到经办人手上）。
        assert sa.UNFINISHED_STATUSES == ("open", "assigned", "in_progress", "reopen")
        assert sa.HANDOFF_PENDING_STATUSES == ("resolved", "reviewed", "accepted")
        assert "resolved" not in sa.UNFINISHED_STATUSES
        assert set(sa.UNFINISHED_STATUSES).isdisjoint(sa.HANDOFF_PENDING_STATUSES)

    @pytest.mark.parametrize("status", ["resolved", "reviewed", "accepted"])
    def test_handoff_statuses_classify_as_handoff(self, status: str):
        assert sa.archive_status_class(status) == sa.ARCHIVE_CLASS_HANDOFF

    @pytest.mark.parametrize("status", ["open", "assigned", "in_progress", "reopen"])
    def test_unfinished_statuses_classify_as_unfinished(self, status: str):
        assert sa.archive_status_class(status) == sa.ARCHIVE_CLASS_UNFINISHED

    @pytest.mark.parametrize("status", ["done", "closed", "archived"])
    def test_settled_statuses_keep_existing_semantics(self, status: str):
        assert sa.archive_status_class(status) == sa.ARCHIVE_CLASS_SETTLED

    def test_assigned_still_hits_unfinished_gate(self):
        story = SimpleNamespace(status="assigned", created_at=_ts(180))
        assert sa.archive_gate(story) == [sa.GATE_UNFINISHED]

    def test_handoff_statuses_never_hit_any_gate(self):
        """已交接 ⇒ 任何新鲜度都不命中闸门（已交接优先于 fresh 窗口）."""
        for status in sa.HANDOFF_PENDING_STATUSES:
            for created_at in (_ts(0), _ts(180), ""):
                story = SimpleNamespace(status=status, created_at=created_at)
                assert sa.archive_gate(story) == [], (status, created_at)


class TestHandoffPendingArchive:
    """已交接（resolved / reviewed / accepted）⇒ 不发卡、不归档，回报交接待办."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["resolved", "reviewed", "accepted"])
    @pytest.mark.parametrize("age", [120, 0])
    async def test_handoff_returns_handoff_pending_without_card_or_archive(
        self, flow_env, gate_env, status: str, age: int, capsys
    ):
        story_id = f"story-{status}-{age}"
        _mk_story(story_id, status, age_minutes=age)

        out = json.loads(await sa.handler(story_id=story_id, action="archive"))

        with capsys.disabled():
            print(f"\n[⑤ 已交接] {status} / 建于 {age} 分钟前 ⇒ 工具返回：")
            print(json.dumps(out, ensure_ascii=False, indent=2))

        assert out["status"] == "handoff_pending"
        assert out["archived"] is False
        assert out["story_id"] == story_id
        assert out["story_status"] == status
        assert out["current_responsible"]["kind"] in ("user", "role", "none")
        assert out["message"] and "未完成" not in out["message"]
        assert gate_env.sent == [], "已交接不该弹 P0 授权卡"
        assert gate_env.engine.list_pending(sa.ACTION_ARCHIVE) == [], "不得创建 approval 请求"
        assert _status(story_id) == status, "不得改 Story 状态"
        assert _archived_at(story_id) == "", "不得写归档字段"

    @pytest.mark.asyncio
    async def test_resolved_without_gate_awaits_human_acceptance(self, flow_env, gate_env):
        """无生效门禁 ⇒ 当前负责方 = 完成确认人（human_owner 投影），不编造下游角色."""
        _mk_story("story-resolved-nogate", "resolved", age_minutes=120)
        out = json.loads(await sa.handler(story_id="story-resolved-nogate", action="archive"))
        assert out["status"] == "handoff_pending"
        assert out["current_responsible"] == {"kind": "role", "role": "human_owner"}
        assert "人类验收人" in out["message"]

    @pytest.mark.asyncio
    async def test_resolved_with_review_gate_points_to_reviewer(self, flow_env, gate_env):
        """resolved + review 生效 ⇒ current_responsible 指向 reviewer_uid."""
        _mk_story("story-resolved-review", "resolved", age_minutes=120)
        _set_gate_policy("story-resolved-review", review="require", reviewer_uid="agent-reviewer")
        out = json.loads(await sa.handler(story_id="story-resolved-review", action="archive"))
        assert out["status"] == "handoff_pending"
        assert out["current_responsible"] == {
            "kind": "user",
            "uid": "agent-reviewer",
            "role": "reviewer",
        }
        assert "评审判定人" in out["message"] and "agent-reviewer" in out["message"]
        assert gate_env.sent == []
        assert _status("story-resolved-review") == "resolved"

    @pytest.mark.asyncio
    async def test_reviewed_with_qa_gate_points_to_qa(self, flow_env, gate_env):
        """reviewed + QA 生效 ⇒ current_responsible 指向 qa_uid."""
        _mk_story("story-reviewed-qa", "reviewed", age_minutes=120)
        _set_gate_policy("story-reviewed-qa", qa="require", qa_uid="agent-qa")
        out = json.loads(await sa.handler(story_id="story-reviewed-qa", action="archive"))
        assert out["status"] == "handoff_pending"
        assert out["current_responsible"] == {"kind": "user", "uid": "agent-qa", "role": "qa"}
        assert "质检判定人" in out["message"] and "agent-qa" in out["message"]
        assert gate_env.sent == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", ["open", "assigned", "in_progress"])
    async def test_unfinished_statuses_still_require_authorization(
        self, flow_env, monkeypatch, status: str
    ):
        """未完成三态（含 assigned）仍走授权闸门（无通道 ⇒ 即时拒绝）."""
        monkeypatch.setattr(sa, "_engine", None)
        monkeypatch.setattr(sa, "_adapter", None)
        monkeypatch.setattr(sa, "_chat_id", "")
        story_id = f"story-unfin-{status}"
        _mk_story(story_id, status, age_minutes=120)
        out = json.loads(await sa.handler(story_id=story_id, action="archive"))
        assert out["status"] == "denied"
        assert out["gate"] == [sa.GATE_UNFINISHED]
        assert _status(story_id) == status

    @pytest.mark.asyncio
    async def test_done_and_closed_keep_existing_semantics(self, flow_env, gate_env):
        """done / closed 既有归档语义不回退（不因状态分类而放宽）.

        - ``done``（非新鲜）⇒ 既有自动归档（不发卡）；
        - ``closed``：既不属于「未完成」也不属于「已交接」⇒ 走既有归档口径
          （``lifecycle_actions.archive_issue``：非 ``done`` 需人类授权）——
          不经本卡的归档闸门、也不弹闸门授权卡。
        """
        _mk_story("story-old-done2", "done", age_minutes=180)
        out = json.loads(await sa.handler(story_id="story-old-done2", action="archive"))
        assert out["status"] == "archived", out
        assert _status("story-old-done2") == "archived"
        assert "gate" not in out

        _mk_story("story-old-closed", "closed", age_minutes=180)
        out2 = json.loads(await sa.handler(story_id="story-old-closed", action="archive"))
        assert out2["status"] == "denied"
        assert out2["error"] == "human_authorization_required"
        assert "gate" not in out2, "closed 不经归档闸门（既有语义，非本卡判据）"
        assert _status("story-old-closed") == "closed"
        assert gate_env.sent == []

    def test_gateway_wires_resolve_focus_release(self):
        """网关必须把「resolve 成功 ⇒ 解绑当前会话焦点」接上（#305 根因）."""
        src = RUN_FEISHU.read_text(encoding="utf-8")
        assert "set_resolve_callbacks as story_flow_set_resolve_callbacks" in src
        assert "story_flow_set_resolve_callbacks(_unbind_fn_wrapper, _get_story_wrapper)" in src
