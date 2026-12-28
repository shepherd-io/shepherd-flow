"""run_feishu 卡片事件分发单测 · Unit tests for _handle_card_action dispatch.

背景 · Background:
  run_feishu.py 模块级有重依赖（LLM / MemoryGate / WS Client），import 会超时，
  因此沿用 test_run_feishu_card_action.py 的 AST 提取技术（只提取被测函数本体）。

被测改造 · Dispatch under test:
  _handle_card_action 先查 value 里 `shepherd_action`：
  - 命中 → 走通用审批引擎（feishu_approval_adapter.parse_callback → engine.resolve）
  - 未命中 → 走旧 Story 删除审批逻辑（迁移前保持可用）

注意：本文件与 test_run_feishu_card_action.py 的 fake_db fixture 都会替换
sys.modules['shepherd.flow.db']，存在 sys.path 污染，必须单独跑本模块。
"""

import ast
import asyncio
import json
import sys
import time
import types
from pathlib import Path

import pytest

from src.shepherd.approval.adapters import FeishuApprovalAdapter
from src.shepherd.gateway import people_lookup

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

_FUNCTION_NAMES = [
    "_handle_card_action",
    "_handle_approval_engine_callback",
    "_resolve_approval_and_notify",
    "_is_operator_authorized",
    "_get_allowed_users",
    "_extract_callback_chat_id",
    "_remember_sender_name",
    "_display_name",
]


def _extract_functions(names):
    fns = [
        n for n in TREE.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ]
    mod = ast.Module(body=fns, type_ignores=[])
    ns = {
        "json": json,
        "print": print,
        # 审批时间 = 卡片回调到达时刻（_handle_approval_engine_callback 内 time.strftime）
        "time": time,
        # _handle_card_action 复用 FeishuApprovalAdapter._normalize_value（循环剥层）
        "FeishuApprovalAdapter": FeishuApprovalAdapter,
        # 名字缓存（v2）：_remember_sender_name / _display_name 引用共享 dict
        "_sender_name_cache": {},
        # 名字解析链（真源）：_display_name → resolve_display_name；
        # _resolve_approval_and_notify → decided_by_display（快照优先 + 实时解析）
        "resolve_display_name": people_lookup.display_name,
        "decided_by_display": people_lookup.decided_by_display,
    }
    exec(compile(mod, f"<rf:{names}>", "exec"), ns)
    return ns


_ns = _extract_functions(_FUNCTION_NAMES)
_handle_card_action = _ns["_handle_card_action"]
_handle_approval_engine_callback = _ns["_handle_approval_engine_callback"]
_resolve_approval_and_notify = _ns["_resolve_approval_and_notify"]
_is_operator_authorized = _ns["_is_operator_authorized"]
_get_allowed_users = _ns["_get_allowed_users"]
_extract_callback_chat_id = _ns["_extract_callback_chat_id"]
_remember_sender_name = _ns["_remember_sender_name"]
_display_name = _ns["_display_name"]
# 互相引用：函数 A 调用函数 B 时，从 __globals__ 解析
_handle_card_action.__globals__["_handle_approval_engine_callback"] = _handle_approval_engine_callback
# fire-and-forget 改造后：_handle_approval_engine_callback 需要授权检查 / chat 提取 / 共享 executor
_handle_approval_engine_callback.__globals__["_is_operator_authorized"] = _is_operator_authorized
_handle_approval_engine_callback.__globals__["_extract_callback_chat_id"] = _extract_callback_chat_id
_handle_approval_engine_callback.__globals__["_remember_sender_name"] = _remember_sender_name
_handle_approval_engine_callback.__globals__["_display_name"] = _display_name
_is_operator_authorized.__globals__["_get_allowed_users"] = _get_allowed_users
_get_allowed_users.__globals__["_profile_config"] = {}  # 未配置白名单 → 默认放行


class _FakeCardExecutor:
    """模拟共享 _CARD_EXECUTOR：记录 submit，不真正执行。"""

    def __init__(self):
        self.submitted = []

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))
        return None


