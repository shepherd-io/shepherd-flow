"""LLM 上游错误分类 + 有界重试（docs/design/llm-upstream-retry.md）。

覆盖：
- 502 → 502 → 200 单 turn 成功，共 3 次尝试（含首次）
- 401 等确定性 4xx 只尝试 1 次、不等待
- 408 / 425 / 429 / 5xx 可重试；5xx 请求校验错误体直接失败
- ``Retry-After``（数字 / HTTP-date）生效、上限 600s、0 / 过期不等待
- 重试耗尽后错误文本仍是 ``API 502: ...``
- ``max_retries: 0`` 与今天行为一致（单次尝试、不等待）
- timeout / network 可重试
- ``from_merged_config`` 读取 ``model.max_retries`` / 延迟 / timeout
- ``LLMError`` 保留旧构造签名与文本形状

全部使用 httpx.MockTransport 或 monkeypatch——不触网。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx
import pytest

import shepherd.core.llm as llm_mod
from shepherd.config_loader import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_RETRY_BASE_DELAY,
    DEFAULT_RETRY_MAX_DELAY,
)
from shepherd.core.llm import LLM, LLMError

#: 捕获真实客户端类：monkeypatch 会把 ``httpx.AsyncClient`` 换成工厂，连续安装
#: 多个 transport 时不能再从模块属性取（会拿到上一个工厂）。
_REAL_ASYNC_CLIENT = httpx.AsyncClient


# ── helpers ─────────────────────────────────────────────────────────

def _client(**overrides) -> LLM:
    kwargs = dict(
        model="test-model",
        base_url="https://api.example.invalid",
        api_key="test-key",
        api_style="anthropic",
        max_retries=3,
        retry_base_delay=1.0,
        retry_max_delay=10.0,
    )
    kwargs.update(overrides)
    return LLM(**kwargs)


def _ok_json() -> dict:
    return {
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "stop_reason": "end_turn",
    }


def _ok() -> httpx.Response:
    return httpx.Response(200, json=_ok_json())


def _scripted_transport(monkeypatch, script):
    """按顺序回放 *script*（Response 或异常实例）并记录请求次数。"""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        item = script.pop(0) if script else httpx.Response(500, text="exhausted")
        if isinstance(item, BaseException):
            raise item
        return item

    def factory(*args, **kwargs):
        return _REAL_ASYNC_CLIENT(transport=httpx.MockTransport(handler))

    monkeypatch.setattr(llm_mod.httpx, "AsyncClient", factory)
    return calls


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(llm_mod.asyncio, "sleep", fake_sleep)
    return recorded


# ── LLMError 兼容性 ────────────────────────────────────────────────

def test_llm_error_old_constructor_is_compatible():
    err = LLMError("legacy message")
    assert str(err) == "legacy message"
    assert err.status_code is None
    assert err.retryable is False
    assert err.retry_after is None
    assert err.kind == "unknown"


def test_llm_error_carries_classification_fields():
    err = LLMError(
        "API 429: slow down",
        status_code=429,
        retryable=True,
        retry_after=3.0,
        kind="http",
    )
    assert str(err) == "API 429: slow down"
    assert err.status_code == 429
    assert err.retryable is True
    assert err.retry_after == 3.0
    assert err.kind == "http"


# ── 单 turn 重试成功 ────────────────────────────────────────────────

async def test_two_502_then_200_succeeds_in_one_turn(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            _ok(),
        ],
    )
    client = _client()
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    assert len(calls) == 3
    assert len(sleeps) == 2


async def test_deterministic_4xx_attempts_once_and_waits_zero(monkeypatch, sleeps):
    for status in (400, 401, 403, 404, 422):
        calls = _scripted_transport(
            monkeypatch, [httpx.Response(status, text=f"err-{status}")]
        )
        client = _client()
        with pytest.raises(LLMError) as excinfo:
            await client.chat([{"role": "user", "content": "hi"}])

        err = excinfo.value
        assert len(calls) == 1, f"{status} must not be retried"
        assert sleeps == [], f"{status} must not wait"
        assert str(err) == f"API {status}: err-{status}"
        assert err.status_code == status
        assert err.retryable is False
        assert err.kind == "http"


@pytest.mark.parametrize("status", [408, 425, 429, 500, 503])
async def test_retryable_status_codes_retry(monkeypatch, sleeps, status):
    calls = _scripted_transport(
        monkeypatch,
        [httpx.Response(status, text="transient"), _ok()],
    )
    client = _client()
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    assert len(calls) == 2
    assert len(sleeps) == 1


async def test_5xx_validation_body_fails_fast(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(
                500,
                text='{"error":{"type":"invalid_request_error","message":"bad"}}',
            )
        ],
    )
    client = _client()
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    assert len(calls) == 1
    assert sleeps == []
    assert excinfo.value.retryable is False


async def test_retry_after_header_seconds_is_respected(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(
                429,
                text="slow down",
                headers={"Retry-After": "3"},
            ),
            _ok(),
        ],
    )
    client = _client()
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    assert len(calls) == 2
    assert sleeps == [3.0]


async def test_retry_after_zero_does_not_sleep(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(503, text="try later", headers={"Retry-After": "0"}),
            _ok(),
        ],
    )
    client = _client()
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    assert len(calls) == 2
    assert sleeps == []


def test_parse_retry_after_seconds_date_and_cap():
    assert llm_mod._parse_retry_after("3") == 3.0
    assert llm_mod._parse_retry_after("0") == 0.0
    assert llm_mod._parse_retry_after("-5") == 0.0
    assert llm_mod._parse_retry_after("9999") == 600.0
    assert llm_mod._parse_retry_after("not-a-value") is None
    assert llm_mod._parse_retry_after(None) is None
    assert llm_mod._parse_retry_after("") is None

    future = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=30))
    parsed_future = llm_mod._parse_retry_after(future)
    assert parsed_future is not None
    assert 0 < parsed_future <= 30.5

    past = format_datetime(datetime.now(timezone.utc) - timedelta(seconds=30))
    assert llm_mod._parse_retry_after(past) == 0.0


def test_backoff_is_exponential_capped_and_jittered(monkeypatch):
    err = LLMError("API 502: x", status_code=502, retryable=True, kind="http")
    monkeypatch.setattr(llm_mod.random, "uniform", lambda a, b: 0.0)
    assert llm_mod._retry_delay(0, err, 1.0, 10.0) == 1.0
    assert llm_mod._retry_delay(1, err, 1.0, 10.0) == 2.0
    assert llm_mod._retry_delay(5, err, 1.0, 10.0) == 10.0

    monkeypatch.setattr(llm_mod.random, "uniform", lambda a, b: b)
    delay = llm_mod._retry_delay(0, err, 1.0, 10.0)
    assert delay == 1.5  # base + 0.5 * base jitter


async def test_exhausted_retries_keep_api_error_text(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
        ],
    )
    client = _client(max_retries=2)
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    err = excinfo.value
    assert len(calls) == 3  # 1 first attempt + 2 retries
    assert len(sleeps) == 2
    assert str(err) == "API 502: bad gateway"
    assert err.status_code == 502
    assert err.retryable is True
    assert err.kind == "http"


async def test_retry_logs_attempt_status_and_delay_without_key(
    monkeypatch, sleeps, caplog
):
    _scripted_transport(
        monkeypatch,
        [httpx.Response(503, text="try later"), _ok()],
    )
    client = _client(api_key="super-secret-key")
    with caplog.at_level("WARNING", logger="shepherd.core.llm"):
        result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    log_text = "\n".join(r.message for r in caplog.records)
    assert "503" in log_text
    assert "http" in log_text
    assert "1/3" in log_text
    assert "super-secret-key" not in log_text


async def test_max_retries_zero_matches_legacy_single_attempt(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch, [httpx.Response(502, text="bad gateway")]
    )
    client = _client(max_retries=0)
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    assert len(calls) == 1
    assert sleeps == []
    assert str(excinfo.value) == "API 502: bad gateway"


async def test_timeout_is_retryable(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [httpx.ReadTimeout("timed out"), _ok()],
    )
    client = _client()
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    assert len(calls) == 2
    assert len(sleeps) == 1


async def test_timeout_error_message_and_kind(monkeypatch, sleeps):
    calls = _scripted_transport(monkeypatch, [httpx.ReadTimeout("timed out")])
    client = _client(max_retries=0)
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    err = excinfo.value
    assert len(calls) == 1
    assert str(err) == "Timeout: https://api.example.invalid/v1/messages"
    assert err.retryable is True
    assert err.kind == "timeout"
    assert err.status_code is None


async def test_network_error_is_retryable(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [httpx.ConnectError("connection refused"), _ok()],
    )
    client = _client()
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    assert len(calls) == 2
    assert len(sleeps) == 1


async def test_network_error_message_and_kind(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch, [httpx.ConnectError("connection refused")]
    )
    client = _client(max_retries=0)
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    err = excinfo.value
    assert len(calls) == 1
    assert str(err).startswith("Network: ")
    assert err.retryable is True
    assert err.kind == "network"
    assert err.status_code is None


# ── 配置读取 ─────────────────────────────────────────────────────────

def test_direct_construction_defaults_remain_compatible():
    client = LLM("m", "https://api.example.invalid", "k")
    assert client.max_retries == DEFAULT_MAX_RETRIES
    assert client.retry_base_delay == DEFAULT_RETRY_BASE_DELAY
    assert client.retry_max_delay == DEFAULT_RETRY_MAX_DELAY
    assert client.timeout == DEFAULT_REQUEST_TIMEOUT


def test_from_merged_config_reads_retry_budget(monkeypatch):
    monkeypatch.setenv("SHEPHERD_TEST_RETRY_KEY", "test-key")
    config = {
        "model": {
            "default": "test-model",
            "api_key_env": "SHEPHERD_TEST_RETRY_KEY",
            "base_url": "https://api.example.invalid",
            "max_retries": 7,
            "retry_base_delay": 0.5,
            "retry_max_delay": 20.0,
            "timeout": 12.5,
        },
        "providers": {},
    }
    client = LLM.from_merged_config(config, "probe")
    assert client.max_retries == 7
    assert client.retry_base_delay == 0.5
    assert client.retry_max_delay == 20.0
    assert client.timeout == 12.5


def test_from_merged_config_defaults_when_absent(monkeypatch):
    monkeypatch.setenv("SHEPHERD_TEST_RETRY_KEY", "test-key")
    config = {
        "model": {
            "default": "test-model",
            "api_key_env": "SHEPHERD_TEST_RETRY_KEY",
            "base_url": "https://api.example.invalid",
        },
        "providers": {},
    }
    client = LLM.from_merged_config(config, "probe")
    assert client.max_retries == DEFAULT_MAX_RETRIES
    assert client.retry_base_delay == DEFAULT_RETRY_BASE_DELAY
    assert client.retry_max_delay == DEFAULT_RETRY_MAX_DELAY
    assert client.timeout == DEFAULT_REQUEST_TIMEOUT


def test_from_merged_config_zero_max_retries_is_preserved(monkeypatch):
    monkeypatch.setenv("SHEPHERD_TEST_RETRY_KEY", "test-key")
    config = {
        "model": {
            "default": "test-model",
            "api_key_env": "SHEPHERD_TEST_RETRY_KEY",
            "base_url": "https://api.example.invalid",
            "max_retries": 0,
        },
        "providers": {},
    }
    client = LLM.from_merged_config(config, "probe")
    assert client.max_retries == 0


def test_from_merged_config_invalid_budget_falls_back(monkeypatch):
    monkeypatch.setenv("SHEPHERD_TEST_RETRY_KEY", "test-key")
    config = {
        "model": {
            "default": "test-model",
            "api_key_env": "SHEPHERD_TEST_RETRY_KEY",
            "base_url": "https://api.example.invalid",
            "max_retries": "bogus",
            "retry_base_delay": -1,
            "retry_max_delay": "nan",
            "timeout": 0,
        },
        "providers": {},
    }
    client = LLM.from_merged_config(config, "probe")
    assert client.max_retries == DEFAULT_MAX_RETRIES
    assert client.retry_base_delay == DEFAULT_RETRY_BASE_DELAY
    assert client.retry_max_delay == DEFAULT_RETRY_MAX_DELAY
    assert client.timeout == DEFAULT_REQUEST_TIMEOUT
