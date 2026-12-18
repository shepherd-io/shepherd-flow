"""脚本模式相对导入回归 · Script-mode relative imports regression (#171).

为什么存在 · Why this test exists
--------------------------------
网关由 systemd 以**脚本路径**启动::

    python <repo>/src/shepherd/gateway/run_feishu.py

以文件路径直接执行时 ``__package__`` 为空（``None``/``""``）⇒ 模块内**运行期**
才会执行的相对导入会抛 ``ImportError: attempted relative import with no known
parent package``。常规测试按包 import 该模块（``__package__ == "shepherd.gateway"``）
所以看不见这个缺陷：

- 验收卡（``story.complete``）回调里 ``from .feishu_identity import resolve_sender_id``
  在**点击验收/打回按钮**那一刻才炸 ⇒ 审批卡住直到超时。
- 业务线装载登记里的 ``from ..flow import business_line_store`` 同样 ImportError，
  但被宽 ``except`` 吞成一行 warning ⇒ 寄存器悄悄不登记。

本文件的三层判据：

1. AST 扫描 ``run_feishu.py``：不得存在任何 ``ImportFrom.level > 0``。
2. 以**脚本语义**（``__name__ == "__main__"``、``__package__ == ""``）执行被提取的
   入口函数：验收卡回调路径（匹配 / 不匹配 confirmer 两条分支）与业务线登记路径
   都必须正常跑完，不得出现 ImportError / 「登记失败」告警。
3. 失败模式自证：同一命名空间里一条相对导入确实抛 ``ImportError`` —— 证明第 2 条
   判据真的能抓到旧形态，不是空转。
"""

from __future__ import annotations

import ast
import json
import sys
import time
import types
from pathlib import Path

import pytest

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)


def _relative_imports(tree: ast.AST) -> list[tuple[int, int, str | None]]:
    return [
        (node.lineno, node.level, node.module)
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level > 0
    ]


def _script_ns(extra: dict | None = None) -> dict:
    """脚本模式命名空间：``__package__=""`` 正是脚本路径启动时的语义。"""
    ns: dict = {
        "__name__": "__main__",
        "__package__": "",
        "json": json,
        "print": print,
        "time": time,
    }
    ns.update(extra or {})
    return ns


def _extract_into_script_ns(names: list[str], extra: dict | None = None) -> dict:
    """按源码顺序提取模块级函数，exec 进脚本模式命名空间（同 ``__globals__``）。"""
    picked = [
        n
        for n in TREE.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names
    ]
    assert [n.name for n in picked] == list(names), (
        f"函数缺失或源码顺序变了: {[n.name for n in picked]} != {names}"
    )
    module = ast.Module(body=picked, type_ignores=[])
    ast.fix_missing_locations(module)
    ns = _script_ns(extra)
    exec(compile(module, f"<rf-script:{','.join(names)}>", "exec"), ns)
    return ns


# ── 1. 静态守卫：run_feishu.py 不得有任何相对导入 ─────────────────────────


def test_run_feishu_has_no_relative_imports() -> None:
    """任何层级的相对导入在脚本模式都会炸 —— 一个都不允许留。"""
    found = _relative_imports(TREE)
    assert found == [], f"run_feishu.py 仍有相对导入 (lineno, level, module): {found}"


def test_relative_import_guard_self_check() -> None:
    """守卫自检：手写一条相对导入必须被捕获（避免判据空转）。"""
    sample = ast.parse("def f():\n    from .sibling import thing\n")
    assert _relative_imports(sample) == [(2, 1, "sibling")]


# ── 2. 失败模式自证：脚本语义下相对导入必抛 ImportError ──────────────────


def test_relative_import_fails_in_script_mode_namespace() -> None:
    """脚本语义下单条相对导入确实抛 ImportError —— 复刻 #171 的崩溃机制。"""
    ns = _script_ns()
    probe = ast.parse("def probe():\n    from .feishu_identity import resolve_sender_id\n")
    exec(compile(probe, "<probe-relative>", "exec"), ns)
    with pytest.raises(ImportError, match="attempted relative import"):
        ns["probe"]()


# ── 3. 验收卡回调路径（story.complete）在脚本语义下必须跑通 ───────────────


class _FakeReq:
    def __init__(self, *, action: str, confirmer: str) -> None:
        self.id = "apv-accept-1"
        self.action = action
        self.chat_id = "chat-accept-1"
        self.status = "pending"
        self._confirmer = confirmer

    def is_pending(self) -> bool:
        return self.status == "pending"

    def context_dict(self) -> dict:
        return {"confirmer": self._confirmer}


class _FakeCallback:
    approval_id = "apv-accept-1"
    action = "approve"
    decided_by = "open-human-1"


class _FakeAdapter:
    def parse_callback(self, raw: dict):
        return _FakeCallback()


class _FakeEngine:
    def __init__(self, req: _FakeReq) -> None:
        self._req = req

    def get(self, approval_id: str):
        return self._req if approval_id == self._req.id else None


