"""LLM ``model.fallback`` 模型链（docs/design/llm-upstream-retry.md §四）.

覆盖：
- 主模型 502 重试耗尽 → fallback 模型成功，调用次数 = (1 + max_retries) + 1
- 主模型 401（确定性 4xx）直接失败，不触碰 fallback
- 主模型 5xx 请求校验错误体（不可重试）不 fallback
- fallback 也失败 → 抛最后一个错误，列表按顺序尝试
- 每个 fallback 模型只做一次初始尝试（不各自跑满重试）
- 显式 ``model=`` 的辅助调用不走 fallback
- ``model.fallback=[]`` → 行为与今天一致（不 fallback）
- 三套 api_style（anthropic / openai_chat / openai_responses）共用同一机制
- 日志含主模型 / fallback 模型 / kind / status，不含 key / payload
- ``from_merged_config`` 读取 ``model.fallback`` + 列表清洗

全部使用 httpx.MockTransport——不触网。
"""

from __future__ import annotations

import httpx
import pytest

import shepherd.core.llm as llm_mod
from shepherd.core.llm import LLM, LLMError

#: 捕获真实客户端类：monkeypatch 会把 ``httpx.AsyncClient`` 换成工厂，连续安装
#: 多个 transport 时不能再从模块属性取（会拿到上一个工厂）。
_REAL_ASYNC_CLIENT = httpx.AsyncClient


# ── helpers ─────────────────────────────────────────────────────────

def _client(**overrides) -> LLM:
    kwargs = dict(
        model="main-model",
        base_url="https://api.example.invalid",
        api_key="test-key",
        api_style="anthropic",
        max_retries=2,
        retry_base_delay=1.0,
        retry_max_delay=10.0,
    )
    kwargs.update(overrides)
    return LLM(**kwargs)


def _ok_json(api_style: str) -> dict:
    if api_style == "openai_chat":
        return {
            "choices": [
                {"message": {"content": "ok"}, "finish_reason": "stop"}
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        }
    if api_style == "openai_responses":
        return {
            "output": [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": "ok"}],
                }
            ],
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    return {
        "content": [{"type": "text", "text": "ok"}],
        "usage": {"input_tokens": 1, "output_tokens": 1},
        "stop_reason": "end_turn",
    }


def _ok(api_style: str = "anthropic") -> httpx.Response:
    return httpx.Response(200, json=_ok_json(api_style))


def _scripted_transport(monkeypatch, script):
    """按顺序回放 *script*（Response 或异常实例）并记录请求。"""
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


def _requested_models(calls: list[httpx.Request]) -> list[str]:
    import json

    return [json.loads(c.content.decode("utf-8"))["model"] for c in calls]


@pytest.fixture
def sleeps(monkeypatch):
    recorded: list[float] = []

    async def fake_sleep(delay: float) -> None:
        recorded.append(delay)

    monkeypatch.setattr(llm_mod.asyncio, "sleep", fake_sleep)
    return recorded


# ── 主模型耗尽 → fallback 成功 ──────────────────────────────────────

async def test_retryable_exhaustion_falls_back_to_next_model(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            _ok(),
        ],
    )
    client = _client(max_retries=2, fallback_models=["fallback-model"])
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    # (1 + max_retries) 主模型尝试 + 1 次 fallback 初始尝试
    assert len(calls) == (1 + 2) + 1
    assert _requested_models(calls) == [
        "main-model",
        "main-model",
        "main-model",
        "fallback-model",
    ]
    assert len(sleeps) == 2


@pytest.mark.parametrize("api_style", ["anthropic", "openai_chat", "openai_responses"])
async def test_all_api_styles_share_the_fallback_mechanism(
    monkeypatch, sleeps, api_style
):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            _ok(api_style),
        ],
    )
    client = _client(
        api_style=api_style, max_retries=2, fallback_models=["fallback-model"]
    )
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    assert len(calls) == 4
    assert _requested_models(calls)[-1] == "fallback-model"


# ── 不可重试错误不 fallback ─────────────────────────────────────────

@pytest.mark.parametrize("status", [400, 401, 403, 404, 422])
async def test_deterministic_4xx_fails_without_fallback(
    monkeypatch, sleeps, status
):
    calls = _scripted_transport(
        monkeypatch, [httpx.Response(status, text=f"err-{status}")]
    )
    client = _client(fallback_models=["fallback-model"])
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    assert len(calls) == 1
    assert sleeps == []
    assert str(excinfo.value) == f"API {status}: err-{status}"


async def test_5xx_validation_body_fails_without_fallback(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(
                500,
                text='{"error":{"type":"invalid_request_error","message":"bad"}}',
            )
        ],
    )
    client = _client(fallback_models=["fallback-model"])
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    assert len(calls) == 1
    assert sleeps == []
    assert excinfo.value.retryable is False


# ── fallback 链顺序 / 单次尝试 / 全失败 ──────────────────────────────

async def test_fallback_chain_follows_declared_order(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(503, text="fb-a down"),
            _ok(),
        ],
    )
    client = _client(
        max_retries=2,
        fallback_models=["fallback-a", "fallback-b"],
    )
    result = await client.chat([{"role": "user", "content": "hi"}])

    assert result["content"] == "ok"
    assert _requested_models(calls) == [
        "main-model",
        "main-model",
        "main-model",
        "fallback-a",
        "fallback-b",
    ]
    # 每个 fallback 只做一次初始尝试 —— 不为 fallback-a 再等重试
    assert len(sleeps) == 2


