"""卡片回调修复单测 · Unit tests for Feishu card.action.trigger callback fix.

背景 · Background:
  run_feishu.py 模块级有重依赖（LLM / MemoryGate / WS Client），import 会超时，
  因此这里用 AST 只提取被测函数本体，避免触发网关启动。

被测修复 · Fixes under test:
  A. 注册 p2.card.action.trigger 事件处理器（handler 链源码断言）
  B. _handle_card_action 的 value 兼容 dict / str 两种类型
  C. operator 路径修正 operator.operator_id.open_id -> operator.open_id
  D. 卡片回调 fire-and-forget：_handle_approval_engine_callback 只做
     解析+校验+调度（提交共享 executor），立即返回，不阻塞 ws 事件循环
  E. 权限校验：操作者 open_id 授权 + 回调 chat 与审批请求 chat 匹配
  F. resolved card：on_card_action 返回带决策结果的更新卡片
"""
import ast
import json
import re
import sys
import time
import types
from pathlib import Path

import pytest

from src.shepherd.approval.adapters import FeishuApprovalAdapter as _RealFeishuApprovalAdapter
from src.shepherd.gateway import people_lookup as _people_lookup

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _extract_function(name: str, extra_ns: dict | None = None):
    """从 run_feishu.py 源码提取指定函数定义，返回可调用的函数对象。"""
    fn = next(
        (n for n in TREE.body if isinstance(n, ast.FunctionDef) and n.name == name),
        None,
    )
    if fn is None:
        raise NameError(f"function {name} not found in {RUN_FEISHU}")
    mod = ast.Module(body=[fn], type_ignores=[])
    ns = {
        "json": json,
        "print": print,
        "time": time,
        "asyncio": _FakeAsyncio,
        "concurrent": types.SimpleNamespace(
            futures=types.SimpleNamespace(ThreadPoolExecutor=_FakeExecutor)
        ),
        "P2CardActionTriggerResponse": _FakeResponse,
        "P2CardActionTrigger": _FakeTrigger,
        "LarkJSON": _FakeLarkJSON,
        "CallBackCard": _FakeCallBackCard,
        "threading": types.SimpleNamespace(Event=_FakeEvent, Lock=_FakeLock),
        **(extra_ns or {}),
    }
    exec(compile(mod, f"<rf:{name}>", "exec"), ns)
    return ns[name]


class _FakeLarkJSON:
    @staticmethod
    def marshal(data):
        if hasattr(data, "_raw"):
            return json.dumps(data._raw)
        return json.dumps(data)


class _FakeTrigger:
    """模拟 P2CardActionTrigger：持有原始 payload。"""

    def __init__(self, raw: dict):
        self._raw = raw


class _FakeResponse:
    """模拟 P2CardActionTriggerResponse。"""

    def __init__(self, d=None):
        self.toast = None
        self.card = None


class _FakeCallBackCard:
    """模拟 CallBackCard：type + data。"""

    def __init__(self):
        self.type = None
        self.data = None


class _FakeAsyncio:
    """模拟 asyncio 模块（仅提取所需符号）。"""

    @staticmethod
    def run(coro):
        if hasattr(coro, "_run_impl"):
            return coro._run_impl()
        raise RuntimeError("_FakeAsyncio.run called with non-fake coroutine")


class _FakeEvent:
    def __init__(self):
        self._set = False

    def set(self):
        self._set = True

    def wait(self, timeout=None):
        return self._set


class _FakeLock:
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _FakeExecutor:
    """模拟 ThreadPoolExecutor：submit 记录调用，不真正执行。"""

    instances = []

    def __init__(self, *args, **kwargs):
        self.submitted = []
        _FakeExecutor.instances.append(self)

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))
        return None