class _RecordingExecutor:
    def __init__(self) -> None:
        self.submitted: list[tuple] = []

    def submit(self, fn, *args, **kwargs):
        self.submitted.append((fn, args, kwargs))
        return None


def _build_acceptance_callback_ns(
    monkeypatch: pytest.MonkeyPatch,
    *,
    req: _FakeReq,
    resolved_uid: str,
):
    """组装脚本语义 + 桩件，返回 (fn, executor, resolved_calls)."""
    from shepherd.gateway import feishu_identity

    resolved_calls: list[dict] = []

    def fake_resolve_sender_id(sender_id, *, allow_create=True, **_kw):
        resolved_calls.append({"sender_id": sender_id, "allow_create": allow_create})
        uid = resolved_uid if sender_id.get("open_id") == "open-human-1" else ""
        return types.SimpleNamespace(uid=uid)

    monkeypatch.setattr(feishu_identity, "resolve_sender_id", fake_resolve_sender_id)

    executor = _RecordingExecutor()
    extra = {
        "feishu_approval_adapter": _FakeAdapter(),
        "approval_engine": _FakeEngine(req),
        "_is_operator_authorized": lambda open_id: True,
        "_extract_callback_chat_id": lambda raw: req.chat_id,
        "_remember_sender_name": lambda open_id, name: None,
        "_display_name": lambda open_id, chat_id="", deep=True: "验收 人",
        "story_flow_apply_acceptance_decision": lambda req_, action: {"ok": True},
        "_CARD_EXECUTOR": executor,
        "_run_resolve_background": lambda callback: None,
        "getattr": getattr,
    }
    ns = _extract_into_script_ns(["_handle_approval_engine_callback"], extra)
    return ns["_handle_approval_engine_callback"], executor, resolved_calls


def _raw_payload() -> dict:
    return {
        "event": {
            "action": {"value": {"shepherd_action": "approve", "approval_id": "apv-accept-1"}},
            "operator": {"open_id": "open-human-1"},
            "open_chat_id": "chat-accept-1",
        }
    }


def test_story_complete_card_callback_works_in_script_mode(monkeypatch) -> None:
    """脚本模式（``__package__=""``）下验收卡回调必须跑通并提交 resolve。"""
    req = _FakeReq(action="story.complete", confirmer="uid-human-1")
    fn, executor, resolved_calls = _build_acceptance_callback_ns(
        monkeypatch, req=req, resolved_uid="uid-human-1"
    )

    result = fn(_raw_payload(), "apv-accept-1")

    assert result is not None, "验收卡回调被误拒（confirmer 匹配应放行）"
    assert result["decision"] == "approve"
    assert len(executor.submitted) == 1, "后台 resolve 未被调度"
    # 绝对导入真的走到了身份解析（而不是抛 ImportError 短路）
    assert resolved_calls == [
        {"sender_id": {"open_id": "open-human-1"}, "allow_create": False}
    ]


def test_story_complete_card_callback_rejects_wrong_operator_in_script_mode(
    monkeypatch, capsys
) -> None:
    """脚本模式下「非验收人点击」仍被正确拦截（导入成功 → 业务校验生效）。"""
    req = _FakeReq(action="story.complete", confirmer="uid-someone-else")
    fn, executor, resolved_calls = _build_acceptance_callback_ns(
        monkeypatch, req=req, resolved_uid="uid-human-1"
    )

    result = fn(_raw_payload(), "apv-accept-1")

    out = capsys.readouterr().out
    assert result is None
    assert executor.submitted == []
    assert "acceptance approver mismatch" in out
    assert len(resolved_calls) == 1


# ── 4. 业务线装载登记路径在脚本语义下不得吞 ImportError ─────────────────────


def test_business_line_registration_import_works_in_script_mode(
    monkeypatch, capsys
) -> None:
    """脚本语义下 ``_register_business_lines_on_load`` 必须真的登记（不是告警）。"""
    import shepherd.flow

    fake = types.ModuleType("shepherd.flow.business_line_store")
    fake.CREATED_BY_LOAD = "load"
    calls: list[tuple[str, dict]] = []
    fake.register_all = lambda **kw: calls.append(("register_all", kw))
    fake.report = lambda **kw: calls.append(("report", kw))
    monkeypatch.setitem(sys.modules, "shepherd.flow.business_line_store", fake)
    monkeypatch.setattr(shepherd.flow, "business_line_store", fake, raising=False)

    ns = _extract_into_script_ns(["_register_business_lines_on_load"])
    ns["_register_business_lines_on_load"]()

    out = capsys.readouterr().out
    assert "登记/诊断失败" not in out, (
        f"脚本模式下业务线登记走了失败分支（很可能是相对导入 ImportError）: {out!r}"
    )
    assert calls == [
        ("register_all", {"created_by": "load"}),
        ("report", {}),
    ]