async def test_each_fallback_attempts_once_without_retries(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="fallback down"),
        ],
    )
    client = _client(max_retries=2, fallback_models=["fallback-model"])
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    # 主模型 3 次 + fallback 1 次（不再跑满重试）
    assert len(calls) == 4
    assert _requested_models(calls)[-1] == "fallback-model"
    assert str(excinfo.value) == "API 502: fallback down"
    assert excinfo.value.status_code == 502


async def test_all_fallbacks_fail_raises_last_error(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="main down"),
            httpx.Response(502, text="main down"),
            httpx.Response(502, text="main down"),
            httpx.Response(503, text="fb-a down"),
            httpx.Response(504, text="fb-b down"),
        ],
    )
    client = _client(
        max_retries=2,
        fallback_models=["fallback-a", "fallback-b"],
    )
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    assert len(calls) == 5
    assert _requested_models(calls)[-2:] == ["fallback-a", "fallback-b"]
    assert str(excinfo.value) == "API 504: fb-b down"
    assert excinfo.value.status_code == 504


# ── 显式 model= 不走 fallback ───────────────────────────────────────

async def test_explicit_model_argument_skips_fallback(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
        ],
    )
    client = _client(max_retries=2, fallback_models=["fallback-model"])
    with pytest.raises(LLMError) as excinfo:
        await client.chat(
            [{"role": "user", "content": "hi"}], model="explicit-model"
        )

    assert len(calls) == 3  # 1 + max_retries；无 fallback 尝试
    assert _requested_models(calls) == ["explicit-model"] * 3
    assert str(excinfo.value) == "API 502: bad gateway"


# ── fallback 为空 ⇒ 行为不变 ────────────────────────────────────────

async def test_empty_fallback_list_keeps_existing_behavior(monkeypatch, sleeps):
    calls = _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
        ],
    )
    client = _client(max_retries=2, fallback_models=[])
    with pytest.raises(LLMError) as excinfo:
        await client.chat([{"role": "user", "content": "hi"}])

    assert len(calls) == 3
    assert _requested_models(calls) == ["main-model"] * 3
    assert str(excinfo.value) == "API 502: bad gateway"


# ── 列表清洗 ────────────────────────────────────────────────────────

def test_fallback_list_is_cleaned_deduped_and_excludes_default():
    client = LLM(
        "main-model",
        "https://api.example.invalid",
        "k",
        fallback_models=[
            "  ",
            "fb-a",
            "fb-a",
            "main-model",
            3,
            None,
            " fb-b ",
            "",
        ],
    )
    assert client.fallback_models == ("fb-a", "fb-b")


def test_fallback_non_list_shape_is_not_treated_as_list():
    client = LLM(
        "main-model",
        "https://api.example.invalid",
        "k",
        fallback_models="fb-a",  # type: ignore[arg-type]
    )
    assert client.fallback_models == ()


def test_direct_construction_defaults_to_empty_fallback():
    client = LLM("m", "https://api.example.invalid", "k")
    assert client.fallback_models == ()


# ── 配置读取 ────────────────────────────────────────────────────────

def test_from_merged_config_reads_model_fallback(monkeypatch):
    monkeypatch.setenv("SHEPHERD_TEST_FALLBACK_KEY", "test-key")
    config = {
        "model": {
            "default": "main-model",
            "api_key_env": "SHEPHERD_TEST_FALLBACK_KEY",
            "base_url": "https://api.example.invalid",
            "fallback": ["fb-a", "fb-b", "fb-a", "main-model", ""],
        },
        "providers": {},
    }
    client = LLM.from_merged_config(config, "probe")
    assert client.fallback_models == ("fb-a", "fb-b")


def test_from_merged_config_absent_fallback_is_empty(monkeypatch):
    monkeypatch.setenv("SHEPHERD_TEST_FALLBACK_KEY", "test-key")
    config = {
        "model": {
            "default": "main-model",
            "api_key_env": "SHEPHERD_TEST_FALLBACK_KEY",
            "base_url": "https://api.example.invalid",
        },
        "providers": {},
    }
    client = LLM.from_merged_config(config, "probe")
    assert client.fallback_models == ()


# ── 日志：不泄漏 key / payload ───────────────────────────────────────

async def test_fallback_warning_logs_models_and_status_without_secrets(
    monkeypatch, sleeps, caplog
):
    _scripted_transport(
        monkeypatch,
        [
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            httpx.Response(502, text="bad gateway"),
            _ok(),
        ],
    )
    client = _client(
        api_key="super-secret-key",
        max_retries=2,
        fallback_models=["fallback-model"],
    )
    with caplog.at_level("WARNING", logger="shepherd.core.llm"):
        result = await client.chat(
            [{"role": "user", "content": "payload-secret-marker"}]
        )

    assert result["content"] == "ok"
    log_text = "\n".join(r.message for r in caplog.records)
    assert "main-model" in log_text
    assert "fallback-model" in log_text
    assert "502" in log_text
    assert "http" in log_text
    assert "super-secret-key" not in log_text
    assert "payload-secret-marker" not in log_text
    assert "fallback" in log_text
