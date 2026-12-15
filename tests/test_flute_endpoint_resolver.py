"""出站牧笛端点**只有一个 resolver** · Outbound Flute endpoint has one resolver.

Issue #60：``tools.send_message`` 与 ``tools.list_flute_agents`` 各自在模块顶层写死
``FLUTE_ENDPOINT = "http://localhost:8765/api/v1"``，把 ``identity.flute_endpoint()``
（``SHEPHERD_FLUTE_ENDPOINT`` → ``deployment.flute.endpoint`` → 默认值）完全绕开。
后果：任何「牧笛不在本机」的部署都是**单向通道** —— 入站正常，出站永远打回
localhost。

本文件钉六件事：

  ① env 端点被采用（并统一补 ``/api/v1``）
  ② 什么都没配 ⇒ 回环默认（``http://127.0.0.1:8765/api/v1``）
  ③ env 与 profile 配置同时存在 ⇒ **env 胜出**（profile 配置在 env 缺席时才用）
  ④ 归一化：去尾部 ``/``、已带 ``/api/v1`` 时不重复；非空无 scheme 时**不猜测**
  ⑤ 两个工具**真的**把请求发到解析出来的 host/path（HTTP 全桩，不联网）
  ⑥ 两个工具调用的是**同一个** helper（且工具里不再有 endpoint 字面量）

⚠️ 出站桥接（``bridge_to_feishu``）必须桩掉：worker 环境里真的桥接会去调飞书。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from shepherd import identity  # noqa: E402

# ⚠️ 必须走 importlib：``shepherd.tools.__init__`` 把 ``send_message`` 这个名字
#    绑定到了**工具注册项**（dict），属性不是模块。
sm = importlib.import_module("shepherd.tools.send_message")
agents = importlib.import_module("shepherd.tools.list_flute_agents")

EXAMPLE = "https://flute.example.com"
EXAMPLE_BASE = EXAMPLE + "/api/v1"
LOOPBACK_BASE = "http://127.0.0.1:8765/api/v1"


# ══════════════════════════════════════════════════════════════════════
# 夹具 / 替身 · Fixtures & stubs
# ══════════════════════════════════════════════════════════════════════


def _profile_config(endpoint: str) -> dict:
    """「这个 profile 启用了牧笛且配了端点」的配置形状（与真配置同键）。"""
    return {
        "profile": {"name": "probe-agent"},
        "deployment": {"platforms": ["flute"], "flute": {"endpoint": endpoint}},
    }


@pytest.fixture(autouse=True)
def _clear_legacy_flute_env(monkeypatch):
    """旧名环境变量（#85 起只在 resolver 内部兼容）不得从跑测机器漏进来。"""
    monkeypatch.delenv("SHEPHERD_FLUTE_URL", raising=False)
    monkeypatch.delenv("FLUTE_URL", raising=False)
    monkeypatch.setattr(identity, "_legacy_flute_env_warned", False)


@pytest.fixture
def no_profile_flute(monkeypatch):
    """把 profile 配置钉成「没启牧笛」——跑测机器上的真实配置不得影响断言。"""
    monkeypatch.setattr(
        "shepherd.config_loader.load_profile_config", lambda *a, **kw: {}
    )


@pytest.fixture
def offline(monkeypatch):
    """出站 HTTP / 飞书桥接 / 来源一律桩掉（本文件不联网、不刷屏）。"""
    seen: list[str] = []

    def _urlopen(req, timeout=None):  # noqa: ANN001 - 与 urllib 同签名
        seen.append(req.full_url)
        return _Resp()

    monkeypatch.setattr(sm.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(agents.urllib.request, "urlopen", _urlopen)
    monkeypatch.setattr(sm, "get_origin", lambda: "")
    monkeypatch.setattr(sm, "bridge_to_feishu", lambda *a, **kw: None)
    return seen


class _Resp:
    """最小 urlopen 响应替身：``read()`` 给 JSON（bytes），可作上下文管理器。"""

    def __init__(self, payload: dict | None = None):
        self._payload = payload if payload is not None else {"message_id": "m-stub"}

    def read(self) -> bytes:
        return json.dumps(self._payload, ensure_ascii=False).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):  # noqa: ANN002
        return False