_CARD_EXECUTOR = _FakeCardExecutor()
_handle_approval_engine_callback.__globals__["_CARD_EXECUTOR"] = _CARD_EXECUTOR
_handle_approval_engine_callback.__globals__["_run_resolve_background"] = (
    lambda cb: None  # fire-and-forget：submit 参数引用，fake executor 不真正执行
)


class _FakeReq:
    """模拟 ApprovalRequest（最小可用）."""

    def __init__(self, approval_id, status="pending", chat_id="oc_1"):
        self.id = approval_id
        self.status = status
        self.chat_id = chat_id

    def is_pending(self):
        return self.status == "pending"


class _FakeEngine:
    """模拟 ApprovalEngine：记录 resolve 调用."""

    def __init__(self, req=None):
        self._req = req
        self.resolved = []
        self.notify_sent = []

    def get(self, approval_id):
        return self._req

    async def resolve(self, approval_id, decision, decided_by="", decided_by_name="", **kwargs):
        self.resolved.append((approval_id, decision, decided_by, decided_by_name))
        if self._req is not None and self._req.id == approval_id:
            self._req.status = "approved" if decision == "approve" else "rejected"
        return decision == "approve"


class _FakeAdapter:
    """模拟 FeishuApprovalAdapter：parse_callback 走真实逻辑，send 记录."""

    def __init__(self):
        self.sent_resolved = []

    def parse_callback(self, raw):
        return FeishuApprovalAdapter().parse_callback(raw)

    async def send_approval_resolved(self, chat_id, req):
        self.sent_resolved.append((chat_id, req))


def _call_handle(action_value):
    """构造 raw payload 调用 _handle_card_action，注入 stub 全局."""
    engine = _FakeEngine()
    adapter = _FakeAdapter()

    def fake_run_async(coro, timeout=30, **kw):
        return asyncio.run(coro)

    _handle_card_action.__globals__.update({
        "feishu_approval_adapter": adapter,
        "approval_engine": engine,
        "_run_async": fake_run_async,
    })
    raw = {
        "event": {
            "type": "card.action.trigger",
            "action": {"value": action_value, "tag": "button"},
            "operator": {"open_id": "ou_user1"},
        }
    }
    _handle_card_action(raw)
    return engine, adapter


# ── 新分发：shepherd_action → 引擎 ──

class TestApprovalEngineDispatch:
    def test_dict_value_approve_routes_to_engine(self):
        """dict value（shepherd_action=approve）→ 引擎 resolve + 回执."""
        engine, adapter = _call_handle({
            "shepherd_action": "approve",
            "approval_id": "apv-new-1",
        })
        # 引擎未找到审批 → 打印 not found，不调 resolve（幂等保护）
        assert engine.resolved == []

    def test_dict_value_approve_resolves_when_found(self):
        """审批存在 → engine.resolve('apv-new-1', 'approve', decided_by='ou_user1')"""
        engine, adapter = _call_handle({
            "shepherd_action": "approve",
            "approval_id": "apv-new-2",
        })
        # 需要 engine.get 返回 pending 审批 —— 先注入再调用
        # （_call_handle 用空 engine；这里直接测 _resolve_approval_and_notify 逻辑）
        req = _FakeReq("apv-new-2")
        eng = _FakeEngine(req)
        adp = _FakeAdapter()
        _resolve_approval_and_notify.__globals__["approval_engine"] = eng
        _resolve_approval_and_notify.__globals__["feishu_approval_adapter"] = adp
        asyncio.run(_resolve_approval_and_notify(
            FeishuApprovalAdapter().parse_callback({
                "event": {
                    "action": {"value": {"shepherd_action": "approve", "approval_id": "apv-new-2"}},
                    "operator": {"open_id": "ou_user1"},
                }
            })
        ))
        assert eng.resolved == [("apv-new-2", "approve", "ou_user1", "ou_user1")]
        assert adp.sent_resolved == [], "v2: 不再发送复述消息（resolved card 已展示决策）"

    def test_str_value_routes_to_engine(self):
        """str value（JSON 字符串）→ 同样命中新分发."""
        engine, adapter = _call_handle(
            json.dumps({"shepherd_action": "reject", "approval_id": "apv-new-3"})
        )
        assert engine.resolved == []  # engine.get 返回 None → not found

    def test_double_encoded_str_value_routes_to_engine(self):
        """双重编码 str value（飞书 SDK 反序列化后 value 是转义 JSON 字符串）
        → 循环剥层 → 同样命中新分发（不再 invalid value type: str 丢弃）."""
        engine, adapter = _call_handle(
            json.dumps(json.dumps(
                {"shepherd_action": "approve", "approval_id": "apv-new-3b"}
            ))
        )
        assert engine.resolved == []  # engine.get 返回 None → not found
        # _FakeAdapter.parse_callback 走真实 FeishuApprovalAdapter.parse_callback
        # （含循环剥层）→ 校验 approve 被正确翻译，而不是被丢弃
        cb = adapter.parse_callback({
            "event": {
                "action": {"value": json.dumps(json.dumps(
                    {"shepherd_action": "approve", "approval_id": "apv-new-3b"}
                ))},
                "operator": {"open_id": "ou_user1"},
            }
        })
        assert cb is not None
        assert cb.approval_id == "apv-new-3b"
        assert cb.action == "approve"

    def test_reject_action_routes_to_engine(self):
        engine, adapter = _call_handle({
            "shepherd_action": "reject",
            "approval_id": "apv-new-4",
        })
        assert engine.resolved == []


