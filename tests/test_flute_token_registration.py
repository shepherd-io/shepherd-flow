"""牧笛凭据：运行期登记 + 落盘 + 配置类错误不重试。

对应设计：`docs/design/configuration.md` §7.3（平台登记：按需、运行期、可降级）。

覆盖三件此前会静默失效的事：
  1. 登记应答的字段名与成功码（牧笛返回 `flute_token` / HTTP 201）
  2. 登记结果落盘，下次启动不再重复登记
  3. 被对端以 4xxx 拒绝时**停止重连**（配置类错误不按瞬时故障重试）
"""

from __future__ import annotations

import asyncio
import os
import stat

import pytest

from shepherd.plugins.platforms.flute import adapter as fa


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """凭据落盘位置由 SHEPHERD_HOME 决定 —— 测试必须隔离，绝不写进真实实例目录。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    return tmp_path


# ── 落盘 ────────────────────────────────────────────────────────────────────


def test_token_cache_roundtrip_and_mode():
    assert fa.read_cached_token("demo") == ""  # 未登记过 → 空串，不抛异常

    assert fa.write_cached_token("demo", "tok-123") is True
    assert fa.read_cached_token("demo") == "tok-123"

    mode = stat.S_IMODE(os.stat(fa.token_cache_path("demo")).st_mode)
    assert mode == 0o600, f"凭据文件应 0600，实际 {oct(mode)}"


def test_write_cached_token_does_not_raise_on_bad_path(monkeypatch):
    """落盘是旁路：写不进去只返回 False，不弄死通道。"""
    monkeypatch.setattr(fa, "token_cache_path", lambda _p: "/proc/nope/flute-token")
    assert fa.write_cached_token("demo", "tok") is False


# ── 取凭据（四类情形）──────────────────────────────────────────────────────


def test_configured_token_is_used_without_registration(monkeypatch):
    async def _boom():
        raise AssertionError("已有配置凭据时不应发起登记")

    adapter = fa.FluteAdapter(agent_id="shepherd:demo", flute_token="configured")
    monkeypatch.setattr(adapter, "_ensure_token", _boom)

    assert asyncio.run(adapter.ensure_token()) == "configured"
    assert fa.read_cached_token("demo") == ""  # 未产生落盘


def test_cached_token_is_used_without_reregistration(monkeypatch):
    fa.write_cached_token("demo", "cached-1")

    async def _boom():
        raise AssertionError("已有登记凭据时不应重复登记")

    adapter = fa.FluteAdapter(agent_id="shepherd:demo")
    monkeypatch.setattr(adapter, "_ensure_token", _boom)

    assert asyncio.run(adapter.ensure_token()) == "cached-1"


def test_registration_success_is_persisted(monkeypatch):
    async def _ok():
        return "fresh-1"

    adapter = fa.FluteAdapter(agent_id="shepherd:demo")
    monkeypatch.setattr(adapter, "_ensure_token", _ok)

    assert asyncio.run(adapter.ensure_token()) == "fresh-1"
    assert fa.read_cached_token("demo") == "fresh-1"


def test_registration_failure_degrades_without_cache(monkeypatch):
    async def _fail():
        return None

    adapter = fa.FluteAdapter(agent_id="shepherd:demo")
    monkeypatch.setattr(adapter, "_ensure_token", _fail)

    assert asyncio.run(adapter.ensure_token()) == ""
    assert fa.read_cached_token("demo") == ""


# ── 登记应答解析（字段名 + 成功码）───────────────────────────────────────────


class _FakeResp:
    def __init__(self, status, payload):
        self.status = status
        self._payload = payload

    async def json(self):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeSession:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def post(self, *a, **kw):
        return self._resp


def _patch_http(monkeypatch, status, payload):
    monkeypatch.setattr(
        fa.aiohttp, "ClientSession", lambda *a, **kw: _FakeSession(_FakeResp(status, payload))
    )


def test_registration_parses_flute_token_field(monkeypatch):
    """牧笛登记接口的凭据字段是 `flute_token`（此前按 `token` 取值 ⇒ 永远拿不到）。"""
    _patch_http(monkeypatch, 201, {"flute_token": "tok-abc", "agent_id": "shepherd:demo"})
    adapter = fa.FluteAdapter(agent_id="shepherd:demo")
    assert asyncio.run(adapter._ensure_token()) == "tok-abc"


def test_registration_accepts_201(monkeypatch):
    """成功码是 201（此前只认 200 ⇒ 即使字段对了也拿不到）。"""
    _patch_http(monkeypatch, 201, {"flute_token": "tok-201"})
    adapter = fa.FluteAdapter(agent_id="shepherd:demo")
    assert asyncio.run(adapter._ensure_token()) == "tok-201"


def test_registration_falls_back_to_token_field(monkeypatch):
    """兼容旧字段名（服务端若回退到 `token` 仍可用）。"""
    _patch_http(monkeypatch, 200, {"token": "legacy"})
    adapter = fa.FluteAdapter(agent_id="shepherd:demo")
    assert asyncio.run(adapter._ensure_token()) == "legacy"


def test_registration_rejected_status_returns_none(monkeypatch):
    _patch_http(monkeypatch, 500, {"flute_token": "ignored"})
    adapter = fa.FluteAdapter(agent_id="shepherd:demo")
    assert asyncio.run(adapter._ensure_token()) is None


def test_registration_empty_payload_returns_none(monkeypatch):
    _patch_http(monkeypatch, 201, {"note": "no token here"})
    adapter = fa.FluteAdapter(agent_id="shepherd:demo")
    assert asyncio.run(adapter._ensure_token()) is None


# ── 关闭码提取 + 配置类错误不重试 ───────────────────────────────────────────


class _ClosedWithCode(Exception):
    def __init__(self, code):
        super().__init__(f"received {code} (private use)")
        self.code = code


class _Frame:
    def __init__(self, code):
        self.code = code


class _ClosedWithFrames(Exception):
    def __init__(self, code):
        super().__init__("closed")
        self.rcvd = _Frame(code)


def test_close_code_extraction():
    assert fa._close_code(_ClosedWithCode(4001)) == 4001
    assert fa._close_code(_ClosedWithFrames(4003)) == 4003
    assert fa._close_code(RuntimeError("no code")) is None


def test_ws_loop_stops_on_fatal_close(monkeypatch):
    """被 4xxx 拒绝（缺凭据/未授权）⇒ 一次即停，不得进入重连循环。"""
    calls = {"n": 0}

    async def _reject():
        calls["n"] += 1
        raise _ClosedWithCode(4001)

    adapter = fa.FluteAdapter(agent_id="shepherd:demo", flute_token="tok")
    monkeypatch.setattr(adapter, "_connect_ws", _reject)
    adapter._running = True

    asyncio.run(adapter._ws_loop())

    assert calls["n"] == 1, "配置类错误不应重试"
    assert adapter._running is False, "停止后不得再拉起重连"


def test_ws_loop_keeps_retrying_on_transient_error(monkeypatch):
    """没有关闭码的异常属瞬时故障 ⇒ 仍应重连（这是既有行为，不能被误伤）。"""
    calls = {"n": 0}
    adapter = fa.FluteAdapter(agent_id="shepherd:demo", flute_token="tok")

    async def _flaky():
        calls["n"] += 1
        if calls["n"] >= 2:
            adapter._running = False  # 让循环自然退出，避免真等退避
        raise RuntimeError("connection reset")

    async def _no_sleep(_seconds):
        return None

    monkeypatch.setattr(adapter, "_connect_ws", _flaky)
    monkeypatch.setattr(fa.asyncio, "sleep", _no_sleep)
    adapter._running = True

    asyncio.run(adapter._ws_loop())

    assert calls["n"] == 2, "瞬时故障应继续重连"