# ── 提取被测函数 ──────────────────────────────
# _handle_card_action 复用 FeishuApprovalAdapter._normalize_value（循环剥层）→ 注入真实适配器
_handle_card_action = _extract_function(
    "_handle_card_action",
    {"FeishuApprovalAdapter": _RealFeishuApprovalAdapter},
)
_handle_approval_engine_callback = _extract_function("_handle_approval_engine_callback")
_on_card_action = _extract_function("on_card_action")
_is_operator_authorized = _extract_function("_is_operator_authorized", {"_get_allowed_users": None})
_get_allowed_users = _extract_function("_get_allowed_users")
_extract_callback_chat_id = _extract_function("_extract_callback_chat_id")

# 名字缓存辅助（v2）：_handle_approval_engine_callback 调用
# _remember_sender_name / _display_name（引用共享 _sender_name_cache）
_sender_name_cache: dict = {}
_remember_sender_name = _extract_function(
    "_remember_sender_name", {"_sender_name_cache": _sender_name_cache}
)
_display_name = _extract_function(
    "_display_name",
    {
        "_sender_name_cache": _sender_name_cache,
        # 解析链真源：缓存 → 成员缓存主键读 → resolve_person → 掩码。
        # （不是 stub：链路本体就在这里跑；运行时库由各用例按需指到 tmp 路径。）
        "resolve_display_name": _people_lookup.display_name,
    },
)

# on_card_action 内部调用 _handle_card_action + CallBackCard + adapter
_on_card_action.__globals__["_handle_card_action"] = _handle_card_action
# _handle_card_action 内部调用 _handle_approval_engine_callback
_handle_card_action.__globals__["_handle_approval_engine_callback"] = _handle_approval_engine_callback
# _handle_approval_engine_callback 内部调用 _is_operator_authorized / _extract_callback_chat_id
_handle_approval_engine_callback.__globals__["_is_operator_authorized"] = _is_operator_authorized
_handle_approval_engine_callback.__globals__["_extract_callback_chat_id"] = _extract_callback_chat_id
_handle_approval_engine_callback.__globals__["_remember_sender_name"] = _remember_sender_name
_handle_approval_engine_callback.__globals__["_display_name"] = _display_name
_is_operator_authorized.__globals__["_get_allowed_users"] = _get_allowed_users


class _FakeDB:
    """mock shepherd.flow.db 延迟导入的符号。"""

    def __init__(self, approval=None, story=None, delete_ok=True):
        self._approval = approval
        self._story = story
        self._delete_ok = delete_ok
        self.status_calls = []

    def ensure_schema(self):
        pass

    def get_approval(self, approval_id):
        return self._approval

    def get_issue(self, story_id):
        if self._story is None:
            raise KeyError(story_id)
        return self._story

    def delete_issue(self, story_id):
        return self._delete_ok

    def update_approval_status(self, approval_id, status):
        self.status_calls.append((approval_id, status))


@pytest.fixture
def fake_db(monkeypatch):
    """把 shepherd.flow.db 的延迟 import 指向 fake 模块（**用例结束必须还原**）。

    这里用 ``monkeypatch.setitem`` 而不是直接赋值 ``sys.modules[...] = ...``：
    直接赋值会**永久替换** ``shepherd`` / ``shepherd.flow`` / ``shepherd.flow.db``
    的真实模块对象，污染同一进程内后续所有 import ``shepherd.flow.*`` 的测试模块
    （表现为「单文件跑通、全量跑 setup error」）。
    """
    db = _FakeDB()
    monkeypatch.setitem(sys.modules, "shepherd", types.ModuleType("shepherd"))
    monkeypatch.setitem(sys.modules, "shepherd.flow", types.ModuleType("shepherd.flow"))
    monkeypatch.setitem(sys.modules, "shepherd.flow.db", db)
    return db


# ── 旧逻辑（story delete / value 兼容）测试 ──

def _call_handle(action_value, operator=None):
    """构造 raw payload 调用 _handle_card_action，捕获 send_message 调用。"""
    sent = []

    def fake_run_async(coro):
        sent.append(coro)
        return None

    class _FakeAdapter:
        async def send_message(self, *args, **kwargs):
            return None

    _handle_card_action.__globals__.update(
        {
            "_run_async": fake_run_async,
            "adapter": _FakeAdapter(),
        }
    )
    raw = {
        "event": {
            "type": "card.action.trigger",
            "action": {"value": action_value, "tag": "button"},
            "operator": operator or {"open_id": "ou_test"},
        }
    }
    _handle_card_action(raw)
    return sent


