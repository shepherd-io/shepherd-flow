"""#175 · ``story(action="update"|"assign")`` 的 ``caller_unknown`` 诊断信息。

背景：独立实例没有 Flute 端点时所有 profile 都没有 ``agent.json``，``tools/issue.py``
的两个 caller 分支过去只回同一句 ``caller_unknown``，不说明是「SHEPHERD_PROFILE /
当前 profile 缺失」还是「profile 已知但身份解析不到」。

本文件钉住四件事：

1. 两种原因都有结构化诊断，且 ``error`` 仍是 ``caller_unknown``（旧调用方兼容）：
   - 无 caller profile ⇒ ``reason="caller_profile_missing"`` + ``next_action``；
   - caller 已知但无 uid ⇒ ``reason="identity_unresolved"`` + ``profile`` +
     ``detail``（``resolve_identity`` 的 status/detail）+ ``next_action``；
2. 诊断信封**不带**凭据 / 密钥（agent.json 里的 ``agent_key`` 不出现在返回串里）；
3. update / assign 共用**同一个** helper（不复制文案）；
4. 正常身份路径不回归：有 ``agent.json`` 时 credential.uid 解析正确、走命令层。

定向测试：不跑全量 pytest。
"""

from __future__ import annotations

import json

import pytest

import shepherd.tools.issue as issue_mod

UID = "AGENTA0000000001"
SECRET_KEY = "shepk_secret_175_should_never_leak"
PRJ_PROFILE = "standalone-agent"  # 没有 agent.json 的 profile


@pytest.fixture(autouse=True)
def _isolated_identity(tmp_path, monkeypatch):
    """临时 ``SHEPHERD_HOME`` / profiles / identity.db —— 别读到真实实例数据。"""
    home = tmp_path / "home"
    profiles = tmp_path / "profiles"
    profiles.mkdir(parents=True)
    home.mkdir(parents=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILES_DIR", str(profiles))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(home / "identity.db"))
    monkeypatch.setenv("SHEPHERD_PROFILE", "some-other-profile")
    for var in ("SHEPHERD_AGENT_UID", "SHEPHERD_AGENT_KEY", "SHEPHERD_FLUTE_ENDPOINT"):
        monkeypatch.delenv(var, raising=False)
    yield profiles, home


def _write_agent_json(profiles, profile_id: str, uid: str, *, key: str = "") -> None:
    path = profiles / profile_id / "agent.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    record = {"uid": uid, "handle": profile_id}
    if key:
        record["agent_key"] = key
    path.write_text(json.dumps(record), encoding="utf-8")
    path.chmod(0o600)


# ══════════════════════════════════════════════════════════════════════
# 1 · 两种原因的 error / reason / detail / profile / next_action
# ══════════════════════════════════════════════════════════════════════


class TestCallerProfileMissing:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "kwargs", "verb"),
        [
            ("assign", {"assignee": "someone"}, "指派"),
            ("update", {"title": "新标题"}, "修改"),
        ],
    )
    async def test_reason_profile_missing(self, monkeypatch, action, kwargs, verb):
        monkeypatch.setattr(issue_mod, "_create_caller", lambda: "")
        out = json.loads(
            await issue_mod.handler(action=action, story_id="st-1", **kwargs)
        )
        assert out["error"] == "caller_unknown"
        assert out["reason"] == "caller_profile_missing"
        assert "SHEPHERD_PROFILE" in out["message"]
        assert "profile" in out["message"]
        assert verb in out["message"], "message 要点明被拒的是哪件事"
        assert "SHEPHERD_PROFILE" in out["next_action"]
        assert "profile" not in out
        assert "detail" not in out


