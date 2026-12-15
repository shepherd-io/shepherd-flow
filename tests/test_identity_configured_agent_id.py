"""#103 · ``deployment.flute.agent_id`` 在所有出站 / 回显调用点与鉴权路径一致生效。

背景：``identity.agent_id(explicit=…)`` 此前只有 Flute adapter 工厂传值，其余调用点
（``send_message`` / ``transport`` / ``flute_closure`` / ``web.convapi`` /
``profile_binding_facts``）都不传 ⇒ 同一个 profile 出现两个出站身份：
adapter 用手工配置的 ``hermes:jovi``，其它路径回落到 ``shepherd:<profile>``
（牧笛 401 ``unknown_sender``；归属绑定也按不合法的 uid 查不到）。

单点解析放在 :func:`shepherd.identity.agent_id`：没有 ``agent.json`` 时读
``profile.yaml → deployment.flute.agent_id``，``explicit`` 参数保留兼容；
鉴权走 :func:`shepherd.identity.authz_uid`（只认 uid，不把回落串当 uid）。
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import importlib
import json
import threading

import _flow_foundation_db as fx
import pytest

from shepherd import flute_closure, identity
from shepherd.identity_store import IdentityStore
from shepherd.plugins import registry
from shepherd.plugins.registry import PlatformSpec

UID = "9F2KQ7M4XPRT6VWZ"
UID_B = "3M8NPQR2TVWX4ZAB"
OWNER = "YE18CQTP5NK73TG1"
LEGACY = "shepherd:probe-agent"
CONFIGURED = "hermes:jovi"


def _write_profile(home, *, agent_id: str | None = CONFIGURED, name: str = "探针羊") -> None:
    lines = ["profile:", f"  name: {name}"]
    if agent_id is not None:
        lines += [
            "deployment:",
            "  flute:",
            f"    agent_id: {agent_id}",
        ]
    path = home / "profiles" / "probe-agent" / "profile.yaml"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


@pytest.fixture
def home(tmp_path, monkeypatch):
    """只有 ``probe-agent`` 的临时实例目录（不碰真实 ``~/.shepherd``）。"""
    base = tmp_path / "shepherd-home"
    profile_dir = base / "profiles" / "probe-agent"
    profile_dir.mkdir(parents=True)
    _write_profile(base)
    monkeypatch.setenv("SHEPHERD_HOME", str(base))
    monkeypatch.setenv("SHEPHERD_PROFILE", "probe-agent")
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(base / "data" / "identity.db"))
    for var in (
        "SHEPHERD_AGENT_UID",
        "SHEPHERD_AGENT_KEY",
        "SHEPHERD_FLUTE_ENDPOINT",
        "SHEPHERD_AGENT_ID",
        "SHEPHERD_HANDLE_SUFFIX",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(identity, "_configured_identity_warned", set())
    registry.reset_for_tests()
    yield base
    registry.reset_for_tests()


def _write_agent(base, uid: str = UID) -> None:
    path = base / "profiles" / "probe-agent" / "agent.json"
    path.write_text(
        json.dumps({"uid": uid, "handle": "probe-agent", "agent_key": "flute_ak_test"}),
        encoding="utf-8",
    )
    path.chmod(0o600)


# ══════════════════════════════════════════════════════════════════════
# ① 单点解析：配置了 deployment.flute.agent_id，无 agent.json ⇒ 所有调用点同值
# ══════════════════════════════════════════════════════════════════════


def test_configured_agent_id_is_shared_by_every_outbound_call_site(home):
    from shepherd.plugins.platforms.flute import adapter_factory
    from shepherd.plugins.platforms.flute.transport import FluteTransport
    from shepherd.plugins.platforms.web import convapi

    sm = importlib.import_module("shepherd.tools.send_message")

    assert identity.uid() == "", "没有 agent.json"
    assert identity.agent_id() == CONFIGURED

    adapter = adapter_factory(
        PlatformSpec(
            name="flute",
            profile="probe-agent",
            config={"endpoint": "http://127.0.0.1:1", "channels": []},
        )
    )

    sent = {}
    with _fake_flute() as (server, api_base):
        asyncio.run(FluteTransport(endpoint=api_base).send_text("probe-peer", "hi"))
        sent = server.record[-1]

    values = {
        "identity.agent_id": identity.agent_id(),
        "adapter_factory": adapter.agent_id,
        "transport_body_sender": sent["body"]["sender"],
        "send_message._self_agent_id": sm._self_agent_id(),
        "flute_closure._self_agent_id": flute_closure._self_agent_id(),
        "web_convapi._self_agent_id": convapi._self_agent_id(),
    }
    assert values == {name: CONFIGURED for name in values}, values
    # 回显过滤用的是同一个身份值
    assert adapter.is_self_sender({"id": "m1", "sender": CONFIGURED}) is True


def test_explicit_argument_still_wins_over_profile_config(home):
    """Flute adapter 的显式配置仍以显式参数为准；配置只是缺省值。"""
    from shepherd.plugins.platforms.flute import adapter_factory

    assert identity.agent_id("probe-agent", explicit="shepherd:explicit") == "shepherd:explicit"

    adapter = adapter_factory(
        PlatformSpec(
            name="flute",
            profile="probe-agent",
            config={"endpoint": "http://127.0.0.1:1", "agent_id": "shepherd:explicit"},
        )
    )
    assert adapter.agent_id == "shepherd:explicit"


def test_agent_json_and_uid_env_keep_their_priority(home, monkeypatch):
    """``agent.json`` / ``SHEPHERD_AGENT_UID`` 的优先级不变（uid 压过配置值）。"""
    from shepherd.plugins.platforms.flute import adapter_factory

    monkeypatch.setenv("SHEPHERD_AGENT_UID", UID_B)
    assert identity.agent_id() == UID_B

    _write_agent(home, UID)
    assert identity.agent_id() == UID, "agent.json 仍压过环境变量与配置值"
    adapter = adapter_factory(
        PlatformSpec(
            name="flute",
            profile="probe-agent",
            config={"endpoint": "http://127.0.0.1:1", "agent_id": CONFIGURED},
        )
    )
    assert adapter.agent_id == UID


def test_without_any_configuration_fallback_is_still_legacy_id(home, monkeypatch):
    _write_profile(home, agent_id=None)
    assert identity.agent_id() == LEGACY
    assert identity.agent_id("probe-agent") == LEGACY


def test_warning_names_configured_and_fallback_values_once(home, caplog):
    with caplog.at_level("WARNING"):
        assert identity.agent_id() == CONFIGURED
        assert identity.agent_id() == CONFIGURED
    warnings = [r for r in caplog.records if "WARN" in r.getMessage()]
    assert len(warnings) == 1, "同一 profile + 配置值只提示一次"
    message = warnings[0].getMessage()
    assert CONFIGURED in message and LEGACY in message


# ══════════════════════════════════════════════════════════════════════
# ② profile_binding_facts：无 agent.json 时能查到配置的 uid 与 ownership binding
# ══════════════════════════════════════════════════════════════════════


def _seed_ledger(*, alias: str | None = CONFIGURED, handle: str = "jovi") -> None:
    """临时身份账本：uid 身份 + （可选）legacy 别名 + active 归属绑定。"""
    fx.bind_agent(UID, OWNER, revision=1)
    with IdentityStore() as store:
        framework, _, profile = (alias or "").partition(":")
        store.upsert_identity(
            UID,
            kind="agent",
            handle=handle,
            display_name="jovi",
            framework=framework or "shepherd",
        )
        if alias:
            store.set_legacy_alias(framework, profile, UID)


def test_profile_binding_facts_resolves_configured_legacy_alias(home):
    from shepherd.flow import subjects

    _seed_ledger()
    assert identity.authz_uid("probe-agent") == UID
    assert subjects.profile_binding_facts("probe-agent") == (UID, OWNER, 1)
    cred = subjects.credential_for_profile("probe-agent")
    assert cred.uid == UID and cred.owner_uid == OWNER and cred.authz_revision == 1


def test_profile_binding_facts_resolves_configured_handle_and_uid_value(home, monkeypatch):
    from shepherd.flow import subjects

    _seed_ledger(alias=None, handle="jovi")
    assert identity.authz_uid("probe-agent") == "", "非 uid 的 handle 才叫 jovi，配置的是 hermes:jovi"

    # 配置成 handle 时按 identities.handle 解析
    _write_profile(home, agent_id="jovi")
    assert identity.authz_uid("probe-agent") == UID
    assert subjects.profile_binding_facts("probe-agent") == (UID, OWNER, 1)

    # 配置成 uid 时直通
    _write_profile(home, agent_id=UID)
    assert identity.authz_uid("probe-agent") == UID
    assert subjects.profile_binding_facts("probe-agent") == (UID, OWNER, 1)


def test_profile_binding_facts_never_uses_fallback_string_as_uid(home, monkeypatch):
    from shepherd.flow import subjects

    # 无配置、无 agent.json ⇒ 不再把 shepherd:<profile> 当 uid 参与鉴权
    _write_profile(home, agent_id=None)
    assert subjects.profile_binding_facts("probe-agent") == ("", "", 0)

    # 配置了但账本里查不到同一身份 ⇒ fail closed（空 uid），不猜
    _write_profile(home, agent_id="hermes:unknown")
    _seed_ledger(alias=None, handle="someone-else")
    assert identity.authz_uid("probe-agent") == ""
    assert subjects.profile_binding_facts("probe-agent") == ("", "", 0)

    # 有 agent.json 时照旧（既有行为不变）
    _write_agent(home, UID)
    monkeypatch.setenv("SHEPHERD_AGENT_UID", "")
    assert subjects.profile_binding_facts("probe-agent") == (UID, OWNER, 1)


# ══════════════════════════════════════════════════════════════════════
# 工具 · 微型假牧笛服务（只记录 POST）
# ══════════════════════════════════════════════════════════════════════


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        self.server.record.append(  # type: ignore[attr-defined]
            {"path": self.path, "body": json.loads(raw), "headers": dict(self.headers)}
        )
        data = json.dumps({"message_id": "m-1"}).encode("utf-8")
        self.send_response(201)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        return


@contextlib.contextmanager
def _fake_flute():
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    server.record = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}/api/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