# ── 用例 1 (AC1): handler 链注册了 p2.card.action.trigger ──
def test_handler_registers_card_action_trigger():
    assert ".register_p2_card_action_trigger(on_card_action)" in SOURCE, (
        "handler 链必须注册 register_p2_card_action_trigger(on_card_action)"
    )
    assert "def on_card_action" in SOURCE
    assert "P2CardActionTrigger" in SOURCE


# ── 用例 2 (AC2): dict value 正确解析，不再报 invalid value JSON ──
def test_handle_card_action_dict_value(fake_db, capsys):
    fake_db._approval = None  # approval 不存在 -> 走到 approval not found 即说明解析成功
    _call_handle({"approval_id": "apv-1", "button": "approve"})
    out = capsys.readouterr().out
    assert "invalid value" not in out
    assert "approval not found: apv-1" in out


# ── 用例 3 (AC3): str value 兼容解析（旧数据 / 手动构造） ──
def test_handle_card_action_str_value(fake_db, capsys):
    fake_db._approval = None
    _call_handle(json.dumps({"approval_id": "apv-2", "button": "approve"}))
    out = capsys.readouterr().out
    assert "invalid value" not in out
    assert "approval not found: apv-2" in out


# ── 用例 3b: 双重编码 str value（飞书 str 内容还是转义 JSON）→ 循环剥层解析成功 ──
def test_handle_card_action_str_value_double_encoded(fake_db, capsys):
    fake_db._approval = None
    _call_handle(json.dumps(json.dumps(
        {"approval_id": "apv-2b", "button": "approve"}
    )))
    out = capsys.readouterr().out
    assert "invalid value" not in out
    assert "approval not found: apv-2b" in out


# ── 用例 4 (AC4): 非法/非 dict value 不抛异常 ──
@pytest.mark.parametrize("bad_value", ["not-json{{{", 12345, ["a", "b"]])
def test_handle_card_action_bad_value_no_crash(fake_db, capsys, bad_value):
    _call_handle(bad_value)
    out = capsys.readouterr().out
    assert "invalid value" in out  # 打印错误日志但不抛异常


def test_handle_card_action_none_value_no_crash(fake_db, capsys):
    """value=None -> 归一化为 {} -> 走到 missing approval_id，正确防御不抛异常。"""
    _call_handle(None)
    out = capsys.readouterr().out
    assert "missing approval_id" in out


# ── 用例 5 (AC5): on_card_action 返回 P2CardActionTriggerResponse ──
def test_on_card_action_returns_response(fake_db, capsys):
    raw = {
        "event": {
            "type": "card.action.trigger",
            "action": {"value": {"approval_id": "apv-3", "button": "reject"}, "tag": "button"},
            "operator": {"open_id": "ou_test"},
        }
    }
    resp = _on_card_action(_FakeTrigger(raw))
    assert resp is not None
    assert hasattr(resp, "toast")
    assert hasattr(resp, "card")
    out = capsys.readouterr().out
    assert "approval not found: apv-3" in out


# ── 用例 6 (AC5): operator 新路径 operator.open_id 生效 ──
def test_operator_path_uses_open_id_directly(fake_db, capsys):
    assert "operator_id" not in SOURCE.split("def _handle_card_action")[1].split(
        "def on_card_action"
    )[0], "operator 路径必须用 operator.open_id（新模型），不能用 operator.operator_id.open_id（旧路径）"


# ── 新逻辑（审批引擎回调 fire-and-forget + 权限校验）测试 ──

class _FakeReq:
    """模拟 ApprovalRequest（仅 get 所需字段）。"""

    def __init__(self, approval_id="apv-x", chat_id="oc_chat", status="pending"):
        self.id = approval_id
        self.chat_id = chat_id
        self.status = status

    def is_pending(self):
        return self.status == "pending"


class _FakeApprovalEngine:
    """模拟 approval_engine：get 返回预置 req。"""

    def __init__(self, req):
        self._req = req

    def get(self, approval_id):
        return self._req


