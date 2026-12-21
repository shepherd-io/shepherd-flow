"""身份单一出口（**客户端侧**）的守门测试 · Agent identity guards.

真源：``docs/design/account-identity.md`` §七（客户端）/ §十（验收 3 / 6 / 10）

守七件事（每条都能失败）
------------------------
1. **只有一个出口** —— 有 ``agent.json`` ⇒ uid；没有 ⇒ 存量回落
   ``shepherd:<profile>``；且回落**只**定义在 :mod:`shepherd.identity` 里
   （全仓搜不到第二处身份拼装）。
2. **三处调用点同值** —— 适配器工厂 / 出站通道 / 消息工具 / 回合状态键 /
   Web 通道拿到的是**同一个 uid**（不再是「注册成 A、自称 B」）。
3. **形状不合格必须响** —— uid 不符 ``^[0-9A-HJKMNP-TV-Z]{16}$`` ⇒
   :class:`IdentityError`，不静默降级成 legacy id。
4. **首次启动注册** —— 假 HTTP server 只收到 1 次 ``POST /api/v1/agents``；
   写出的 ``agent.json`` 权限 600；日志里**没有**明文 key。
5. **注册失败不阻塞启动** —— 无口令 / 409 / 端点不可达 ⇒ 不抛错、不写文件、
   日志有 WARN；子进程退出码 0。
6. **出站带凭据** —— ``/messages/to`` 请求头有 ``Authorization: Bearer``，
   body 的 ``sender`` 是 uid；无 key（存量）⇒ 无该头、sender 回 legacy id。
7. **uid 形态的 dm 频道** —— ``dm:<uid>:<uid>`` 也能折出对端（uid 不含 ``:``）。
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
import os
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from shepherd import flute_closure
from shepherd import flute_target
from shepherd import identity
from shepherd.plugins import registry
from shepherd.plugins.registry import PlatformSpec

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"

UID = "9F2KQ7M4XPRT6VWZ"
UID_B = "3M8NPQR2TVWX4ZAB"
KEY = "flute_ak_" + "abcdef0123456789" * 3
LEGACY = "shepherd:probe-agent"


# ══════════════════════════════════════════════════════════════════════
# 夹具 · Fixtures
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture
def home(tmp_path, monkeypatch):
    """一个只有 ``probe-agent`` 的临时实例目录（**不碰真实 ~/.shepherd**）。"""
    base = tmp_path / "shepherd-home"
    profile_dir = base / "profiles" / "probe-agent"
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(
        "profile:\n  name: 探针羊\n", encoding="utf-8"
    )
    monkeypatch.setenv("SHEPHERD_HOME", str(base))
    monkeypatch.setenv("SHEPHERD_PROFILE", "probe-agent")
    for var in (
        "SHEPHERD_AGENT_UID",
        "SHEPHERD_AGENT_KEY",
        "SHEPHERD_FLUTE_ENDPOINT",
        "SHEPHERD_AGENT_ID",
        "SHEPHERD_HANDLE_SUFFIX",
    ):
        monkeypatch.delenv(var, raising=False)
    registry.reset_for_tests()
    yield base
    registry.reset_for_tests()


def write_agent(base: Path, **overrides) -> Path:
    """按真源形状写 ``agent.json``（0600）· Write the identity file."""
    record = {
        "uid": UID,
        "handle": "probe-agent",
        "agent_key": KEY,
        "display_name": "探针羊",
    }
    record.update(overrides)
    path = base / "profiles" / "probe-agent" / "agent.json"
    path.write_text(json.dumps(record, ensure_ascii=False), encoding="utf-8")
    path.chmod(0o600)
    return path


def write_invite(base: Path, code: str = "invite-abc-123") -> Path:
    path = base / "agent-invite"
    path.write_text(code + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


class _Handler(http.server.BaseHTTPRequestHandler):
    """记录每一次 POST 的假牧笛服务。"""

    def do_POST(self):  # noqa: N802 - BaseHTTPRequestHandler 约定
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw)
        except Exception:  # noqa: BLE001 - 记录原文即可
            body = {"_raw": raw.decode("utf-8", "replace")}
        self.server.record.append(  # type: ignore[attr-defined]
            {"path": self.path, "body": body, "headers": dict(self.headers)}
        )
        status, payload = self.server.reply  # type: ignore[attr-defined]
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # noqa: D102 - 静音
        return


@contextlib.contextmanager
def fake_flute(reply=(201, {})):
    """起一个只在本机回环的假牧笛服务，返回 ``(server, api_base)``。"""
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    server.record = []  # type: ignore[attr-defined]
    server.reply = reply  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, f"http://127.0.0.1:{server.server_port}/api/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def register_reply(**overrides):
    payload = {
        "uid": UID,
        "handle": "probe-agent",
        "display_name": "探针羊",
        "framework": "shepherd",
        "agent_id": UID,
        "agent_key": KEY,
    }
    payload.update(overrides)
    return (201, payload)


# ══════════════════════════════════════════════════════════════════════
# ① 单一出口：有身份用 uid，没有回 legacy
# ══════════════════════════════════════════════════════════════════════


def test_no_identity_falls_back_to_legacy_id(home):
    assert identity.uid() == ""
    assert identity.handle() == ""
    assert identity.agent_key() == ""
    assert identity.agent_id() == LEGACY
    assert identity.auth_headers() == {}
    assert identity.is_registered() is False


def test_identity_file_wins_and_is_0600(home):
    path = write_agent(home)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert identity.uid() == UID
    assert identity.agent_id() == UID
    assert identity.handle() == "probe-agent"
    assert identity.display_name() == "探针羊"
    assert identity.agent_key() == KEY
    assert identity.auth_headers() == {"Authorization": "Bearer " + KEY}
    assert identity.is_registered() is True


def test_env_is_fallback_only(home, monkeypatch):
    """env 兜底：文件缺字段时才读；文件有值时**文件为准**。"""
    monkeypatch.setenv("SHEPHERD_AGENT_UID", UID)
    monkeypatch.setenv("SHEPHERD_AGENT_KEY", KEY)
    assert identity.uid() == UID
    assert identity.agent_key() == KEY

    write_agent(home, uid=UID_B, agent_key="flute_ak_file_wins")
    assert identity.uid() == UID_B
    assert identity.agent_key() == "flute_ak_file_wins"


def test_nonexistent_file_env_can_override_uid_shape(home, monkeypatch):
    """uid 归一化：小写输入 ⇒ 大写存储口径（大小写不敏感，形状仍严格）。"""
    write_agent(home, uid=UID.lower())
    assert identity.uid() == UID


@pytest.mark.parametrize(
    "bad",
    [
        "shepherd:probe-agent",  # 旧身份形状
        "9F2K",                  # 太短
        "9F2KQ7M4XPRT6VWI",      # 含 I（Crockford 排除）
        "9F2KQ7M4XPRT6VWU",      # 含 U（Crockford 排除）
        "9F2KQ7M4XPRT6VW-",      # 含连字符
    ],
)
def test_malformed_uid_is_loud_not_silent(home, bad):
    write_agent(home, uid=bad)
    with pytest.raises(identity.IdentityError):
        identity.uid()
    with pytest.raises(identity.IdentityError):
        identity.agent_id()


def test_broken_json_is_loud(home):
    path = home / "profiles" / "probe-agent" / "agent.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(identity.IdentityError):
        identity.uid()


# ══════════════════════════════════════════════════════════════════════
# ② 三处调用点同值（真源 §十.3）
# ══════════════════════════════════════════════════════════════════════


def test_all_outbound_call_sites_resolve_the_same_uid(home):
    write_agent(home)

    from shepherd.plugins.platforms.flute import adapter_factory
    from shepherd.plugins.platforms.flute.transport import FluteTransport
    from shepherd.plugins.platforms.web import convapi
    import importlib

    # 注意：`shepherd.tools.__init__` 把 `send_message` 这个名字绑定到了工具注册项
    # （dict），所以取模块必须走 importlib，否则拿到的是那个 dict。
    sm = importlib.import_module("shepherd.tools.send_message")

    adapter = adapter_factory(
        PlatformSpec(
            name="flute",
            profile="probe-agent",
            config={"endpoint": "http://127.0.0.1:1", "channels": []},
        )
    )

    sent = {}
    with fake_flute(reply=(201, {"message_id": "m-1"})) as (_server, api_base):
        transport = FluteTransport(endpoint=api_base)
        asyncio.run(transport.send_text("probe-peer", "hi"))
        sent = _server.record[-1]

    values = {
        "adapter_factory": adapter.agent_id,
        "transport_body_sender": sent["body"]["sender"],
        "send_message._self_agent_id": sm._self_agent_id(),
        "flute_closure._self_agent_id": flute_closure._self_agent_id(),
        "web_convapi._self_agent_id": convapi._self_agent_id(),
    }
    assert values == {name: UID for name in values}, values


def test_call_sites_keep_legacy_behaviour_without_identity(home):
    from shepherd.plugins.platforms.flute import adapter_factory
    from shepherd.plugins.platforms.flute.transport import FluteTransport
    import importlib

    # 注意：`shepherd.tools.__init__` 把 `send_message` 这个名字绑定到了工具注册项
    # （dict），所以取模块必须走 importlib，否则拿到的是那个 dict。
    sm = importlib.import_module("shepherd.tools.send_message")

    adapter = adapter_factory(
        PlatformSpec(
            name="flute",
            profile="probe-agent",
            config={"endpoint": "http://127.0.0.1:1", "channels": []},
        )
    )
    with fake_flute(reply=(201, {"message_id": "m-1"})) as (server, api_base):
        asyncio.run(FluteTransport(endpoint=api_base).send_text("probe-peer", "hi"))
        sent = server.record[-1]

    assert adapter.agent_id == LEGACY
    assert sm._self_agent_id() == LEGACY
    assert flute_closure._self_agent_id() == LEGACY
    assert sent["body"]["sender"] == LEGACY
    # 存量部署没有凭据 ⇒ 不许多出这个头（旧行为逐字不变）
    assert "Authorization" not in sent["headers"]


def test_explicit_plugin_config_still_honoured_without_identity(home):
    """没身份时，插件显式配置的 ``agent_id`` 仍然生效（存量部署可配）。"""
    from shepherd.plugins.platforms.flute import adapter_factory

    adapter = adapter_factory(
        PlatformSpec(
            name="flute",
            profile="probe-agent",
            config={"endpoint": "http://127.0.0.1:1", "agent_id": "shepherd:explicit"},
        )
    )
    assert adapter.agent_id == "shepherd:explicit"

    write_agent(home)
    adapter2 = adapter_factory(
        PlatformSpec(
            name="flute",
            profile="probe-agent",
            config={"endpoint": "http://127.0.0.1:1", "agent_id": "shepherd:explicit"},
        )
    )
    assert adapter2.agent_id == UID, "有身份时 uid 必须压过配置里的旧写法"


# ══════════════════════════════════════════════════════════════════════
# ③ 全仓唯一回落（真源 §十.3）
# ══════════════════════════════════════════════════════════════════════


def test_no_second_identity_assembly_in_source():
    """仓库里不许再有第二处 ``f"shepherd:{...}"`` 形式的身份拼装。"""
    pattern = re.compile(r'f"shepherd:\{')
    hits = []
    for path in (SRC).rglob("*.py"):
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                hits.append(f"{path.relative_to(ROOT)}:{lineno}")
    assert hits == [], f"身份拼装不止一处：{hits}"


def test_legacy_prefix_defined_only_in_identity_module():
    """legacy 前缀的字面量只许出现在 ``identity.py``（别处一律调 agent_id）。"""
    pattern = re.compile(r'"shepherd:"')
    hits = []
    for path in SRC.rglob("*.py"):
        if path.name == "identity.py":
            continue
        text = path.read_text(encoding="utf-8")
        # 注释 / docstring 里的举例不算拼装：只看代码行里的字符串字面量
        for lineno, line in enumerate(text.splitlines(), 1):
            code = line.split("#", 1)[0]
            if pattern.search(code) and "``" not in code and '"""' not in code:
                hits.append(f"{path.relative_to(ROOT)}:{lineno}: {line.strip()}")
    assert hits == [], f"legacy 前缀在 identity.py 之外出现：{hits}"