# ══════════════════════════════════════════════════════════════════════
# ① env 端点 · env wins
# ══════════════════════════════════════════════════════════════════════


def test_env_endpoint_is_used_and_versioned(monkeypatch, no_profile_flute):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", EXAMPLE)
    assert identity.flute_api_base() == EXAMPLE_BASE


# ══════════════════════════════════════════════════════════════════════
# ② 默认值 · default when nothing configured
# ══════════════════════════════════════════════════════════════════════


def test_no_config_falls_back_to_the_loopback_default(monkeypatch, no_profile_flute):
    monkeypatch.delenv("SHEPHERD_FLUTE_ENDPOINT", raising=False)
    assert identity.flute_api_base() == LOOPBACK_BASE


# ══════════════════════════════════════════════════════════════════════
# ③ 优先级 · env wins over profile config（profile 配置在 env 缺席时生效）
# ══════════════════════════════════════════════════════════════════════


def test_env_wins_over_profile_config(monkeypatch):
    monkeypatch.setattr(
        "shepherd.config_loader.load_profile_config",
        lambda *a, **kw: _profile_config("http://profile.example:9999"),
    )
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", EXAMPLE)
    assert identity.flute_api_base() == EXAMPLE_BASE


def test_profile_config_used_when_env_absent(monkeypatch):
    monkeypatch.delenv("SHEPHERD_FLUTE_ENDPOINT", raising=False)
    monkeypatch.setattr(
        "shepherd.config_loader.load_profile_config",
        lambda *a, **kw: _profile_config("http://profile.example:9999"),
    )
    assert identity.flute_api_base() == "http://profile.example:9999/api/v1"


# ══════════════════════════════════════════════════════════════════════
# ④ 归一化 · normalisation（唯一一份规则：``identity._api_base``）
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.parametrize(
    "raw, expected",
    [
        (EXAMPLE, EXAMPLE_BASE),                      # 服务根 ⇒ 补版本
        (EXAMPLE + "/", EXAMPLE_BASE),                # 尾部 / ⇒ 去掉
        (EXAMPLE_BASE, EXAMPLE_BASE),                 # 已带版本 ⇒ 不重复
        (EXAMPLE_BASE + "/", EXAMPLE_BASE),           # 已带版本 + 尾部 / ⇒ 不重复
        ("http://flute.example.com:8765", "http://flute.example.com:8765/api/v1"),
        # 非空但无 scheme：**不猜测**（不补 http://），按原样拼接（固定行为）。
        ("flute.example.com:8765", "flute.example.com:8765/api/v1"),
    ],
)
def test_endpoint_normalisation(monkeypatch, no_profile_flute, raw, expected):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", raw)
    got = identity.flute_api_base()
    assert got == expected
    assert "/api/v1/api/v1" not in got


# ══════════════════════════════════════════════════════════════════════
# ⑤ 真正发请求的 URL · the URL the tools actually hit
# ══════════════════════════════════════════════════════════════════════


def test_send_message_posts_to_the_resolved_endpoint(monkeypatch, no_profile_flute, offline):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", EXAMPLE)

    out = asyncio.run(sm._send_flute("peer-b", "hi", "chat", ""))

    assert "已发送" in out, out
    assert offline == [EXAMPLE_BASE + "/messages/to"], offline


def test_send_message_channel_target_uses_the_same_base(monkeypatch, no_profile_flute, offline):
    """频道形态（``/channels/{target}/messages``）走同一个 base（不是第二份常量）。"""
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", EXAMPLE)

    asyncio.run(sm._send_flute("general", "hi", "chat", ""))

    assert offline == [f"{EXAMPLE_BASE}/channels/general/messages"], offline


