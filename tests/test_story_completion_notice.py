"""0.5.0 · #310：验收通过后的完成提示（非审批 · 不自动归档）· Completion notice.

真源：`docs/design/work-item-status-and-roles.md` §3.1 / §3.4；
`docs/design/ack-and-status.md` §2.8「完成提示卡（0.5.0 · #310）」。

验收逐条对应：

1. **人工验收通过进入 `done` 后发一次完成提示** —— `apply_acceptance_decision`
   只在这次确认**真的**把 Issue 推进到 `done`（`changed=True`）时回传
   `notify_done=True` + `done_notify` 信号（**它自己不投递**：卡片回调线程只做
   解析/校验/调度）；网关后台执行路径 `_resolve_approval_and_notify` 在 approval
   resolve 成功之后再发（顺序 resolve → notice）。幂等重放 / 打回不发。卡片用
   `story_card.completed_form()`（验收通过 + 下一步归档），去重走 `story_card`
   LRU（`EVENT_DONE`）。
2. **不是第二张审批卡** —— 不打开 approval、不弹验收授权卡、不要归档授权；
   `_send_story_advance_notify` 的 `kind="completed"` 早退语义保持不变。
3. **不自动归档** —— `done` 后 `issues.archived_at` 保持 NULL；显式 `story_archive`
   仍可用（`archived_from_status='done'`）。
4. **卡片失败回落** —— 无富形态入口 ⇒ 回落框架事件文本（`story.completed_notice`）。
5. **回调线程不阻塞** —— 验收卡回调只把 `done_notify` 信号交给 `_CARD_EXECUTOR`，
   不在同步路径里调任何投递函数；投递失败不影响已经落地的验收结果。

全部用临时库，不碰生产 `flow.db`；不 import `run_feishu`（会起 WS），用 AST 提取。
"""

from __future__ import annotations

import ast
import asyncio
import sqlite3
import types
import uuid
from pathlib import Path

import _flow_foundation_db as fx
import pytest

from shepherd.flow import commands, subjects
from shepherd.flow import db as flow_db
from shepherd.flow import lifecycle_actions as la
from shepherd.gateway import story_card
from shepherd.locales import LocaleManager
from shepherd.tools import issue_flow

PRJ = "prj-310"
HUMAN = "human-owner"
DEV = "agent-dev"
REPO_ROOT = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO_ROOT / "src/shepherd/gateway/run_feishu.py"


class Env:
    def __init__(self, conn: sqlite3.Connection, path: str) -> None:
        self.conn = conn
        self.path = path

    def issue(
        self,
        *,
        status: str = "resolved",
        policy: str = la.lifecycle_policy.COMPLETION_POLICY_HUMAN_CONFIRM,
        assignee: str = DEV,
        owner: str = HUMAN,
        title: str = "验收提示测试需求",
    ) -> str:
        iid = f"story-{uuid.uuid4().hex[:8]}"
        self.conn.execute(
            "INSERT INTO issues (id, title, status, assignee, owner, project_id,"
            " completion_policy, revision, flow)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, 0, 'coding-flow')",
            (iid, title, status, assignee, owner, PRJ, policy),
        )
        self.conn.commit()
        return iid

    def row(self, issue_id: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        assert row is not None, issue_id
        return row


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    path = tmp_path / "flow-310.db"
    conn = fx.make_db(path)
    fx.add_project(conn, PRJ)
    fx.add_account(conn, HUMAN, kind="human")
    fx.add_account(conn, DEV, owner_uid=HUMAN)
    fx.bind_agent(DEV, HUMAN)
    fx.add_member(conn, HUMAN, "owner", project_id=PRJ)
    fx.add_member(conn, DEV, "developer", project_id=PRJ)
    monkeypatch.setattr(flow_db, "DB_PATH", str(path))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(path), raising=False)
    yield Env(conn, str(path))
    conn.close()


class _Bomb:
    """审批引擎 / 适配器哨兵：任何访问都炸 —— 证明完成提示不碰审批。"""

    def __getattr__(self, name):
        raise AssertionError(f"completion notice must not touch approval ({name})")


class _Req:
    def __init__(self, story_id: str, confirmer: str, chat_id: str = "oc_accept_chat") -> None:
        self.id = "apv-accept-310"
        self.action = issue_flow.ACTION_COMPLETE
        self.chat_id = chat_id
        self.status = "pending"
        self._ctx = {"story_id": story_id, "confirmer": confirmer}

    def is_pending(self) -> bool:
        return self.status == "pending"

    def context_dict(self) -> dict:
        return dict(self._ctx)