# ══════════════════════════════════════════════════════════════════════
# ④ 首次启动注册（真源 §七.1 / 验收 4）
# ══════════════════════════════════════════════════════════════════════


def test_first_start_registration_writes_agent_json_0600(home, monkeypatch, caplog):
    write_invite(home, "invite-abc-123")
    (home / "shared.yaml").write_text(
        "agent:\n  handle_suffix: \"-a\"\n", encoding="utf-8"
    )
    with fake_flute(reply=register_reply(handle="probe-agent-a")) as (server, api_base):
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", api_base)
        with caplog.at_level("DEBUG"):
            info = identity.ensure_registered()

    assert info is not None, "注册应当成功"
    assert info["uid"] == UID
    assert info["handle"] == "probe-agent-a"
    assert info["adopted"] is False, "没走接管时不该标接管"
    assert "agent_key" not in info, "凭据不随返回值四处流传"

    posts = [r for r in server.record if r["path"] == "/api/v1/agents"]
    assert len(posts) == 1, f"应当只注册一次，实际 {len(posts)} 次"
    body = posts[0]["body"]
    assert body["handle"] == "probe-agent-a", "handle = <profile><handle_suffix>"
    assert body["display_name"] == "探针羊", "display_name 取 profile 配置"
    assert body["framework"] == "shepherd"
    assert body["invite"] == "invite-abc-123"

    path = home / "profiles" / "probe-agent" / "agent.json"
    assert path.is_file()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, "身份文件必须 0600"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record == {
        "uid": UID,
        "handle": "probe-agent-a",
        "agent_key": KEY,
        "display_name": "探针羊",
    }
    assert identity.uid() == UID, "写完之后身份出口立刻认这个 uid"
    assert identity.agent_id() == UID

    # 🔴 日志里不许出现明文凭据 / 口令
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert KEY not in logged
    assert "invite-abc-123" not in logged