class TestIdentityUnresolved:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("action", "kwargs", "verb"),
        [
            ("assign", {"assignee": "someone"}, "指派"),
            ("update", {"title": "新标题"}, "修改"),
        ],
    )
    async def test_reason_identity_unresolved_with_detail(
        self, monkeypatch, _isolated_identity, action, kwargs, verb
    ):
        monkeypatch.setattr(issue_mod, "_create_caller", lambda: PRJ_PROFILE)
        out = json.loads(
            await issue_mod.handler(action=action, story_id="st-1", **kwargs)
        )
        assert out["error"] == "caller_unknown"
        assert out["reason"] == "identity_unresolved"
        assert out["profile"] == PRJ_PROFILE
        assert out["detail"]["status"] == "unknown"
        assert isinstance(out["detail"]["detail"], str) and out["detail"]["detail"]
        assert "agent.json" in out["message"]
        assert verb in out["message"]
        assert "deployment.flute.endpoint" in out["next_action"]
        assert "agent-invite" in out["next_action"]
        assert "identity.ensure_registered()" in out["next_action"]
        assert "shepherd ownership import-agents" in out["next_action"]
        assert "agent_key" not in out

    @pytest.mark.asyncio
    async def test_corrupt_agent_json_reports_failed_detail_without_secret(
        self, monkeypatch, _isolated_identity
    ):
        profiles, _ = _isolated_identity
        bad = profiles / PRJ_PROFILE / "agent.json"
        bad.parent.mkdir(parents=True, exist_ok=True)
        # 坏 JSON 里也放一份凭据串：诊断绝不能把它回显出去
        bad.write_text('{"agent_key": "' + SECRET_KEY + '", "uid": ', encoding="utf-8")
        monkeypatch.setattr(issue_mod, "_create_caller", lambda: PRJ_PROFILE)
        raw = await issue_mod.handler(
            action="update", story_id="st-1", title="x"
        )
        out = json.loads(raw)
        assert out["error"] == "caller_unknown"
        assert out["reason"] == "identity_unresolved"
        assert out["profile"] == PRJ_PROFILE
        assert out["detail"]["status"] == "failed"
        assert SECRET_KEY not in raw, "诊断信封不得回显凭据材料"

    @pytest.mark.asyncio
    async def test_credential_exception_still_diagnoses(
        self, monkeypatch, _isolated_identity
    ):
        """``_caller_credential`` 返回 ``None``（如解析抛错）也走同一条诊断。"""
        monkeypatch.setattr(issue_mod, "_create_caller", lambda: PRJ_PROFILE)
        monkeypatch.setattr(issue_mod, "_caller_credential", lambda _pid: None)
        out = json.loads(
            await issue_mod.handler(action="assign", story_id="st-1", assignee="someone")
        )
        assert out["reason"] == "identity_unresolved"
        assert out["profile"] == PRJ_PROFILE
        assert "detail" in out


# ══════════════════════════════════════════════════════════════════════
# 2 · update / assign 共用同一个 helper
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_both_actions_route_through_shared_resolver(monkeypatch):
    calls: list[str] = []
    sentinel = json.dumps({"error": "caller_unknown", "reason": "probe"}, ensure_ascii=False)

    def _fake_resolve(verb: str):
        calls.append(verb)
        return None, sentinel

    monkeypatch.setattr(issue_mod, "_resolve_caller", _fake_resolve)
    assign_out = await issue_mod.handler(
        action="assign", story_id="st-1", assignee="someone"
    )
    update_out = await issue_mod.handler(
        action="update", story_id="st-1", title="t"
    )
    assert assign_out == sentinel and update_out == sentinel
    assert calls == ["指派", "修改"]


# ══════════════════════════════════════════════════════════════════════
# 3 · 正常身份路径不回归
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_resolved_identity_path_reaches_commands_with_uid(
    monkeypatch, _isolated_identity
):
    from shepherd.flow import commands as flow_commands

    profiles, _ = _isolated_identity
    _write_agent_json(profiles, PRJ_PROFILE, UID, key=SECRET_KEY)
    monkeypatch.setattr(issue_mod, "_create_caller", lambda: PRJ_PROFILE)

    seen: dict[str, object] = {}

    def _fake_update(credential, **kwargs):  # noqa: ANN001 — 测试桩
        seen["update_uid"] = credential.uid
        return flow_commands.CommandResult(
            True, "", 200, {"issue_id": kwargs["issue_id"], "changed": True}
        )

    def _fake_assign(credential, **kwargs):  # noqa: ANN001 — 测试桩
        seen["assign_uid"] = credential.uid
        return flow_commands.CommandResult(
            True, "", 200, {"issue_id": kwargs["issue_id"], "assignee": kwargs["assignee_uid"]}
        )

    monkeypatch.setattr(flow_commands, "update_issue", _fake_update)
    monkeypatch.setattr(flow_commands, "assign_issue", _fake_assign)

    update_out = json.loads(
        await issue_mod.handler(action="update", story_id="st-1", title="新标题")
    )
    assert update_out.get("ok") is True, update_out
    assert seen["update_uid"] == UID

    assign_out = json.loads(
        await issue_mod.handler(
            action="assign", story_id="st-1", assignee="someone"
        )
    )
    assert assign_out.get("ok") is True, assign_out
    assert seen["assign_uid"] == UID
