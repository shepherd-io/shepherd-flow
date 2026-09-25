"""会话上下文跨线程 + 身份两轨（归因）· Session context handoff & attribution.

背景 · Why:

    实测 ``code.modify`` 审批 **12/12 全部 fail-closed**，两条成因（同一处上下文）：

    1. 会话上下文原先存 ``threading.local()`` —— **写**在消息处理线程
       （``run_feishu`` 每消息分支调 ``set_session(chat_id, …)``），
       **读**在工具执行线程（``run_feishu._run_async`` 另起的线程 + 另起事件循环）
       ⇒ 读到空 ``chat_id`` ⇒ 审批卡无处可发 ⇒ 引擎立即 fail-closed；
    2. 审批的 home-channel 回落要求进程**声明** ``SHEPHERD_PROFILE``，
       未声明时直接返回空串（有意不猜 profile）—— 于是「没有会话 + 没有 profile」
       双空 ⇒ 连告警都只能说明「没人看得见」。

    另有一处**归因**缺陷：运行身份在未声明时回落框架默认值，若拿它去做归因
    （留痕 ``agent=`` / 审计 ``operator_profile`` / 审批 ``requester``），
    就等于把「没人声明过」写成「就是那只羊干的」——多实例共用同一进程环境时
    审计追溯失真。

本文件把该卡的验收标准机检化 · Acceptance:

    1. 无会话上下文的审批 ⇒ **送达人类**（home channel，或显式配置的落地渠道）；
    2. ``code.modify`` 审批卡**发得出去**（不再全部 fail-closed）⇒ 人工可批准；
    3. 留痕 / 审批记录里的 **agent 归属如实**（声明了就是它；没声明就是未知，
       不再一律记成框架默认名）；
    4. ``fail-closed`` 语义**不变**（回落也不可用 ⇒ 立刻 timeout）；
    5. 有会话上下文时 ⇒ 行为**逐字不变**（不碰回落渠道）。
"""

from __future__ import annotations

import ast
import asyncio
import concurrent
import concurrent.futures
import contextvars
import json
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shepherd._feishu_bridge import profile_home_channel  # noqa: E402
from shepherd.approval.adapters import (  # noqa: E402
    REASON_NO_SESSION_FALLBACK,
    REASON_NO_TARGET,
    FeishuApprovalAdapter,
    default_home_channel,
)
from shepherd.approval.engine import ApprovalEngine  # noqa: E402
from shepherd.gateway import card_trace  # noqa: E402
from shepherd.gateway.feishu_adapter import FeishuAdapter  # noqa: E402
from shepherd.message_form import RichForm  # noqa: E402
from shepherd.security import roles  # noqa: E402
from shepherd.security import self_guard as sg  # noqa: E402

#: 显式声明的实例名（占位值：不是任何真实实例）
PROFILE = "agent-a"
#: 未声明身份时的运行身份回落值（框架默认，非本测试的真实归属）
DEFAULT_PROFILE = roles.DEFAULT_PROFILE_ID

#: 本 profile 的飞书 home channel（占位值：非真实会话 id）
HOME_CHAT = "oc_TEST_HOME_CHAT"
#: 显式配置的落地渠道（占位值：非真实会话 id）
ENV_CHAT = "oc_TEST_ENV_CHANNEL"
#: 有会话上下文时的来源会话（占位值）
SESSION_CHAT = "oc_TEST_SESSION_CHAT"
HUMAN = "ou_TEST_HUMAN"

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · Fixtures
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture(autouse=True)
def _clean_session_and_deps(monkeypatch):
    """每个用例前后清掉会话上下文 / 审批依赖，杜绝串味。"""
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    monkeypatch.delenv("FEISHU_HOME_CHANNEL", raising=False)
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    saved = (sg._engine, sg._adapter, sg.APPROVAL_TTL_SECONDS)
    sg.set_session("", "")
    yield
    sg._engine, sg._adapter, sg.APPROVAL_TTL_SECONDS = saved
    sg.set_session("", "")


class _Recorder:
    """假富形态出口：记录 ``(target, form)``。"""

    def __init__(self, *, boom: Exception | None = None):
        self.sent: list[tuple[str, RichForm]] = []
        self.boom = boom

    async def __call__(self, target, form):
        if self.boom is not None:
            raise self.boom
        self.sent.append((target, form))
        return {"code": 0, "data": {"message_id": "om_rec1"}}


def _targets(rec: _Recorder) -> list[str]:
    return [t for t, _ in rec.sent]