# ── 旧逻辑：无 shepherd_action → Story 删除 ──

class TestLegacyStoryDeleteDispatch:
    @pytest.fixture
    def fake_db(self, monkeypatch):
        """替换 shepherd.flow.db 延迟 import（旧逻辑路径）. """
        db = types.ModuleType("shepherd.flow.db")

        def ensure_schema():
            pass

        def get_approval(approval_id):
            return None

        def update_approval_status(approval_id, status):
            pass

        def delete_issue(story_id):
            return True

        def get_issue(story_id):
            raise KeyError(story_id)

        db.ensure_schema = ensure_schema
        db.get_approval = get_approval
        db.update_approval_status = update_approval_status
        db.delete_issue = delete_issue
        db.get_issue = get_issue
        # 必须用 monkeypatch.setitem 而非直接赋值 —— 直接赋值会永久替换真实模块
        # 对象，污染同进程内后续所有 import shepherd.flow.* 的测试模块。
        monkeypatch.setitem(sys.modules, "shepherd", types.ModuleType("shepherd"))
        monkeypatch.setitem(sys.modules, "shepherd.flow", types.ModuleType("shepherd.flow"))
        monkeypatch.setitem(sys.modules, "shepherd.flow.db", db)
        return db

    def test_legacy_button_value_still_uses_old_logic(self, fake_db, capsys):
        """旧 story delete 卡片（button 值，无 shepherd_action）→ 走旧逻辑."""
        _call_handle({"approval_id": "apv-legacy-1", "button": "approve"})
        out = capsys.readouterr().out
        assert "approval not found: apv-legacy-1" in out
        assert "shepherd_action" not in out

    def test_legacy_str_value_still_uses_old_logic(self, fake_db, capsys):
        _call_handle(json.dumps({"approval_id": "apv-legacy-2", "button": "reject"}))
        out = capsys.readouterr().out
        assert "approval not found: apv-legacy-2" in out

    def test_missing_approval_id_still_guarded(self, fake_db, capsys):
        _call_handle({"button": "approve"})
        out = capsys.readouterr().out
        assert "missing approval_id" in out


# ── 源码断言 · Source-level assertions ──

def test_dispatch_order_shepherd_action_first():
    """_handle_card_action 中 shepherd_action 检查必须在旧逻辑之前."""
    body = SOURCE.split("def _handle_card_action")[1].split("def _handle_approval_engine_callback")[0]
    assert body.index("shepherd_action") < body.index("Story 删除审批")


# ── 0.8.0 · #213 M3：作用域按钮分发 / scope 透传 / 回执降级 ──

_PATTERN_KEY = "self_modify|python3|c|~/.shepherd/data|select"