# ══════════════════════════════════════════════════════════════════════════
# ① 验收通过 → 完成提示信号恰好一次；archived_at 为空；不碰审批
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_approve_signals_notify_once_keeps_archived_at_null(env, monkeypatch):
    iid = env.issue()
    monkeypatch.setattr(issue_flow, "_approval_engine", _Bomb())
    monkeypatch.setattr(issue_flow, "_approval_adapter", _Bomb())

    req = _Req(iid, HUMAN)
    applied = issue_flow.apply_acceptance_decision(req, "approve")

    assert applied["ok"] is True, applied
    assert applied["outcome"] == "approved"
    # 完成提示**信号**（不是投递）：调用方拿 story_id / chat_id / confirmer
    assert applied["notify_done"] is True
    assert applied["done_notify"] == {
        "story_id": iid,
        "chat_id": "oc_accept_chat",
        "confirmer": HUMAN,
    }

    row = env.row(iid)
    assert row["status"] == "done"
    # ② done ≠ archived：archived_at 保持 NULL（不自动归档）
    assert row["archived_at"] in (None, "")

    # 恰好一次：同一条验收幂等重放（verify 仍成功、changed=False）不再给信号
    second = issue_flow.apply_acceptance_decision(req, "approve")
    assert second["ok"] is True and second["outcome"] == "approved"
    assert second["notify_done"] is False
    assert second["done_notify"] is None
    assert env.row(iid)["archived_at"] in (None, "")


def test_acceptance_reject_does_not_notify(env):
    iid = env.issue()
    applied = issue_flow.apply_acceptance_decision(_Req(iid, HUMAN), "reject")
    assert applied["ok"] is True
    assert applied["outcome"] == "reworked"
    assert applied["notify_done"] is False
    assert applied["done_notify"] is None
    assert env.row(iid)["status"] == "in_progress"
    assert env.row(iid)["archived_at"] in (None, "")


def test_idempotent_changed_false_does_not_notify(env, monkeypatch):
    """verify 成功但 changed=False（幂等重放）⇒ 不发完成提示信号。"""
    iid = env.issue()
    monkeypatch.setattr(
        issue_flow,
        "_verify_after_approval",
        lambda *a, **kw: types.SimpleNamespace(
            ok=True,
            code="",
            data={"changed": False, "status": "done", "message": "idempotent"},
        ),
    )
    applied = issue_flow.apply_acceptance_decision(_Req(iid, HUMAN), "approve")
    assert applied["ok"] is True
    assert applied["notify_done"] is False
    assert applied["done_notify"] is None


# ══════════════════════════════════════════════════════════════════════════
# ② 显式 story_archive 仍可用（done 之后）
# ══════════════════════════════════════════════════════════════════════════


def test_explicit_story_archive_still_works_after_done(env):
    iid = env.issue()
    req = _Req(iid, HUMAN)
    applied = issue_flow.apply_acceptance_decision(req, "approve")
    assert applied["ok"] is True and applied["notify_done"] is True
    assert env.row(iid)["status"] == "done"
    assert env.row(iid)["archived_at"] in (None, "")

    cred = subjects.Credential(uid=HUMAN, verified=True)
    archived = commands.archive(cred, story_id=iid, reason="验收后收口", conn=env.conn)
    assert archived.ok is True, archived
    row = env.row(iid)
    assert row["status"] == "archived"
    assert row["archived_from_status"] == "done"
    assert str(row["archived_at"] or "").strip() != ""
    # 归档之后重放验收 ⇒ 不再给完成提示信号（不重发）
    assert issue_flow.apply_acceptance_decision(req, "approve")["notify_done"] is False


# ══════════════════════════════════════════════════════════════════════════
# ③ run_feishu：完成提示卡投递 / 去重 / 回落 / 不碰审批
# ══════════════════════════════════════════════════════════════════════════

_FUNCS = ("_deliver_story_card", "_completed_notify_chat_id", "_send_story_completed_notify")


class _FakeRichAdapter:
    def __init__(self) -> None:
        self.rich: list[tuple] = []

    async def send_rich(self, chat_id, form, reply_to="", reply_in_thread=True):
        self.rich.append((chat_id, form, reply_to))
        return types.SimpleNamespace(success=True)


class _NoRichAdapter:
    pass