def _write_profile(root: Path, home: str, profile: str = PROFILE) -> None:
    d = root / profile
    d.mkdir(parents=True, exist_ok=True)
    (d / "profile.yaml").write_text(
        "deployment:\n  home_channel:\n    feishu_chat_id: " + home + "\n",
        encoding="utf-8",
    )


def _guard_result() -> sg.GuardResult:
    """一个「框架源码修改」判据结果（触发 code.modify 审批的形态）。"""
    return sg.GuardResult(
        blocked=True,
        category="self_modify",
        decision="approval",
        reason="target path hits protected dir: src",
        matched="src/shepherd/x.py",
        mode=sg._MODE_PRODUCTION,
        operator=PROFILE,
        operator_role="platform-admin",
        target_class="other",
    )


def _spawn_with_copied_context(fn):
    """模拟 ``run_feishu._run_async`` 的线程交接：把**调用线程的上下文快照**交给新线程。

    返回 ``(thread, box)``；``box`` 里是结果或异常（线程内异常不吞，交回主线程断言）。
    """
    ctx = contextvars.copy_context()
    box: dict = {}

    def _worker():
        try:
            box["value"] = ctx.run(fn)
        except BaseException as exc:  # noqa: BLE001 - 交回主线程断言
            box["error"] = exc

    t = threading.Thread(target=_worker, name="session-worker", daemon=True)
    t.start()
    return t, box


async def _session_probe():
    """在**事件循环里**读会话上下文：任务与 ``to_thread`` 线程各读一次。

    返回协程（由调用方决定在哪个线程里跑 —— 例如生产 ``_run_async``）。
    """

    async def _inner():
        await asyncio.sleep(0)
        return (sg.session_chat_id(), sg.session_agent_profile())

    async def _run():
        task_value = await asyncio.create_task(_inner())
        thread_value = await asyncio.to_thread(
            lambda: (sg.session_chat_id(), sg.session_agent_profile())
        )
        return task_value, thread_value

    return await _run()


# ══════════════════════════════════════════════════════════════════════
# 1 · 会话上下文：contextvars 跨线程 / 跨任务（不串号）
# ══════════════════════════════════════════════════════════════════════


class TestSessionContextCrossThread:
    def test_contextvar_snapshot_reaches_worker_thread_and_executor(self):
        """``copy_context()`` 交接 ⇒ 任务与 ``to_thread`` 线程都读到同一份上下文。"""
        sg.set_session(SESSION_CHAT, PROFILE)

        t, box = _spawn_with_copied_context(lambda: asyncio.run(_session_probe()))
        t.join(10)

        assert "error" not in box, box.get("error")
        expected = (SESSION_CHAT, PROFILE)
        task_value, thread_value = box["value"]
        assert task_value == expected, "事件循环里的任务必须继承会话上下文"
        assert thread_value == expected, "工具执行线程（to_thread）必须继承会话上下文"

    def test_context_is_not_a_process_global(self, monkeypatch):
        """**不串号**：没有被交接上下文的线程读到空 —— 证明不是进程级全局变量。"""
        sg.set_session(SESSION_CHAT, PROFILE)
        seen: dict = {}

        def _plain_worker():
            seen["value"] = (sg.session_chat_id(), sg.session_agent_profile())

        t = threading.Thread(target=_plain_worker, name="plain-worker", daemon=True)
        t.start()
        t.join(10)

        assert seen["value"] == ("", ""), "未继承上下文的线程不得看到别人的会话"
        assert sg.session_chat_id() == SESSION_CHAT, "原线程自己的上下文不受影响"

    def test_unset_and_cleared_session_read_empty(self):
        """未设置 / 显式清空 ⇒ 空串（与旧 thread-local 语义逐字一致）。"""
        assert sg.session_chat_id() == ""
        assert sg.session_agent_profile() == ""

        sg.set_session(SESSION_CHAT, PROFILE)
        assert sg.session_chat_id() == SESSION_CHAT

        sg.set_session("", "")
        assert (sg.session_chat_id(), sg.session_agent_profile()) == ("", "")


# ══════════════════════════════════════════════════════════════════════
# 2 · 真件口径：生产 ``_run_async`` 自己必须做上下文交接
# ══════════════════════════════════════════════════════════════════════