def test_first_start_register_declares_legacy_id_and_logs_adoption(home, monkeypatch, caplog):
    """申报 ``legacy_id``：服务端接管既有身份时照常原子写 0600，日志标注「接管」。"""
    write_invite(home, "invite-abc-123")
    (home / "shared.yaml").write_text(
        "agent:\n  handle_suffix: \"-a\"\n", encoding="utf-8"
    )
    reply = register_reply(handle="shepherd-probe-agent", adopted=True)
    with fake_flute(reply=reply) as (server, api_base):
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", api_base)
        with caplog.at_level("INFO"):
            info = identity.ensure_registered()

    assert info is not None, "接管也应当被当成注册成功"
    assert info["adopted"] is True
    assert info["uid"] == UID
    assert info["handle"] == "shepherd-probe-agent", "handle 用服务端回显的既有值"

    posts = [r for r in server.record if r["path"] == "/api/v1/agents"]
    assert len(posts) == 1
    body = posts[0]["body"]
    assert body["legacy_id"] == LEGACY, "无 agent.json 时必须申报存量身份（否则会建第二套）"
    assert body["handle"] == "probe-agent-a", "申报的 handle 仍是 <profile><后缀>"

    path = home / "profiles" / "probe-agent" / "agent.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600, "接管写盘同样必须 0600"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "uid": UID,
        "handle": "shepherd-probe-agent",
        "agent_key": KEY,
        "display_name": "探针羊",
    }

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "接管既有身份" in logged, logged
    assert KEY not in logged and "invite-abc-123" not in logged