class _FakeApprovalAdapter:
    """模拟 feishu_approval_adapter：从 raw 真实解包（对齐生产 parse_callback）。

    也可通过 callback= 注入固定 callback（用于构造异常分支）。
    """

    def __init__(self, callback=None):
        self._fixed = callback
        # 对齐生产 adapter：build_resolved_card 现在接收 locale（run_feishu 传 self.locales.lang）
        self.locales = types.SimpleNamespace(lang="zh")

    def parse_callback(self, raw):
        if self._fixed is not None:
            return self._fixed
        event = raw.get("event", {}) or {}
        action = event.get("action", {}) or {}
        value = action.get("value", {}) or {}
        # 循环剥层（对齐生产 _normalize_value）：飞书双重编码 value 也能解析
        for _ in range(3):
            if isinstance(value, str):
                try:
                    value = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    return None
            else:
                break
        operator = event.get("operator", {}) or {}
        return types.SimpleNamespace(
            approval_id=value.get("approval_id", ""),
            action=value.get("shepherd_action", ""),
            decided_by=operator.get("open_id", "") or operator.get("user_id", ""),
        )

    def build_resolved_card(self, **kwargs):
        return {"_resolved_card": True, **kwargs}


def _setup_engine_globals(*, req, callback=None, allowed_users=None, executor=None):
    """注入 _handle_approval_engine_callback 依赖的全局 fake。

    callback=None 时 _FakeApprovalAdapter 从 raw 真实解析（对齐生产 parse_callback）；
    传 callback 则注入固定 callback（用于构造解析失败等异常分支）。
    """
    _get_allowed_users.__globals__["_profile_config"] = (
        {"deployment": {"feishu": {"allowed_users": allowed_users}}}
        if allowed_users is not None
        else {}
    )
    fake_executor = executor or _FakeExecutor()
    fake_adapter = _FakeApprovalAdapter(callback)
    _handle_approval_engine_callback.__globals__.update(
        {
            "feishu_approval_adapter": fake_adapter,
            "approval_engine": _FakeApprovalEngine(req),
            "_CARD_EXECUTOR": fake_executor,
            "_run_resolve_background": lambda cb: None,
        }
    )
    # on_card_action 是 AST 独立提取的函数（自有 globals），同样注入 fake 适配器：
    # 否则只有先跑过显式注入的用例时它才存在 —— 分片执行会因用例顺序失败。
    _on_card_action.__globals__["feishu_approval_adapter"] = fake_adapter
    return fake_executor


def _engine_raw(approval_id="apv-1", operator_open_id="ou_approver", chat_id="oc_chat"):
    """构造走新分发（shepherd_action）的 raw payload。"""
    return {
        "event": {
            "type": "card.action.trigger",
            "action": {
                "value": {"shepherd_action": "approve", "approval_id": approval_id},
                "tag": "button",
            },
            "operator": {"open_id": operator_open_id},
            "context": {"open_chat_id": chat_id},
        }
    }


# ── D1: fire-and-forget — 回调立即返回决策信息，不等待 resolve ──
def _assert_decision_info(result, decided_by):
    """决策信息断言（三段式：decision / decided_by / req / 回调时刻）."""
    assert {k: result[k] for k in ("decision", "decided_by")} == {
        "decision": "approve",
        "decided_by": decided_by,
    }
    # req 传给 resolved card：缓存未命中时靠它重建主体与标题
    assert result["req"] is not None
    # 审批时间 = 卡片回调到达时刻（YYYY-MM-DD HH:MM）
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", result["decided_at"]), result["decided_at"]


def test_engine_callback_fire_and_forget_returns_immediately(capsys):
    fake_executor = _setup_engine_globals(req=_FakeReq())
    result = _handle_approval_engine_callback(_engine_raw(), "apv-1")
    _assert_decision_info(result, "ou_approver")
    assert len(fake_executor.submitted) == 1, "resolve 必须提交后台线程执行"
    out = capsys.readouterr().out
    assert "unauthorized" not in out
    assert "mismatch" not in out