def _extract_run_async():
    """从生产源码抽出 ``_run_async`` 真件（该模块重依赖，import 会起网关）。"""
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))
    fns = [
        n for n in tree.body
        if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == "_run_async"
    ]
    assert len(fns) == 1, "生产源码里 _run_async 应当恰好一个"
    ns = {
        "concurrent": concurrent,
        "contextvars": contextvars,
        "threading": threading,
        "time": time,
        "asyncio": asyncio,
        "Any": object,
        "_GW_HARD_CAP_FACTOR": 2,
        "_await_with_progress": None,
        "_deliver_out": lambda *a, **k: None,
        "KIND_TOOL_PROGRESS": "tool_progress",
        "_last_activity": 0.0,
        "GatewayHardTimeout": type("GatewayHardTimeout", (TimeoutError,), {}),
    }
    exec(compile(ast.Module(body=fns, type_ignores=[]), "<rf:_run_async>", "exec"), ns)
    return ns["_run_async"]


class TestRunAsyncHandsOffContext:
    def test_real_run_async_propagates_session_to_worker(self):
        """生产 ``_run_async``：消息线程的会话上下文能被执行线程读到（本卡主修）。"""
        run_async = _extract_run_async()
        sg.set_session(SESSION_CHAT, PROFILE)

        value = run_async(_session_probe(), timeout=10)

        expected = (SESSION_CHAT, PROFILE)
        assert value == (expected, expected)

    def test_real_run_async_keeps_threads_isolated(self):
        """执行线程内对上下文的改动**不回流**调用线程（隔离语义与 thread-local 一致）。"""
        run_async = _extract_run_async()

        async def _overwrite():
            sg.set_session("oc_TEST_OTHER_CHAT", "agent-b")
            return sg.session_chat_id()

        sg.set_session(SESSION_CHAT, PROFILE)
        assert run_async(_overwrite(), timeout=10) == "oc_TEST_OTHER_CHAT"
        assert sg.session_chat_id() == SESSION_CHAT, "别的线程改不了本线程的上下文"

    def test_source_still_hands_off_context(self):
        """源码层面守住「交接」本身：``_run_async`` 里必须有 ``copy_context()``。"""
        source = RUN_FEISHU.read_text(encoding="utf-8")
        start = source.index("def _run_async(")
        body = source[start:source.index("\ndef ", start + 10)]
        assert "copy_context()" in body, "_run_async 必须把调用线程的上下文快照交给执行线程"
        assert ".run(asyncio.run, coro)" in body, "目标协程必须在复制来的上下文里跑"


# ══════════════════════════════════════════════════════════════════════
# 3 · 端到端：工具执行线程里的审批带对会话 + 归因（验收 1/2/3）
# ══════════════════════════════════════════════════════════════════════


class TestWorkerThreadApproval:
    @staticmethod
    def _request_in_worker(monkeypatch, tmp_path):
        """在「工具执行线程」里发起一次 code.modify 审批，主线程批准。"""
        engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
        rec = _Recorder()
        adapter = FeishuApprovalAdapter(rec, locale="zh", home_channel_fn=lambda: HOME_CHAT)
        sg.set_approval_deps(engine, adapter)
        monkeypatch.setattr(sg, "APPROVAL_TTL_SECONDS", 20)

        guard = _guard_result()
        t, box = _spawn_with_copied_context(
            lambda: asyncio.run(
                sg.request_code_modify_approval("terminal", "git commit -m x", guard)
            )
        )

        deadline = time.monotonic() + 15
        pending = []
        while time.monotonic() < deadline and not pending:
            pending = engine.list_pending()
            time.sleep(0.02)
        assert pending, "审批单应当已创建（本卡症状正是「创建了却发不出去」）"
        req = pending[0]
        asyncio.run(engine.resolve(req.id, "approve", decided_by=HUMAN))
        t.join(20)
        assert "error" not in box, box.get("error")
        return req, rec, box["value"]

    def test_declared_identity_carries_session_and_attribution(self, tmp_path, monkeypatch):
        """声明了身份：审批记录带来源会话 + 归因 = 声明的那个实例，卡片落在会话里。"""
        monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)
        sg.set_session(SESSION_CHAT, PROFILE)

        req, rec, approved = self._request_in_worker(monkeypatch, tmp_path)

        assert req.chat_id == SESSION_CHAT, "工具执行线程必须读到消息线程写的会话"
        assert req.requester == PROFILE, "归因 = 声明的那个实例（run_feishu 传的就是裸 profile id）"
        assert approved is True, "人工批准后应当放行（不再一刀切 fail-closed）"
        assert _targets(rec) == [SESSION_CHAT], "卡片落在发起操作的会话里（不回落）"

    def test_undeclared_identity_is_recorded_as_unknown(self, tmp_path, monkeypatch):
        """未声明身份：归因如实记 ``agent:unknown``，**不再**写成框架默认实例名。

        运行身份（路径 / 权限判据）仍回落框架默认 —— 归因与运行身份是两轨。
        """
        sg.set_session(SESSION_CHAT, sg.SelfIdentity.attribution_profile_id())

        req, rec, approved = self._request_in_worker(monkeypatch, tmp_path)

        assert sg.SelfIdentity.attribution_profile_id() == ""
        assert sg.SelfIdentity.profile_id() == DEFAULT_PROFILE, "运行身份回落不受影响"
        assert req.requester == "agent:unknown", f"未声明身份不得记成 {DEFAULT_PROFILE}"
        assert req.chat_id == SESSION_CHAT
        assert approved is True