def test_registration_is_idempotent_and_never_touches_network_when_registered(
    home, monkeypatch
):
    write_agent(home)
    write_invite(home)
    with fake_flute(reply=register_reply()) as (server, api_base):
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", api_base)
        info = identity.ensure_registered()
        assert server.record == [], "已注册不该再发注册请求"
    assert info is not None and info["uid"] == UID


def test_no_invite_means_warn_and_skip(home, monkeypatch, caplog):
    with fake_flute(reply=register_reply()) as (server, api_base):
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", api_base)
        with caplog.at_level("WARNING"):
            assert identity.ensure_registered() is None
        assert server.record == []

    assert not (home / "profiles" / "probe-agent" / "agent.json").exists()
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "WARN" in logged and "agent-invite" in logged, logged


def test_no_endpoint_warns_once_and_skips_registration(home, monkeypatch, caplog):
    """没配牧笛端点仍跳过注册，但 WARN **一次**（每 profile / 每进程）：点明无身份 ⇒ fail closed。

    #175 契约变更：过去是静默 debug 跳过 —— 独立实例上「没有 agent.json」这件事
    到 ``story(action="update"|"assign")`` 返回 ``caller_unknown`` 时才暴露。
    """
    monkeypatch.setattr(identity, "_no_endpoint_warned", set())
    write_invite(home)
    with caplog.at_level("WARNING"):
        assert identity.ensure_registered() is None
        assert identity.ensure_registered() is None
    assert not (home / "profiles" / "probe-agent" / "agent.json").exists()
    warns = [r.getMessage() for r in caplog.records if "未配置牧笛端点" in r.getMessage()]
    assert len(warns) == 1, f"每 profile / 每进程只 WARN 一次（别刷屏）：{warns}"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "WARN" in logged
    assert "story update/assign" in logged and "fail closed" in logged
    assert "standalone" in logged, "要点明这是 standalone / 无 Flute 部署的预期行为"
    assert "agent-invite" not in logged, "没配端点就不该抱怨缺口令"