# ── D1b: 双重编码 value → _handle_card_action 剥层 → 正确走审批引擎 resolve ──
def test_handle_card_action_double_encoded_value_routes_to_engine(capsys):
    fake_executor = _setup_engine_globals(req=_FakeReq(chat_id="oc_expected_chat"))
    raw = _engine_raw(chat_id="oc_expected_chat")
    raw["event"]["action"]["value"] = json.dumps(json.dumps(
        {"shepherd_action": "approve", "approval_id": "apv-1"}
    ))
    result = _handle_card_action(raw)
    _assert_decision_info(result, "ou_approver")
    assert len(fake_executor.submitted) == 1, "resolve 必须提交后台线程执行"
    out = capsys.readouterr().out
    assert "invalid value" not in out
    assert "unauthorized" not in out
    assert "mismatch" not in out


# ── D2: fire-and-forget — 即使 resolve 后台执行慢，回调也立即返回 ──
def test_engine_callback_does_not_block_on_slow_resolve(capsys):
    fake_executor = _setup_engine_globals(req=_FakeReq())

    def slow_resolve(cb):
        time.sleep(5)  # 模拟慢 resolve —— 若回调同步等待会超时

    _handle_approval_engine_callback.__globals__["_run_resolve_background"] = slow_resolve
    start = time.monotonic()
    result = _handle_approval_engine_callback(_engine_raw(), "apv-1")
    elapsed = time.monotonic() - start
    assert result is not None
    assert elapsed < 1.0, f"回调必须立即返回（fire-and-forget），实际 {elapsed:.2f}s"


# ── E1: 未授权 open_id 点按钮 → 拒绝处理并记录 ──
def test_engine_callback_unauthorized_operator_rejected(capsys):
    _setup_engine_globals(
        req=_FakeReq(),
        allowed_users=["ou_other_authorized"],
    )
    result = _handle_approval_engine_callback(_engine_raw(operator_open_id="ou_attacker"), "apv-1")
    assert result is None, "未授权 open_id 必须拒绝"
    out = capsys.readouterr().out
    assert "unauthorized operator" in out


# ── E2: 未配置白名单 → 默认放行（对齐 Hermes） ──
def test_engine_callback_no_whitelist_allows_any_operator(capsys):
    fake_executor = _setup_engine_globals(req=_FakeReq())  # allowed_users=None → {}
    result = _handle_approval_engine_callback(_engine_raw(operator_open_id="ou_anyone"), "apv-1")
    _assert_decision_info(result, "ou_anyone")
    assert len(fake_executor.submitted) == 1


# ── E3: 白名单含 "*" → 放行 ──
def test_engine_callback_whitelist_wildcard_allows(capsys):
    fake_executor = _setup_engine_globals(
        req=_FakeReq(), allowed_users=["*"],
    )
    result = _handle_approval_engine_callback(_engine_raw(operator_open_id="ou_anyone"), "apv-1")
    assert result is not None
    assert len(fake_executor.submitted) == 1


# ── E4: 回调 chat 与审批请求 chat 不匹配 → 拒绝 ──
def test_engine_callback_chat_mismatch_rejected(capsys):
    _setup_engine_globals(req=_FakeReq(chat_id="oc_expected_chat"))
    result = _handle_approval_engine_callback(
        _engine_raw(chat_id="oc_other_chat"), "apv-1"
    )
    assert result is None, "回调 chat 不匹配必须拒绝"
    out = capsys.readouterr().out
    assert "callback chat mismatch" in out


# ── E5: 回调 chat 与审批请求 chat 匹配 → 放行 ──
def test_engine_callback_chat_match_allows(capsys):
    fake_executor = _setup_engine_globals(req=_FakeReq(chat_id="oc_expected_chat"))
    result = _handle_approval_engine_callback(
        _engine_raw(chat_id="oc_expected_chat"), "apv-1"
    )
    assert result is not None
    assert len(fake_executor.submitted) == 1