# ══════════════════════════════════════════════════════════════════════
# 4 · 无会话上下文 ⇒ 显式配置的落地渠道（验收 1）
# ══════════════════════════════════════════════════════════════════════


class TestExplicitEnvChannelFallback:
    def test_env_channel_used_when_identity_undeclared(self, monkeypatch):
        """未声明 profile 但**显式**配了落地渠道 ⇒ 用它（明确意图，不是猜 profile）。"""
        monkeypatch.setenv("FEISHU_HOME_CHANNEL", ENV_CHAT)

        assert profile_home_channel() == ENV_CHAT
        assert default_home_channel() == ENV_CHAT

    def test_declared_profile_yaml_wins_over_env(self, tmp_path, monkeypatch):
        """声明了 profile ⇒ 只认它的 profile.yaml（env 不参与，避免误投隔壁屋）。"""
        _write_profile(tmp_path / "profiles", HOME_CHAT)
        monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(tmp_path / "profiles"))
        monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)
        monkeypatch.setenv("FEISHU_HOME_CHANNEL", ENV_CHAT)

        assert profile_home_channel() == HOME_CHAT

    def test_nothing_configured_returns_empty(self):
        """profile 与落地渠道都没有 ⇒ 空串（由调用方告警 + 留痕，绝不静默）。"""
        assert profile_home_channel() == ""

    def test_real_feishu_payload_targets_explicit_channel(self, monkeypatch):
        """真件口径：飞书请求体的 ``receive_id`` = 显式配置的渠道（贴证据）。"""
        monkeypatch.setenv("FEISHU_HOME_CHANNEL", ENV_CHAT)

        from shepherd.gateway import feishu_adapter as mod

        mod._token_cache["token"] = ""
        mod._token_cache["expires_at"] = 0.0
        approval = FeishuApprovalAdapter(
            FeishuAdapter(app_id="cli_x", app_secret="s").send_rich, locale="zh"
        )
        req = _approval_request()
        with patch.object(
            mod.httpx.AsyncClient, "post"
        ) as mock_post:
            auth = MagicMock()
            auth.json.return_value = {"code": 0, "tenant_access_token": "tok", "expire": 7200}
            auth.raise_for_status.return_value = None
            sent = MagicMock()
            sent.json.return_value = {"code": 0, "data": {"message_id": "om_approval"}}
            sent.raise_for_status.return_value = None
            mock_post.side_effect = [auth, sent]

            assert asyncio.run(approval.send_approval_request("", req)) is True

        payload = mock_post.call_args.kwargs["json"]
        assert payload["receive_id"] == ENV_CHAT, "无会话时卡片必须送到显式配置的渠道"
        assert payload["msg_type"] == "interactive"


def _approval_request():
    from shepherd.approval.engine import ApprovalRequest

    return ApprovalRequest(
        id="apv-session-ctx-1",
        action="code.modify",
        target="src/shepherd/x.py",
        risk_level="P0",
        requester=f"agent:{PROFILE}",
        chat_id="",
        context=json.dumps({"tool": "terminal"}),
        created_at="2026-09-25 15:00:00",
    )


# ══════════════════════════════════════════════════════════════════════
# 5 · fail-closed 不变 + 有会话时逐字不变（验收 4/5）
# ══════════════════════════════════════════════════════════════════════