def _load_notify(monkeypatch, *, adapter, chat_ids=("oc_bound_chat",), issue=None):
    """AST 提取 run_feishu 的三个函数（不 import 真模块：会起 WS）。"""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    picked = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in _FUNCS
    ]
    assert [n.name for n in picked] == list(_FUNCS), [n.name for n in picked]

    delivered: list[tuple] = []

    def fake_deliver_out(chat_id, message, *, kind=None, **_kw):
        delivered.append((chat_id, message, kind))
        return True

    issue_obj = issue or types.SimpleNamespace(title="验收提示测试需求", flow="coding-flow")
    ns: dict = {
        "story_card": story_card,
        "adapter": adapter,
        "print": print,
        "asyncio": asyncio,
        "_run_async": lambda coro: asyncio.run(coro),
        "_story_card_anchor": lambda chat_id: "",
        "flow_db": types.SimpleNamespace(get_issue_opt=lambda sid: issue_obj),
        "reporter": types.SimpleNamespace(
            operator_name="测试智能体",
            agent="",
            locales=LocaleManager("zh"),
        ),
        "_chat_ids_for_story": lambda story_id: list(chat_ids),
        "_deliver_out": fake_deliver_out,
        "KIND_FRAMEWORK_EVENT": "framework_event",
    }
    module = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(RUN_FEISHU), "exec"), ns)  # noqa: S102
    return ns, delivered


def test_completion_notice_sends_completed_form_once_to_acceptance_chat(monkeypatch):
    story_card.reset_dedup()
    adapter = _FakeRichAdapter()
    ns, delivered = _load_notify(monkeypatch, adapter=adapter)
    iid = "story-31001"

    ns["_send_story_completed_notify"](iid, {"chat_id": "oc_accept_chat", "confirmer": HUMAN})

    assert len(adapter.rich) == 1
    chat_id, form, _reply_to = adapter.rich[0]
    assert chat_id == "oc_accept_chat"  # 优先发往验收卡所在的人类会话
    assert form.title == "✅ 验收通过"
    assert form.status == "ok"
    assert form.fields == {
        "执行流程": "coding-flow",
        "结果": "验收通过（done）",
        "下一步": "归档以结束话题",
    }
    assert delivered == []  # 卡片成功 ⇒ 不回落文本

    # 同一 Issue 再次触发（重复回调 / 网络重投）⇒ 去重闸拦住，不再发第二张
    ns["_send_story_completed_notify"](iid, {"chat_id": "oc_accept_chat", "confirmer": HUMAN})
    assert len(adapter.rich) == 1


def test_completion_notice_falls_back_to_bound_chat_and_framework_text(monkeypatch):
    story_card.reset_dedup()
    adapter = _NoRichAdapter()
    ns, delivered = _load_notify(
        monkeypatch, adapter=adapter, chat_ids=("oc_bound_chat",)
    )
    iid = "story-31002"

    ns["_send_story_completed_notify"](iid, {"confirmer": HUMAN})

    assert len(delivered) == 1
    chat_id, message, kind = delivered[0]
    assert chat_id == "oc_bound_chat"  # 无验收卡会话 ⇒ 回退到绑定的会话
    assert kind == "framework_event"
    assert "验收通过" in message and iid in message


def test_completion_notice_never_sends_approval_or_acceptance_card():
    """源码守卫：完成提示路径不打开 approval / 不发验收授权卡 / 不归档。"""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    func = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_send_story_completed_notify"
    )
    names = {n.id for n in ast.walk(func) if isinstance(n, ast.Name)}
    attrs = {n.attr for n in ast.walk(func) if isinstance(n, ast.Attribute)}
    called = names | attrs
    for forbidden in (
        "request_acceptance_card",
        "set_approval_context",
        "approval_engine",
        "approval_adapter",
        "archive_issue",
        "archived_form",
    ):
        assert forbidden not in called, forbidden
    # 卡片是唯一出口：completed_form 必被调用
    assert "completed_form" in attrs
    # 完成提示不再经 issue_flow 的回调注入（apply_acceptance_decision 只回传信号）：
    # 源码里不得再有任何 done-callback 注入接线。
    src = RUN_FEISHU.read_text(encoding="utf-8")
    assert "set_done_callbacks" not in src

    # 2026-12-02 的旧语义保持不变：advance 通知对 kind="completed" 仍早退
    advance = next(
        n
        for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_send_story_advance_notify"
    )
    early = [
        n
        for n in ast.walk(advance)
        if isinstance(n, ast.If)
        and isinstance(n.test, ast.Compare)
        and isinstance(n.test.left, ast.Name)
        and n.test.left.id == "kind"
    ]
    assert early, "advance 通知对 kind=completed 的早退必须保留"
    assert any(
        isinstance(stmt, ast.Return)
        for if_node in early
        for stmt in if_node.body
    )


# ══════════════════════════════════════════════════════════════════════════
# ④ 卡片回调线程只调度、不投递；投递顺序 resolve → notice（后台路径）
# ══════════════════════════════════════════════════════════════════════════