def test_list_flute_agents_hits_the_resolved_endpoint(monkeypatch, no_profile_flute, offline):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", EXAMPLE)

    out = asyncio.run(agents._handler())

    assert offline == [EXAMPLE_BASE + "/agents"], offline
    assert json.loads(out) == {"message_id": "m-stub"}  # 响应体原样返回（无回归）


def test_both_tools_target_the_default_base_when_nothing_is_configured(
    monkeypatch, no_profile_flute, offline
):
    """#60 AC②：什么都没配 ⇒ 两个工具仍打到 ``http://127.0.0.1:8765/api/v1``。"""
    monkeypatch.delenv("SHEPHERD_FLUTE_ENDPOINT", raising=False)

    asyncio.run(sm._send_flute("peer-b", "hi", "chat", ""))
    asyncio.run(agents._handler())

    assert offline == [LOOPBACK_BASE + "/messages/to", LOOPBACK_BASE + "/agents"], offline


def test_list_flute_agents_filter_appends_to_the_resolved_url(
    monkeypatch, no_profile_flute, offline
):
    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", EXAMPLE)

    asyncio.run(agents._handler("peer a"))

    assert offline == [EXAMPLE_BASE + "/agents?name=peer%20a"], offline


# ══════════════════════════════════════════════════════════════════════
# ⑥ 同一个 helper · both tools call the same resolver
# ══════════════════════════════════════════════════════════════════════


def test_both_tools_call_the_shared_resolver(monkeypatch, offline):
    calls: list[str] = []

    def _fake_base(profile_id=None):  # noqa: ANN001 - 与真签名同形
        calls.append(profile_id or "")
        return EXAMPLE_BASE

    monkeypatch.setattr(identity, "flute_api_base", _fake_base)

    asyncio.run(sm._send_flute("peer-b", "hi", "chat", ""))
    asyncio.run(agents._handler())

    assert len(calls) == 2, f"两个工具各应调用一次共享 resolver：{calls}"
    assert offline == [EXAMPLE_BASE + "/messages/to", EXAMPLE_BASE + "/agents"], offline


@pytest.mark.parametrize("module", [sm, agents], ids=["send_message", "list_flute_agents"])
def test_tools_no_longer_hardcode_an_endpoint(module):
    """工具里不许再有 endpoint 常量 / 字面量（#60 的正题）。"""
    import re

    assert not hasattr(module, "FLUTE_ENDPOINT"), "模块顶层常量又回来了"
    source = inspect.getsource(module)
    # 注释里提到历史常量名是允许的（解释「为什么删掉」）；**赋值**不行。
    assert not re.search(r"^\s*FLUTE_ENDPOINT\s*=", source, re.MULTILINE), (
        "模块顶层又出现了 FLUTE_ENDPOINT 常量（导入期固化 ⇒ 配置改动 / monkeypatch 失效）"
    )
    assert "localhost:8765" not in source


# ══════════════════════════════════════════════════════════════════════
# 运输层 · plugin transport 也收敛到同一 resolver（env 优先、显式参数不变）
# ══════════════════════════════════════════════════════════════════════


def test_transport_uses_the_resolver(monkeypatch, no_profile_flute):
    from shepherd.plugins.platforms.flute.transport import FluteTransport

    monkeypatch.setenv("SHEPHERD_FLUTE_ENDPOINT", EXAMPLE)
    assert FluteTransport().endpoint == EXAMPLE_BASE

    monkeypatch.delenv("SHEPHERD_FLUTE_ENDPOINT", raising=False)
    assert FluteTransport().endpoint == LOOPBACK_BASE

    # 显式参数仍然**原样**使用（调用方声明优先，不替它归一化）。
    assert (
        FluteTransport(endpoint="http://explicit.example:1234").endpoint
        == "http://explicit.example:1234"
    )