# ── E6: 审批不存在 / 已决策 → 拒绝 ──
def test_engine_callback_approval_not_found_rejected(capsys):
    _setup_engine_globals(req=None)
    result = _handle_approval_engine_callback(_engine_raw(approval_id="apv-missing"), "apv-missing")
    assert result is None
    out = capsys.readouterr().out
    assert "approval not found" in out


def test_engine_callback_already_resolved_rejected(capsys):
    _setup_engine_globals(req=_FakeReq(status="approved"))
    result = _handle_approval_engine_callback(_engine_raw(), "apv-1")
    assert result is None
    out = capsys.readouterr().out
    assert "already resolved" in out


# ── F1: on_card_action 审批分支返回带 resolved card 的响应 ──
def test_on_card_action_returns_resolved_card_for_engine(capsys):
    _setup_engine_globals(req=_FakeReq(chat_id="oc_expected_chat"))
    _on_card_action.__globals__["feishu_approval_adapter"] = _FakeApprovalAdapter(
        types.SimpleNamespace(approval_id="apv-1", action="approve", decided_by="ou_approver")
    )
    raw = {
        "event": {
            "type": "card.action.trigger",
            "action": {
                "value": {"shepherd_action": "approve", "approval_id": "apv-1"},
                "tag": "button",
            },
            "operator": {"open_id": "ou_approver"},
            "context": {"open_chat_id": "oc_expected_chat"},
        }
    }
    resp = _on_card_action(_FakeTrigger(raw))
    assert resp is not None
    assert resp.card is not None, "审批决策后必须返回更新卡片"
    assert resp.card.type == "raw"
    assert resp.card.data["_resolved_card"] is True
    assert resp.card.data["decision"] == "approve"
    assert resp.card.data["decided_by"] == "ou_approver"


# ── F2: on_card_action 权限校验失败 → 返回空响应（无 card） ──
def test_on_card_action_unauthorized_no_card(capsys):
    _setup_engine_globals(
        req=_FakeReq(chat_id="oc_expected_chat"),
        allowed_users=["ou_other_authorized"],
    )
    raw = {
        "event": {
            "type": "card.action.trigger",
            "action": {
                "value": {"shepherd_action": "approve", "approval_id": "apv-1"},
                "tag": "button",
            },
            "operator": {"open_id": "ou_attacker"},
            "context": {"open_chat_id": "oc_expected_chat"},
        }
    }
    resp = _on_card_action(_FakeTrigger(raw))
    assert resp is not None
    assert resp.card is None, "未授权点击不得返回更新卡片"


# ── F3: build_resolved_card 结构正确（适配器层直测） ──
def _card_note_text(card):
    """取已决策卡底部 note 文案（三段式的第三段）."""
    note = card["elements"][-1]
    assert note["tag"] == "note", f"底部必须是 note 元素: {note}"
    return note["elements"][0]["content"]


def test_build_resolved_card_approve():
    from shepherd.approval.adapters import FeishuApprovalAdapter

    card = FeishuApprovalAdapter.build_resolved_card(
        decision="approve", decided_by="ou_approver", decided_at="2026-12-01 17:20", locale="zh"
    )
    assert card["header"]["template"] == "green"
    assert "已批准" in card["header"]["title"]["content"]
    note = _card_note_text(card)
    assert "ou_approver" in note
    assert "2026-12-01 17:20" in note
    assert "actions" not in str(card.get("elements", [])), "resolved card 不应含按钮"


def test_build_resolved_card_reject():
    from shepherd.approval.adapters import FeishuApprovalAdapter

    card = FeishuApprovalAdapter.build_resolved_card(
        decision="reject", decided_by="ou_rejector", decided_at="2026-12-01 17:25", locale="zh"
    )
    assert card["header"]["template"] == "red"
    assert "已拒绝" in card["header"]["title"]["content"]
    note = _card_note_text(card)
    assert "ou_rejector" in note
    assert "2026-12-01 17:25" in note


# ── F4: 名字解析 _display_name（缓存命中 ⇒ 名字；未命中 ⇒ 掩码，绝不裸 open_id） ──
def test_display_name_cache_hit():
    _sender_name_cache.clear()
    _remember_sender_name("ou_approver", "user")
    assert _display_name("ou_approver") == "user"
    _sender_name_cache.clear()