_CALLBACK_FUNCS = (
    "_remember_sender_name",
    "_display_name",
    "_get_allowed_users",
    "_is_operator_authorized",
    "_extract_callback_chat_id",
    "_handle_approval_engine_callback",
)


class _RecordingExecutor:
    """模拟 _CARD_EXECUTOR：记录 submit，不真正执行（证明只调度）。"""

    def __init__(self) -> None:
        self.submitted: list[tuple] = []

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))


class _Callback:
    def __init__(self, approval_id: str, action: str = "approve", decided_by: str = HUMAN) -> None:
        self.approval_id = approval_id
        self.action = action
        self.decided_by = decided_by


class _ParseAdapter:
    def __init__(self, callback: _Callback) -> None:
        self._callback = callback

    def parse_callback(self, raw):
        return self._callback


class _Engine:
    def __init__(self, req) -> None:
        self._req = req

    def get(self, approval_id: str):
        return self._req if approval_id == self._req.id else None


def _callback_raw(approval_id: str, *, operator: str = HUMAN, chat_id: str = "oc_accept_chat") -> dict:
    return {
        "event": {
            "type": "card.action.trigger",
            "action": {"value": {"shepherd_action": "approve", "approval_id": approval_id}},
            "operator": {"open_id": operator},
            "context": {"open_chat_id": chat_id},
        }
    }


def _load_callback_path(*, req, callback, executor, apply_fn, send_bomb):
    """AST 提取验收卡回调链（不 import run_feishu：会起 WS）。"""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    picked = [
        n
        for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in _CALLBACK_FUNCS
    ]
    assert [n.name for n in picked] == list(_CALLBACK_FUNCS), [n.name for n in picked]
    ns: dict = {
        "print": print,
        "time": types.SimpleNamespace(
            strftime=lambda fmt, tt: "2026-12-23 03:00", localtime=lambda: None
        ),
        "feishu_approval_adapter": _ParseAdapter(callback),
        "approval_engine": _Engine(req),
        "story_flow_apply_acceptance_decision": apply_fn,
        "_CARD_EXECUTOR": executor,
        "_run_resolve_background": "resolve-background-fn",
        # 投递炸弹：若同步路径真的调它 ⇒ 立刻炸（证明"只调度不发送"）
        "_send_story_completed_notify": send_bomb,
        "_profile_config": {},
        "_sender_name_cache": {},
        "resolve_display_name": lambda open_id, chat_id="", cache=None, deep=True: "验收人",
    }
    module = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(RUN_FEISHU), "exec"), ns)  # noqa: S102
    return ns


def test_acceptance_callback_schedules_only_and_never_sends_synchronously(env, monkeypatch):
    """卡片回调线程：只调度（提交 _CARD_EXECUTOR）⇒ 不在同步路径里投递完成提示。"""
    from shepherd.gateway import feishu_identity

    monkeypatch.setattr(
        feishu_identity,
        "resolve_sender_id",
        lambda sender_id, allow_create=False, **_kw: types.SimpleNamespace(uid=""),
    )
    iid = env.issue()
    req = _Req(iid, HUMAN)
    callback = _Callback(req.id)
    executor = _RecordingExecutor()

    def _bomb(*_a, **_kw):
        raise AssertionError(
            "callback path must not deliver the completion notice synchronously"
        )

    ns = _load_callback_path(
        req=req,
        callback=callback,
        executor=executor,
        apply_fn=issue_flow.apply_acceptance_decision,  # 真函数（临时库）
        send_bomb=_bomb,
    )
    result = ns["_handle_approval_engine_callback"](_callback_raw(req.id), req.id)

    assert result is not None and result["decision"] == "approve"
    # 验收结果在同步路径落地（verify 已跑），但完成提示只把信号交给后台任务
    assert env.row(iid)["status"] == "done"
    assert len(executor.submitted) == 1, "resolve 必须提交后台执行"
    fn, args, _kwargs = executor.submitted[0]
    assert fn == "resolve-background-fn"
    assert args[0] is callback
    assert args[1] == {
        "story_id": iid,
        "chat_id": "oc_accept_chat",
        "confirmer": HUMAN,
    }


