"""无会话上下文的审批 ⇒ 回落 home channel + 告警留痕（fail-closed 不变）。

背景 · Why:

    实测日志里连续出现::

        [approval] adapter send returned False, fail-closed: apv-XXXX

    根因：发起审批的上下文**没有会话**（工具调用 / 分身 / 非会话回合）
    ⇒ ``chat_id`` 为空 ⇒ 适配器**尚未尝试发送**就 ``return False``；
    引擎照旧 fail-closed（安全上正确），但审批**无声消失** ——
    **人不知道要批 ⇒ 流程卡死**。

本文件把该卡的验收标准机检化 · Acceptance:

    1. 无会话上下文的审批 ⇒ **送达人类**（本 profile 的 home channel）——
       真件口径：证据落在**飞书请求体**的 ``receive_id`` 上（真 ``FeishuAdapter``
       ＋ 桩 HTTP），不是模块内部变量；
    2. **且留痕一行**（说明回落原因与目标；真实会话 id 被遮蔽）；
    3. 没有富形态出口（未接线）⇒ **有告警 + 留痕**（不得静默 ``return False``）；
    4. 回落也不可用 ⇒ **仍然 fail-closed**（引擎立即 timeout，不因加了回落而放宽）；
    5. 有会话上下文时 ⇒ 行为**逐字不变**（不碰 home channel）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shepherd._feishu_bridge import profile_home_channel  # noqa: E402
from shepherd.approval.adapters import (  # noqa: E402
    REASON_NO_EGRESS,
    REASON_NO_SESSION_FALLBACK,
    REASON_NO_TARGET,
    FeishuApprovalAdapter,
    default_home_channel,
)
from shepherd.approval.engine import ApprovalEngine, ApprovalRequest  # noqa: E402
from shepherd.gateway.feishu_adapter import FeishuAdapter  # noqa: E402
from shepherd.message_form import RichForm  # noqa: E402

#: 本 profile 的飞书 home channel（占位值：非真实会话 id）
HOME_CHAT = "oc_TEST_HOME_CHAT"
#: 有会话上下文时的来源会话（占位值）
SESSION_CHAT = "oc_TEST_SESSION_CHAT"
#: 测试用 profile 名（词表安全：不带团队实例名前缀）
PROFILE = "agent-a"
HUMAN = "ou_TEST_HUMAN"


def _req(**kw) -> ApprovalRequest:
    base = dict(
        id="apv-no-session-1",
        action="config.modify",
        target="config.yaml",
        risk_level="P1",
        requester="agent:" + PROFILE,
        chat_id="",
        context=json.dumps({"path": "config.yaml"}),
        created_at="2026-09-25 12:00:00",
    )
    base.update(kw)
    return ApprovalRequest(**base)


def _write_profile(root: Path, home: str, profile: str = PROFILE) -> None:
    """在临时 profiles 根下写一个带 home channel 的 profile.yaml。"""
    d = root / profile
    d.mkdir(parents=True, exist_ok=True)
    (d / "profile.yaml").write_text(
        "deployment:\n  home_channel:\n    feishu_chat_id: " + home + "\n",
        encoding="utf-8",
    )


def _stub_feishu_http(mock_post) -> None:
    """飞书出站桩：① 取 tenant token ② 发消息（与既有真件测试同一手法）。"""
    auth = MagicMock()
    auth.json.return_value = {"code": 0, "tenant_access_token": "tok", "expire": 7200}
    auth.raise_for_status.return_value = None
    sent = MagicMock()
    sent.json.return_value = {"code": 0, "data": {"message_id": "om_approval"}}
    sent.raise_for_status.return_value = None
    mock_post.side_effect = [auth, sent]


class _Recorder:
    """假富形态出口：记录 ``(target, form)``，可令其抛错（异常路径回归用）。"""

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


def _card_lines(out: str) -> list[str]:
    return [line for line in out.splitlines() if "[card]" in line]


# ══════════════════════════════════════════════════════════════════════
# 1 · 无会话上下文 ⇒ 回落到 home channel（验收 1 & 2）
# ══════════════════════════════════════════════════════════════════════


class TestNoSessionFallsBackToHome:
    def test_card_reaches_home_channel(self):
        """无会话上下文 ⇒ 卡片发给 home channel（人批得了：按钮在）。"""
        rec = _Recorder()
        adapter = FeishuApprovalAdapter(rec, locale="zh", home_channel_fn=lambda: HOME_CHAT)

        assert asyncio.run(adapter.send_approval_request("", _req())) is True

        assert _targets(rec) == [HOME_CHAT]
        form = rec.sent[0][1]
        assert form.kind == "approval"
        assert [a.action for a in form.actions] == ["approve", "reject"]

    def test_blank_session_chat_id_is_treated_as_no_session(self):
        """``chat_id`` 只可能是空白（拼接产物）⇒ 同样按「无会话」处理（回落）。"""
        rec = _Recorder()
        adapter = FeishuApprovalAdapter(rec, locale="zh", home_channel_fn=lambda: HOME_CHAT)

        assert asyncio.run(adapter.send_approval_request("   ", _req())) is True
        assert _targets(rec) == [HOME_CHAT]

    def test_trace_line_names_reason_and_masked_target(self, capsys):
        """留痕**一行**：回落原因 + 目标（遮蔽形态）；真实会话 id 绝不落日志。"""
        rec = _Recorder()
        adapter = FeishuApprovalAdapter(rec, locale="zh", home_channel_fn=lambda: HOME_CHAT)
        asyncio.run(adapter.send_approval_request("", _req()))

        out = capsys.readouterr().out
        lines = _card_lines(out)
        assert len(lines) == 1, f"一张卡一行痕，实际 {lines}"
        line = lines[0]
        assert "approval" in line
        assert "result=ok" in line
        assert REASON_NO_SESSION_FALLBACK in line  # 回落原因
        assert "chat=oc_***#" in line              # 目标（遮蔽）
        assert HOME_CHAT not in out                # 红线：不落真实会话 id
        assert "[approval] " in out and "fallback" in out  # 告警（可 grep 的服务日志）


# ══════════════════════════════════════════════════════════════════════
# 2 · 无路可发 ⇒ 告警 + 留痕，绝不静默（验收 3）
# ══════════════════════════════════════════════════════════════════════


class TestNoTargetIsNeverSilent:
    def test_no_home_channel_warns_and_returns_false(self, capsys):
        """无会话 **且** 未配 home channel ⇒ False（fail-closed 不变）+ 告警 + 留痕。"""
        rec = _Recorder()
        adapter = FeishuApprovalAdapter(rec, home_channel_fn=lambda: "")

        assert asyncio.run(adapter.send_approval_request("", _req())) is False
        assert rec.sent == []

        out = capsys.readouterr().out
        assert "[approval] " in out                    # 告警
        assert REASON_NO_TARGET in out                 # 原因
        assert "result=fail" in out                    # 留痕（失败也留）

    def test_missing_egress_warns_and_returns_false(self, capsys):
        """未接线（没有富形态出口）⇒ 告警 + 留痕（不得静默 return False）。"""
        adapter = FeishuApprovalAdapter(None, home_channel_fn=lambda: HOME_CHAT)

        assert asyncio.run(adapter.send_approval_request(SESSION_CHAT, _req())) is False

        out = capsys.readouterr().out
        assert REASON_NO_EGRESS in out
        assert "result=fail" in out

    def test_broken_home_channel_probe_is_not_fatal(self, capsys):
        """回落解析器自己炸了 ⇒ 视作未配（告警 + 留痕 + False），不把主链路炸成异常。"""

        def broken() -> str:
            raise RuntimeError("probe down")

        adapter = FeishuApprovalAdapter(_Recorder(), home_channel_fn=broken)

        assert asyncio.run(adapter.send_approval_request("", _req())) is False

        out = capsys.readouterr().out
        assert "home channel probe failed" in out
        assert REASON_NO_TARGET in out


# ══════════════════════════════════════════════════════════════════════
# 3 · 有会话上下文 ⇒ 逐字不变（验收 5）；发送异常照旧抛出
# ══════════════════════════════════════════════════════════════════════


class TestSessionPathUnchanged:
    def test_session_target_wins_and_home_is_not_consulted(self, capsys):
        rec = _Recorder()
        calls: list[int] = []

        def home() -> str:
            calls.append(1)
            return HOME_CHAT

        adapter = FeishuApprovalAdapter(rec, locale="zh", home_channel_fn=home)

        assert asyncio.run(adapter.send_approval_request(SESSION_CHAT, _req())) is True

        assert _targets(rec) == [SESSION_CHAT]
        assert calls == [], "有会话上下文不得触碰 home channel（回落分支不该被走到）"
        line = _card_lines(capsys.readouterr().out)[0]
        assert "result=ok" in line
        assert "reason=" not in line, "未回落 ⇒ 不留回落原因"

    def test_egress_exception_still_propagates(self, capsys):
        """发送抛错 ⇒ 照旧抛出（引擎据此 fail-closed），但失败也留痕。"""
        rec = _Recorder(boom=RuntimeError("card api denied"))
        adapter = FeishuApprovalAdapter(rec, home_channel_fn=lambda: HOME_CHAT)

        with pytest.raises(RuntimeError, match="card api denied"):
            asyncio.run(adapter.send_approval_request("", _req()))

        out = capsys.readouterr().out
        assert "result=fail" in out
        assert "card api denied" in out
        assert REASON_NO_SESSION_FALLBACK in out  # 失败留痕里也带上「这是回落路径」


# ══════════════════════════════════════════════════════════════════════
# 4 · 默认回落目标 = 既有单一真源（profile.yaml 的 home channel）
# ══════════════════════════════════════════════════════════════════════


class TestDefaultHomeChannelResolver:
    @pytest.fixture
    def profiles_dir(self, tmp_path, monkeypatch) -> Path:
        root = tmp_path / "profiles"
        _write_profile(root, HOME_CHAT)
        monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(root))
        monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)
        return root

    def test_reads_profile_yaml_single_source(self, profiles_dir):
        """默认解析器读的是 ``deployment.home_channel.feishu_chat_id``（单一真源）。"""
        assert profile_home_channel() == HOME_CHAT
        assert default_home_channel() == HOME_CHAT

    def test_adapter_without_injection_uses_profile(self, profiles_dir):
        """生产接线不注入也能回落（默认解析器读本 profile 的配置）。"""
        rec = _Recorder()
        adapter = FeishuApprovalAdapter(rec, locale="zh")

        assert asyncio.run(adapter.send_approval_request("", _req())) is True
        assert _targets(rec) == [HOME_CHAT]

    def test_unset_profile_does_not_guess(self, monkeypatch):
        """无任何依据 ⇒ 空串（**绝不猜** profile：猜错会叫到别家的人）。

        ⚠️ 「不猜 profile」≠「忽略显式配置的落地渠道」：未声明 ``SHEPHERD_PROFILE``
        时进程会认**显式**配置的 ``FEISHU_HOME_CHANNEL``（明确意图，见
        ``test_approval_session_context.py``）。本用例把两者都清掉，
        验的是「连显式渠道也没有」时的保守行为。
        """
        monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
        monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
        monkeypatch.delenv("FEISHU_HOME_CHANNEL", raising=False)

        assert profile_home_channel() == ""
        assert default_home_channel() == ""

    def test_missing_profile_file_returns_empty(self, tmp_path, monkeypatch):
        """profile 目录里没有 profile.yaml ⇒ 空串（由调用方告警，不静默）。"""
        monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(tmp_path / "nowhere"))
        monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)

        assert default_home_channel() == ""


# ══════════════════════════════════════════════════════════════════════
# 5 · 真件口径：真 FeishuAdapter + 桩 HTTP ⇒ 证据落在飞书请求体（验收 1）
# ══════════════════════════════════════════════════════════════════════


class TestRealFeishuPayload:
    @pytest.fixture(autouse=True)
    def _clear_token_cache(self):
        from shepherd.gateway import feishu_adapter as mod

        mod._token_cache["token"] = ""
        mod._token_cache["expires_at"] = 0.0

    @staticmethod
    def _approval_adapter_with_profile(tmp_path, monkeypatch):
        """不注入回落目标 —— 走**默认解析器**（profile.yaml），与生产同一条路。"""
        root = tmp_path / "profiles"
        _write_profile(root, HOME_CHAT)
        monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(root))
        monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)
        return FeishuApprovalAdapter(
            FeishuAdapter(app_id="cli_x", app_secret="s").send_rich, locale="zh"
        )

    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_receive_id_is_home_channel_when_no_session(
        self, mock_post, tmp_path, monkeypatch
    ):
        """无会话上下文的审批 ⇒ 飞书请求体的 ``receive_id`` = **home channel**。"""
        _stub_feishu_http(mock_post)
        approval = self._approval_adapter_with_profile(tmp_path, monkeypatch)

        assert asyncio.run(approval.send_approval_request("", _req())) is True

        payload = mock_post.call_args.kwargs["json"]
        assert payload["receive_id"] == HOME_CHAT, "卡片必须送到人类看得见的地方"
        assert payload["msg_type"] == "interactive"
        card = json.loads(payload["content"])
        assert card["header"]["template"] == "orange"  # P1（视觉分级不变）
        buttons = card["elements"][1]["actions"]
        cb = FeishuApprovalAdapter().parse_callback(
            {
                "event": {
                    "action": {"value": buttons[0]["value"]},
                    "operator": {"open_id": HUMAN},
                }
            }
        )
        assert cb is not None
        assert (cb.approval_id, cb.action, cb.decided_by) == (
            "apv-no-session-1",
            "approve",
            HUMAN,
        )

    @patch("shepherd.gateway.feishu_adapter.httpx.AsyncClient.post")
    def test_receive_id_is_session_chat_when_present(
        self, mock_post, tmp_path, monkeypatch
    ):
        """有会话上下文 ⇒ ``receive_id`` 仍是来源会话（回落不夺权）。"""
        _stub_feishu_http(mock_post)
        approval = self._approval_adapter_with_profile(tmp_path, monkeypatch)

        assert asyncio.run(approval.send_approval_request(SESSION_CHAT, _req())) is True

        assert mock_post.call_args.kwargs["json"]["receive_id"] == SESSION_CHAT


# ══════════════════════════════════════════════════════════════════════
# 6 · 引擎层：fail-closed 语义不变（验收 4）—— 不因加了回落而放宽
# ══════════════════════════════════════════════════════════════════════


class TestEngineFailClosedUnchanged:
    @pytest.fixture
    def engine(self, tmp_path) -> ApprovalEngine:
        return ApprovalEngine(db_path=str(tmp_path / "approval.db"))

    def test_no_session_without_home_still_times_out_fast(self, engine, capsys):
        """回落不可用 ⇒ **立即** timeout（fail-closed），绝不挂等到 TTL。"""
        adapter = FeishuApprovalAdapter(_Recorder(), home_channel_fn=lambda: "")

        t0 = time.monotonic()
        req = asyncio.run(
            engine.request(
                "config.modify", "config.yaml", risk_level="P1",
                chat_id="", timeout=30, adapter=adapter,
            )
        )
        elapsed = time.monotonic() - t0

        assert req.status == "timeout"
        assert not req.approved()
        assert engine.get(req.id).status == "timeout"
        assert elapsed < 5, f"应立即 fail-closed，实际等了 {elapsed:.1f}s"
        assert "fail-closed" in capsys.readouterr().out

    @pytest.mark.parametrize(
        "decision,expected",
        [("approve", "approved"), ("reject", "rejected")],
    )
    def test_fallback_send_waits_for_human_decision(self, engine, decision, expected):
        """回落成功 ⇒ 卡片确实发出去了 ⇒ 流程**照旧等人类决策**（不自动通过）。"""
        rec = _Recorder()
        adapter = FeishuApprovalAdapter(rec, home_channel_fn=lambda: HOME_CHAT)

        async def flow() -> ApprovalRequest:
            task = asyncio.create_task(
                engine.request(
                    "config.modify", "config.yaml", risk_level="P1",
                    chat_id="", timeout=30, adapter=adapter,
                )
            )
            await asyncio.sleep(0.05)
            pending = engine.list_pending()
            assert len(pending) == 1
            await engine.resolve(pending[0].id, decision, decided_by=HUMAN)
            return await task

        req = asyncio.run(flow())

        assert req.status == expected
        assert req.approved() is (decision == "approve")
        assert req.decided_by == HUMAN
        assert _targets(rec) == [HOME_CHAT]