def _scope_context(*, eligible=True, session_id="ses-1"):
    if not eligible:
        return {"eligible": False}
    return {
        "eligible": True,
        "pattern_key": _PATTERN_KEY,
        "pattern_label": "python3 c · ~/.shepherd/data · 只读查询",
        "category": "self_modify",
        "verb": "python3",
        "form": "c",
        "target": "~/.shepherd/data",
        "evidence": "select",
        "session_id": session_id,
        "profile": "muyangren",
    }


class _CtxReq(_FakeReq):
    """带 context / requester 的审批请求（scope 预算要看 context.scope）."""

    def __init__(self, approval_id, context):
        super().__init__(approval_id)
        self.action = "code.modify"
        self.requester = "agent:muyangren"
        self.context = json.dumps(context, ensure_ascii=False)

    def context_dict(self):
        return json.loads(self.context or "{}")


class _RecordingEngine(_FakeEngine):
    def __init__(self, req=None):
        super().__init__(req)
        self.resolve_kwargs = []

    async def resolve(self, approval_id, decision, decided_by="", decided_by_name="", **kwargs):
        self.resolve_kwargs.append(dict(kwargs))
        return await super().resolve(approval_id, decision, decided_by, decided_by_name, **kwargs)


def _card_raw(action_value):
    return {
        "event": {
            "type": "card.action.trigger",
            "action": {"value": action_value, "tag": "button"},
            "operator": {"open_id": "ou_user1"},
        }
    }


@pytest.mark.parametrize("shepherd_action", ["approve_once", "approve_session", "approve_always"])
def test_scope_action_ids_route_to_engine(shepherd_action, capsys):
    """§8.3：3 个新批准动作都进引擎分发（不是被丢弃 / 不算未知动作）."""
    engine, _adapter = _call_handle(
        {"shepherd_action": shepherd_action, "approval_id": f"apv-m3-{shepherd_action}"}
    )
    out = capsys.readouterr().out
    assert f"[approval] approval not found: apv-m3-{shepherd_action}" in out
    assert engine.resolved == []


@pytest.mark.parametrize(
    ("shepherd_action", "expected_scope"),
    [
        ("approve", "once"),
        ("approve_once", "once"),
        ("approve_session", "session"),
        ("approve_always", "always"),
        ("reject", "once"),
    ],
)
def test_resolve_receives_scope_from_callback(shepherd_action, expected_scope):
    """§8.3：callback.scope 透传 → engine.resolve(..., scope=…)（旧卡 approve ≡ once）."""
    req = _CtxReq("apv-m3-scope", {"scope": _scope_context()})
    eng = _RecordingEngine(req)
    _resolve_approval_and_notify.__globals__.update({
        "approval_engine": eng,
        "feishu_approval_adapter": _FakeAdapter(),
    })
    cb = FeishuApprovalAdapter().parse_callback(
        _card_raw({"shepherd_action": shepherd_action, "approval_id": "apv-m3-scope"})
    )
    asyncio.run(_resolve_approval_and_notify(cb))
    assert eng.resolve_kwargs[-1]["scope"] == expected_scope


def _callback_decision(shepherd_action, req):
    eng = _FakeEngine(req)
    _handle_approval_engine_callback.__globals__.update({
        "feishu_approval_adapter": _FakeAdapter(),
        "approval_engine": eng,
    })
    return _handle_approval_engine_callback(
        _card_raw({"shepherd_action": shepherd_action, "approval_id": req.id}),
        req.id,
    )


def test_card_receipt_scope_is_effective_scope():
    """§8.4 / §10.1：伪造 scope 的卡回执按**生效**作用域（引擎会降级的不能谎报）."""
    eligible = _CtxReq("apv-m3-r1", {"scope": _scope_context()})
    assert _callback_decision("approve_always", eligible)["scope"] == "always"
    assert _callback_decision("approve_session", eligible)["scope"] == "session"
    assert _callback_decision("approve", eligible)["scope"] == "once"

    ineligible = _CtxReq("apv-m3-r2", {"scope": _scope_context(eligible=False)})
    assert _callback_decision("approve_always", ineligible)["scope"] == "once"

    no_session = _CtxReq("apv-m3-r3", {"scope": _scope_context(session_id="")})
    assert _callback_decision("approve_session", no_session)["scope"] == "once"
    assert _callback_decision("approve_always", no_session)["scope"] == "always"