class TestSemanticsUnchanged:
    def test_no_target_still_fails_closed_fast(self, tmp_path, capsys):
        """回落也不可用 ⇒ 立即 timeout（fail-closed 不因加了兜底而放宽）+ 告警留痕。"""
        engine = ApprovalEngine(db_path=str(tmp_path / "approval.db"))
        adapter = FeishuApprovalAdapter(_Recorder(), home_channel_fn=lambda: "")

        t0 = time.monotonic()
        req = asyncio.run(
            engine.request(
                "code.modify", "src/shepherd/x.py", risk_level="P0",
                requester="agent:unknown", chat_id="", timeout=30, adapter=adapter,
            )
        )
        elapsed = time.monotonic() - t0

        assert req.status == "timeout"
        assert not req.approved()
        assert elapsed < 5
        out = capsys.readouterr().out
        assert REASON_NO_TARGET in out, "无路可发必须告警（绝不静默）"
        assert "result=fail" in out, "失败也要留痕"

    def test_session_context_never_consults_fallback(self, capsys):
        """有会话上下文 ⇒ 回落渠道一次都不查（行为逐字不变）。"""
        rec = _Recorder()
        calls: list[int] = []

        def _home() -> str:
            calls.append(1)
            return HOME_CHAT

        adapter = FeishuApprovalAdapter(rec, locale="zh", home_channel_fn=_home)
        assert asyncio.run(adapter.send_approval_request(SESSION_CHAT, _approval_request())) is True

        assert _targets(rec) == [SESSION_CHAT]
        assert calls == [], "有会话上下文时不得触碰回落渠道"
        line = [x for x in capsys.readouterr().out.splitlines() if "[card]" in x][0]
        assert "result=ok" in line and REASON_NO_SESSION_FALLBACK not in line

    def test_fallback_path_still_warns_and_traces(self, capsys, monkeypatch):
        """回落路径照旧：告警一行 + ``[card]`` 留痕一行（Flute-5/8 能力不丢）。"""
        monkeypatch.setenv("FEISHU_HOME_CHANNEL", ENV_CHAT)
        rec = _Recorder()
        adapter = FeishuApprovalAdapter(rec, locale="zh")

        assert asyncio.run(adapter.send_approval_request("", _approval_request())) is True

        out = capsys.readouterr().out
        assert "[approval] " in out and "fallback" in out
        assert REASON_NO_SESSION_FALLBACK in out
        assert ENV_CHAT not in out, "红线：日志里不落真实会话 id"
        assert "result=ok" in out


# ══════════════════════════════════════════════════════════════════════
# 6 · 身份读取单点：归因如实、运行身份不受影响（验收 3）
# ══════════════════════════════════════════════════════════════════════


class TestIdentityTwoTracks:
    def test_undeclared_identity_two_tracks(self):
        """未声明：归因 ⇒ 空（如实未知）；运行身份 ⇒ 框架默认（结构性回落）。"""
        assert roles.env_profile_id() == ""
        assert roles.profile_id_is_explicit() is False
        assert roles.current_profile_id() == DEFAULT_PROFILE
        assert sg.SelfIdentity.attribution_profile_id() == ""
        assert sg.SelfIdentity.profile_id() == DEFAULT_PROFILE
        assert card_trace.current_agent() == "", "留痕归因不得伪造默认实例名"

    def test_declared_identity_two_tracks(self, monkeypatch):
        """显式声明：两轨取值相同（都是声明的那个实例）。"""
        monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)

        assert roles.env_profile_id() == PROFILE
        assert roles.profile_id_is_explicit() is True
        assert roles.current_profile_id() == PROFILE
        assert sg.SelfIdentity.attribution_profile_id() == PROFILE
        assert card_trace.current_agent() == PROFILE

    def test_blank_env_is_not_an_identity(self, monkeypatch):
        """空串 / 空白 ``SHEPHERD_PROFILE`` ⇒ 视作未声明（不把空串当成实例名）。"""
        monkeypatch.setenv("SHEPHERD_PROFILE", "   ")

        assert roles.env_profile_id() == ""
        assert roles.current_profile_id() == DEFAULT_PROFILE
        assert sg.SelfIdentity.attribution_profile_id() == ""

    def test_attribution_reads_are_single_sourced(self):
        """源码守住「读取单点」：其它模块不得再自己读 ``SHEPHERD_PROFILE``。"""
        repo = Path(__file__).resolve().parents[1]
        for rel in (
            "src/shepherd/gateway/card_trace.py",
            "src/shepherd/_feishu_bridge.py",
            "src/shepherd/security/self_guard.py",
            "src/shepherd/gateway/run_feishu.py",
        ):
            text = (repo / rel).read_text(encoding="utf-8")
            assert 'environ.get("SHEPHERD_PROFILE"' not in text, (
                f"{rel} 应当走 security/roles 的读取单点（env_profile_id / current_profile_id）"
            )