def test_display_name_cache_miss_is_masked_not_raw_open_id(monkeypatch, tmp_path):
    """老行为（回退完整 open_id）是 #25b 要消灭的：36 位 id 不再上卡片。

    运行时库指到不存在的路径 ⇒ 链路退化为「缓存 → 掩码」，也顺便保证本用例
    不会去读真实 runtime.db（测试不碰生产数据）。
    """
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(tmp_path / "nope.db"))
    _sender_name_cache.clear()
    raw = "ou_TEST_OPEN_ID_0000000000"
    shown = _display_name(raw)
    assert shown != raw
    assert len(shown) < 20
    assert shown == raw[:6] + "…" + raw[-4:]
    assert "…" in shown


def test_display_name_empty():
    _sender_name_cache.clear()
    assert _display_name("") == ""


# ── F5: on_card_action 决策卡 decided_by 显示飞书名字（缓存命中时） ──
def test_on_card_action_resolved_card_shows_display_name(capsys):
    _setup_engine_globals(req=_FakeReq(chat_id="oc_expected_chat"))
    _sender_name_cache.clear()
    _remember_sender_name("ou_approver", "user")
    raw = {
        "event": {
            "type": "card.action.trigger",
            "action": {
                "value": {"shepherd_action": "approve", "approval_id": "apv-1"},
                "tag": "button",
            },
            "operator": {"open_id": "ou_approver"},
            "context": {"open_chat_id": "oc_expected_chat"},
        }
    }
    resp = _on_card_action(_FakeTrigger(raw))
    assert resp is not None
    assert resp.card is not None
    # _FakeApprovalAdapter.build_resolved_card 返回 {**_kwargs} → decided_by 即传入值
    assert resp.card.data["decided_by"] == "user"
    _sender_name_cache.clear()


def test_on_card_action_masks_the_decider_when_no_name_is_known(
    monkeypatch, tmp_path, capsys
):
    """缓存与人员库都没有名字 ⇒ 卡片显示**掩码**，绝不把 36 位 open_id 端出去。

    运行时库指到不存在的路径：本用例只验「浅链兜底 = 掩码」，不碰真实数据。
    """
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(tmp_path / "nope.db"))
    _setup_engine_globals(req=_FakeReq(chat_id="oc_expected_chat"))
    _sender_name_cache.clear()
    raw = {
        "event": {
            "type": "card.action.trigger",
            "action": {
                "value": {"shepherd_action": "approve", "approval_id": "apv-1"},
                "tag": "button",
            },
            "operator": {"open_id": "ou_TEST_OPEN_ID_0000000000"},
            "context": {"open_chat_id": "oc_expected_chat"},
        }
    }
    resp = _on_card_action(_FakeTrigger(raw))
    assert resp is not None and resp.card is not None
    shown = resp.card.data["decided_by"]
    assert shown != "ou_TEST_OPEN_ID_0000000000"
    assert len(shown) < 20 and "…" in shown
    _sender_name_cache.clear()


# ── F6: on_card_action 把 req + 回调时刻传进 resolved card（三段式接线） ──
def test_on_card_action_passes_req_and_callback_time(capsys):
    req = _FakeReq(chat_id="oc_expected_chat")
    _setup_engine_globals(req=req)
    raw = {
        "event": {
            "type": "card.action.trigger",
            "action": {
                "value": {"shepherd_action": "approve", "approval_id": "apv-1"},
                "tag": "button",
            },
            "operator": {"open_id": "ou_approver"},
            "context": {"open_chat_id": "oc_expected_chat"},
        }
    }
    resp = _on_card_action(_FakeTrigger(raw))
    assert resp is not None and resp.card is not None
    # req 透传（缓存未命中时靠它重建主体）—— 同一个对象，不是重新查询的结果
    assert resp.card.data["req"] is req
    # 审批时间 = 回调到达时刻（不是 DB 的 resolved_at）
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", resp.card.data["decided_at"])