def test_409_handle_collision_is_warn_not_crash(home, monkeypatch, caplog):
    write_invite(home)
    reply = (409, {"error": "handle 已被占用，可换一个（probe-agent）"})
    with fake_flute(reply=reply) as (server, api_base):
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", api_base)
        with caplog.at_level("WARNING"):
            assert identity.ensure_registered() is None
        assert len(server.record) == 1

    assert not (home / "profiles" / "probe-agent" / "agent.json").exists()
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "WARN" in logged and "handle 已被占用" in logged
    # 失败后仍然回到 legacy（启动不崩、消息还能发到老地址）
    assert identity.agent_id() == LEGACY


def test_unreachable_endpoint_is_warn_not_crash(home, monkeypatch, caplog):
    write_invite(home)
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", "http://127.0.0.1:1/api/v1")
    with caplog.at_level("WARNING"):
        assert identity.ensure_registered() is None
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "WARN" in logged
    assert identity.agent_id() == LEGACY


def test_registration_failure_keeps_process_exit_code_zero(tmp_path):
    """真源验收 5：无网络时启动不崩 —— 进程退出码 0，日志有 WARN、无明文 key。"""
    base = tmp_path / "home-subprocess"
    (base / "profiles" / "probe-agent").mkdir(parents=True)
    (base / "profiles" / "probe-agent" / "profile.yaml").write_text(
        "profile:\n  name: 探针羊\n", encoding="utf-8"
    )
    invite = base / "agent-invite"
    invite.write_text("invite-abc-123\n", encoding="utf-8")
    invite.chmod(0o600)

    script = tmp_path / "boot.py"
    script.write_text(
        "from shepherd import identity\n"
        "identity.ensure_registered('probe-agent')\n"
        "print('BOOT-OK')\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    env.update(
        {
            "SHEPHERD_HOME": str(base),
            "SHEPHERD_PROFILE": "probe-agent",
            "SHEPHERD_FLUTE_ENDPOINT": "http://127.0.0.1:1/api/v1",
            "PYTHONPATH": str(SRC),
        }
    )
    env.pop("SHEPHERD_AGENT_UID", None)
    env.pop("SHEPHERD_AGENT_KEY", None)
    proc = subprocess.run(
        [sys.executable, str(script)], capture_output=True, text=True, env=env, timeout=120
    )
    assert proc.returncode == 0, proc.stderr
    assert "BOOT-OK" in proc.stdout
    combined = proc.stdout + proc.stderr
    assert "WARN" in combined
    assert KEY not in combined and "invite-abc-123" not in combined


# ══════════════════════════════════════════════════════════════════════
# ⑤ 出站带凭据（真源 §七.2 / 验收 6）
# ══════════════════════════════════════════════════════════════════════


def test_transport_sends_bearer_and_uid_as_sender(home):
    from shepherd.plugins.platforms.flute.transport import FluteTransport

    write_agent(home)
    with fake_flute(reply=(201, {"message_id": "m-1"})) as (server, api_base):
        result = asyncio.run(FluteTransport(endpoint=api_base).send_text("probe-peer", "你好"))

    assert server.record[-1]["path"] == "/api/v1/messages/to"
    request = server.record[-1]
    assert request["headers"].get("Authorization") == "Bearer " + KEY
    assert request["body"]["sender"] == UID
    assert request["body"]["target"] == "probe-peer"
    assert result == {"message_id": "m-1"}