def test_acceptance_callback_does_not_forward_signal_when_rejected(env, monkeypatch):
    """打回（reject）⇒ 信号为假，后台任务拿到的 done_notify 是 None。"""
    from shepherd.gateway import feishu_identity

    monkeypatch.setattr(
        feishu_identity,
        "resolve_sender_id",
        lambda sender_id, allow_create=False, **_kw: types.SimpleNamespace(uid=""),
    )
    iid = env.issue()
    req = _Req(iid, HUMAN)
    callback = _Callback(req.id, action="reject")
    executor = _RecordingExecutor()

    def _bomb(*_a, **_kw):
        raise AssertionError("reject path must not deliver a completion notice")

    ns = _load_callback_path(
        req=req,
        callback=callback,
        executor=executor,
        apply_fn=issue_flow.apply_acceptance_decision,
        send_bomb=_bomb,
    )
    result = ns["_handle_approval_engine_callback"](_callback_raw(req.id), req.id)

    assert result is not None and result["decision"] == "reject"
    assert env.row(iid)["status"] == "in_progress"
    assert len(executor.submitted) == 1
    _fn, args, _kwargs = executor.submitted[0]
    assert args[1] is None, "打回不得把完成提示信号交给后台"


class _OrderEngine:
    """记录 resolve / notice 的先后顺序；可控制 resolve 的成败。"""

    def __init__(self, req, events, *, raises=False, final_status="approved"):
        self._req = req
        self._events = events
        self._raises = raises
        self._final_status = final_status

    def get(self, approval_id: str):
        return self._req

    async def resolve(self, approval_id, decision, decided_by="", decided_by_name=""):
        self._events.append("resolve")
        if self._raises:
            raise RuntimeError("resolve boom")
        if self._final_status is not None:
            self._req.status = self._final_status
        return decision == "approve"


def _load_resolve_path(*, engine, events, notice_raises=False):
    """AST 提取 _resolve_approval_and_notify（后台执行路径）并注入记录替身。"""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    fn = next(
        n
        for n in tree.body
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "_resolve_approval_and_notify"
    )
    notices: list[tuple] = []

    def fake_notice(story_id, data):
        events.append("notice")
        if notice_raises:
            raise RuntimeError("notice delivery boom")
        notices.append((story_id, data))

    ns: dict = {
        "print": print,
        "approval_engine": engine,
        "decided_by_display": lambda *a, **kw: "验收人",
        "_sender_name_cache": {},
        "_send_story_completed_notify": fake_notice,
    }
    module = ast.Module(body=[fn], type_ignores=[])
    ast.fix_missing_locations(module)
    exec(compile(module, str(RUN_FEISHU), "exec"), ns)  # noqa: S102
    return ns["_resolve_approval_and_notify"], notices


_DONE_NOTIFY = {"story_id": "story-31001", "chat_id": "oc_accept_chat", "confirmer": HUMAN}


def test_background_path_sends_notice_after_resolve():
    events: list[str] = []
    req = _Req("story-31001", HUMAN)
    engine = _OrderEngine(req, events)
    resolve, notices = _load_resolve_path(engine=engine, events=events)

    asyncio.run(resolve(_Callback(req.id), dict(_DONE_NOTIFY)))

    assert events == ["resolve", "notice"], "顺序必须是 resolve → notice"
    assert notices == [
        ("story-31001", {"chat_id": "oc_accept_chat", "confirmer": HUMAN})
    ]


def test_background_path_skips_notice_when_resolve_fails():
    events: list[str] = []
    req = _Req("story-31001", HUMAN)
    engine = _OrderEngine(req, events, raises=True)
    resolve, notices = _load_resolve_path(engine=engine, events=events)

    asyncio.run(resolve(_Callback(req.id), dict(_DONE_NOTIFY)))

    assert events == ["resolve"], "resolve 抛错 ⇒ 不发完成提示"
    assert notices == []


def test_background_path_skips_notice_when_approval_not_approved():
    events: list[str] = []
    req = _Req("story-31001", HUMAN)
    engine = _OrderEngine(req, events, final_status="timeout")
    resolve, notices = _load_resolve_path(engine=engine, events=events)

    asyncio.run(resolve(_Callback(req.id), dict(_DONE_NOTIFY)))

    assert events == ["resolve"]
    assert notices == []


def test_background_path_without_signal_sends_nothing():
    events: list[str] = []
    req = _Req("story-31001", HUMAN)
    engine = _OrderEngine(req, events)
    resolve, notices = _load_resolve_path(engine=engine, events=events)

    asyncio.run(resolve(_Callback(req.id), None))

    assert events == ["resolve"]
    assert notices == []


def test_background_path_notice_failure_does_not_raise():
    """投递失败只记日志：已经落地的验收结果不受影响。"""
    events: list[str] = []
    req = _Req("story-31001", HUMAN)
    engine = _OrderEngine(req, events)
    resolve, notices = _load_resolve_path(engine=engine, events=events, notice_raises=True)

    asyncio.run(resolve(_Callback(req.id), dict(_DONE_NOTIFY)))  # 不抛

    assert events == ["resolve", "notice"]
    assert notices == []