def test_transport_surfaces_rejection_reason(home):
    from shepherd.plugins.platforms.flute.transport import FluteTransport

    write_agent(home)
    with fake_flute(reply=(403, {"reason": "不是你的会话"})) as (_server, api_base):
        with pytest.raises(RuntimeError) as excinfo:
            asyncio.run(FluteTransport(endpoint=api_base).send_text("probe-peer", "hi"))
    assert "不是你的会话" in str(excinfo.value)


# ══════════════════════════════════════════════════════════════════════
# ⑥ uid 形态的 dm 频道（uid 不含 ``:`` ⇒ 三段形态）
# ══════════════════════════════════════════════════════════════════════


def test_canonical_target_understands_uid_dm_channels():
    dm = f"dm:{UID}:{UID_B}"
    assert flute_target.canonical_target(dm, self_agent_id=UID) == UID_B
    assert flute_target.canonical_target(dm, self_agent_id=UID_B) == UID

    legacy_dm = "dm:shepherd:a:shepherd:b"
    assert flute_target.canonical_target(legacy_dm, self_agent_id="shepherd:a") == "shepherd:b"


def test_canonical_target_keeps_bare_uid_as_is():
    assert flute_target.canonical_target(UID, self_agent_id=UID_B) == UID
    assert flute_target.canonical_target(UID.lower(), self_agent_id=UID_B) == UID


def test_state_key_uses_identity_uid(home):
    """回合状态键的两端（入站置位 / 出站折叠）都用同一个 uid。"""
    write_agent(home)
    assert flute_closure._state_key(UID_B, "") == (UID_B, "")
    dm = f"dm:{UID}:{UID_B}"
    assert flute_closure._state_key(dm, "conv-1") == (UID_B, "conv-1")


# ══════════════════════════════════════════════════════════════════════
# ⑨ 铸币归位：内核先铸号，再带号注册（统一 UID 设计 §3）
# ══════════════════════════════════════════════════════════════════════


def test_mint_uid_shape_and_uniqueness():
    """内核铸的号必须是 16 位合法 uid，且不重复。"""
    minted = {identity.mint_uid() for _ in range(2000)}
    assert len(minted) == 2000
    assert all(identity.is_uid(u) for u in minted)


def test_registration_declares_a_minted_uid(home, monkeypatch):
    """首次注册必须带上内核铸的 uid —— 不是等牧笛发号。"""
    write_invite(home, "invite-abc-123")
    (home / "shared.yaml").write_text(
        "agent:\n  handle_suffix: \"-a\"\n", encoding="utf-8"
    )
    with fake_flute(reply=register_reply(handle="probe-agent-a")) as (server, api_base):
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", api_base)
        identity.ensure_registered()

    body = [r for r in server.record if r["path"] == "/api/v1/agents"][0]["body"]
    assert identity.is_uid(body["uid"]), f"注册载荷缺合法 uid：{body.get('uid')!r}"


def test_registration_reuses_existing_uid_when_already_identified(home, monkeypatch):
    """已有身份时申报既有 uid（幂等）—— 不铸新号、不换号。"""
    write_invite(home, "invite-abc-123")
    (home / "shared.yaml").write_text(
        "agent:\n  handle_suffix: \"-a\"\n", encoding="utf-8"
    )
    write_agent(home)
    with fake_flute(reply=register_reply(handle="probe-agent-a")) as (server, api_base):
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", api_base)
        identity.register()

    body = [r for r in server.record if r["path"] == "/api/v1/agents"][0]["body"]
    assert body["uid"] == UID


def test_adoption_ignores_local_candidate_and_keeps_server_uid(home, monkeypatch):
    """接管时以服务端既有 uid 为准：本地候选号作废，落盘的也是服务端值。"""
    write_invite(home, "invite-abc-123")
    (home / "shared.yaml").write_text(
        "agent:\n  handle_suffix: \"-a\"\n", encoding="utf-8"
    )
    reply = register_reply(handle="shepherd-probe-agent", adopted=True,
                           uid_proposed_ignored="ZZZZZZZZZZZZZZZZ")
    with fake_flute(reply=reply) as (_server, api_base):
        monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", api_base)
        info = identity.ensure_registered()

    assert info["uid"] == UID
    record = json.loads(
        (home / "profiles" / "probe-agent" / "agent.json").read_text(encoding="utf-8"))
    assert record["uid"] == UID, "绝不能把本地候选号写进身份文件"
