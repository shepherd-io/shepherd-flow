"""模型端点（base URL + 接口方言）· 定向验收。

对齐 ``docs/design/provider-endpoint.md`` 的验收 1–8（9 / 10 在安装器用例里）：

  1. 不设任何端点变量 ⇒ 行为与今天逐字一致（官方 DeepSeek · Anthropic 方言 ·
     请求打到 ``https://api.deepseek.com/anthropic/v1/messages``）
  2. ``SHEPHERD_BASE_URL=http://127.0.0.1:8000/v1`` ⇒ 方言 ``openai_chat``，
     请求打到 ``/chat/completions``
  3. 同上 + ``SHEPHERD_API_STYLE=anthropic`` ⇒ 请求打到 ``/v1/messages``
  4. ``http://8.8.8.8:8000/v1`` ⇒ 配置期 warning（明文过网），**不阻断**
  5. env 与 ``model.base_url`` 同时存在 ⇒ env 胜；doctor 与运行时算出同一主机
     （同一函数 = ``resolve_base_url``）
  6. 填成完整端点 ``.../v1/chat/completions`` ⇒ 校验失败，文案指出「前缀」
  7. ``model.provider: local-vllm`` + ``base_url`` ⇒ 校验通过（不再因名字被拒）
  8. ``SHEPHERD_API_STYLE=openai``（非法值）⇒ 起不来，错误列出
     ``anthropic | openai_chat | openai_responses``

判据只落在两处：**请求真实发出的 URL**（用假 httpx 捕获，不发真请求）与
**校验器输出**（``validate_config``）。不写任何真实端点值进仓库：示例一律用
保留地址（``127.0.0.1`` / ``10.0.0.5`` / ``8.8.8.8``）。

Design: docs/design/provider-endpoint.md
"""

from __future__ import annotations

import pytest

from shepherd.config_loader import load_profile_config
from shepherd.config_validator import validate_config
from shepherd.core.llm import LLM
from shepherd.core import llm as llm_mod
from shepherd.providers import DialectError
from shepherd.providers.provider_dialect import (
    API_STYLES,
    infer_api_style,
    normalize_base_url,
)

ANTHROPIC_TEXT_BODY = {
    "content": [{"type": "text", "text": "ok"}],
    "usage": {"input_tokens": 1, "output_tokens": 1},
    "stop_reason": "end_turn",
}
OPENAI_TEXT_BODY = {
    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
}


class _Response:
    def __init__(self, body: dict) -> None:
        self._body = body

    def raise_for_status(self) -> None:  # noqa: D401 - 假响应，永远 200
        return None

    def json(self) -> dict:
        return self._body


class _PostCapture:
    """假 ``httpx.AsyncClient``：记下 **URL 与 payload**，不发请求。"""

    def __init__(self, body: dict) -> None:
        self._body = body
        self.urls: list[str] = []
        self.payloads: list[dict] = []

    def __call__(self, *args, **kwargs) -> "_PostCapture":  # AsyncClient(timeout=…)
        return self

    async def __aenter__(self) -> "_PostCapture":
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    async def post(self, url, json=None, headers=None):
        self.urls.append(url)
        self.payloads.append(json or {})
        return _Response(self._body)


def _profile(tmp_path, body: str) -> dict:
    """在临时 SHEPHERD_HOME 下写一个 profile.yaml 并返回**合并后**的配置。"""
    profile_dir = tmp_path / "profiles" / "probe"
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(body, encoding="utf-8")
    return load_profile_config("probe", base_dir=str(tmp_path))


@pytest.fixture(autouse=True)
def _clean_endpoint_env(monkeypatch):
    """端点的两个变量不许从外层 shell 漏进来（否则用例形态由运行者决定）。"""
    monkeypatch.delenv("SHEPHERD_BASE_URL", raising=False)
    monkeypatch.delenv("SHEPHERD_API_STYLE", raising=False)
    monkeypatch.setenv("PROBE_KEY", "k")


async def _post_url(config: dict, body: dict) -> tuple[str, dict]:
    llm = LLM.from_merged_config(config, "probe")
    capture = _PostCapture(body)()
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(llm_mod.httpx, "AsyncClient", capture)
        await llm.chat([{"role": "user", "content": "hi"}])
    return capture.urls[0], capture.payloads[0]


# ══════════════════════════════════════════════════════════════════════
# 1 · 默认行为逐字不变
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_default_endpoint_is_unchanged(tmp_path):
    """不设任何端点变量 ⇒ 官方 DeepSeek + Anthropic 方言 + ``/v1/messages``。"""
    config = _profile(
        tmp_path,
        "model:\n  default: deepseek-chat\n  provider: deepseek\n  api_key_env: PROBE_KEY\n",
    )
    llm = LLM.from_merged_config(config, "probe")
    assert llm.base_url == "https://api.deepseek.com/anthropic"
    assert llm.api_style == "anthropic"
    assert llm.dialect.name == "anthropic"

    url, payload = await _post_url(config, ANTHROPIC_TEXT_BODY)
    assert url == "https://api.deepseek.com/anthropic/v1/messages"
    # 参数名仍由 Anthropic 方言决定（没被启发式改成 OpenAI 形态）
    assert payload["max_tokens"] == 4096


# ══════════════════════════════════════════════════════════════════════
# 2 / 3 · 自建 OpenAI 兼容端点 ⇒ 方言跟着端点走（显式永远优先）
# ══════════════════════════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_env_endpoint_switches_dialect_to_openai(tmp_path, monkeypatch):
    """``SHEPHERD_BASE_URL=http://127.0.0.1:8000/v1`` ⇒ openai_chat + ``/chat/completions``。"""
    monkeypatch.setenv("SHEPHERD_BASE_URL", "http://127.0.0.1:8000/v1")
    config = _profile(
        tmp_path,
        "model:\n  default: local-model\n  provider: deepseek\n  api_key_env: PROBE_KEY\n",
    )
    llm = LLM.from_merged_config(config, "probe")
    assert llm.base_url == "http://127.0.0.1:8000/v1"
    assert llm.api_style == "openai_chat"

    url, _payload = await _post_url(config, OPENAI_TEXT_BODY)
    assert url == "http://127.0.0.1:8000/v1/chat/completions"


@pytest.mark.asyncio
async def test_explicit_api_style_wins_over_the_endpoint_heuristic(tmp_path, monkeypatch):
    """同上端点 + ``SHEPHERD_API_STYLE=anthropic`` ⇒ 仍打 ``/v1/messages``。"""
    monkeypatch.setenv("SHEPHERD_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("SHEPHERD_API_STYLE", "anthropic")
    config = _profile(
        tmp_path,
        "model:\n  default: local-model\n  provider: deepseek\n  api_key_env: PROBE_KEY\n",
    )
    llm = LLM.from_merged_config(config, "probe")
    assert llm.api_style == "anthropic"

    url, _payload = await _post_url(config, ANTHROPIC_TEXT_BODY)
    # 端点是 ``…/v1``（自建端点的常见形态）⇒ 拼出 ``…/v1/messages``，
    # **不**会变成 ``…/v1/v1/messages``（同一份端点两种方言都可用）。
    assert url == "http://127.0.0.1:8000/v1/messages"


# ══════════════════════════════════════════════════════════════════════
# 4 · 明文 http 过公网 ⇒ warning，不阻断
# ══════════════════════════════════════════════════════════════════════

def _cfg(**model_extra) -> dict:
    model = {"default": "m1", "api_key_env": "PROBE_KEY", "provider": "deepseek"}
    model.update(model_extra)
    return {
        "profile": {"id": "probe", "name": "Probe"},
        "model": model,
        "deployment": {"gateway_mode": "shared", "platforms": []},
        "security": {"approval_mode": "smart"},
    }


def test_public_plaintext_http_is_a_warning_not_an_error():
    errors = validate_config(_cfg(base_url="http://8.8.8.8:8000/v1"))
    assert not [e for e in errors if e.severity == "error"], errors
    warnings = [e for e in errors if e.severity == "warning" and e.path == "model.base_url"]
    assert len(warnings) == 1, errors
    assert "明文" in warnings[0].message


def test_private_or_loopback_http_is_not_warned():
    """内网 / 环回是合法部署形态 ⇒ **明文风险**不提示（否则告警会变成噪音被忽略）。

    版本段判据上线后，缺版本段的 ``openai_chat`` 端点会另有 ``ENDPOINT_MAYBE_MISSING_VERSION``
    一条 —— 那是**另一条判据**（路径正确性，与是否过公网无关）。这里只钉明文风险，
    两条判据各钉各的，避免互相掩盖。
    """
    for url in ("http://127.0.0.1:8000/v1", "http://10.0.0.5:8000/v1", "http://localhost:8000"):
        errors = validate_config(_cfg(base_url=url))
        assert not [e for e in errors if e.code == "SECURITY_RISK"], url


# ══════════════════════════════════════════════════════════════════════
# 5 · 双源：env 胜；doctor 与运行时同一函数
# ══════════════════════════════════════════════════════════════════════

def test_env_beats_model_base_url_and_both_sides_share_one_resolver(tmp_path, monkeypatch):
    from shepherd.providers.provider_dialect import resolve_base_url

    monkeypatch.setenv("SHEPHERD_BASE_URL", "http://10.0.0.5:8000/v1")
    config = _profile(
        tmp_path,
        "model:\n  default: m1\n  provider: deepseek\n  api_key_env: PROBE_KEY\n"
        "  base_url: http://127.0.0.1:9000/v1\n",
    )
    llm = LLM.from_merged_config(config, "probe")
    assert llm.base_url == "http://10.0.0.5:8000/v1"

    # doctor 的 G 段用的是**同一个函数**（同一入参 ⇒ 同一主机，不靠约定）
    assert resolve_base_url(config["model"], config["providers"]) == llm.base_url


# ══════════════════════════════════════════════════════════════════════
# 6 · 填成完整端点 ⇒ 校验失败并指出「前缀」
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8000/v1/chat/completions",
        "http://127.0.0.1:8000/chat/completions",
        "https://api.deepseek.com/anthropic/v1/messages",
    ],
)
def test_full_endpoint_is_rejected_with_a_prefix_hint(url):
    errors = validate_config(_cfg(base_url=url))
    hard = [e for e in errors if e.severity == "error" and e.path == "model.base_url"]
    assert hard, errors
    assert "前缀" in hard[0].message


# ══════════════════════════════════════════════════════════════════════
# 7 · 自定义 provider 名 + base_url ⇒ 通过（只留「非内置」提示）
# ══════════════════════════════════════════════════════════════════════

def test_custom_provider_name_with_base_url_passes():
    errors = validate_config(_cfg(provider="local-vllm", base_url="http://10.0.0.5:8000/v1"))
    assert not [e for e in errors if e.severity == "error"], errors
    hints = [e for e in errors if e.path == "model.provider" and e.severity == "warning"]
    assert hints and hints[0].code == "NOT_BUILTIN"


def test_custom_provider_without_base_url_still_fails():
    """没有端点 ⇒ 名字无从解释，仍要报错（否则运行时才发现没有端点）。"""
    errors = validate_config(_cfg(provider="local-vllm"))
    assert [e for e in errors if e.severity == "error" and e.path == "model.provider"]


# ══════════════════════════════════════════════════════════════════════
# 8 · 非法方言取值 ⇒ 起不来（列合法值，不静默退回）
# ══════════════════════════════════════════════════════════════════════

def test_invalid_api_style_fails_loudly(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_BASE_URL", "http://127.0.0.1:8000/v1")
    monkeypatch.setenv("SHEPHERD_API_STYLE", "openai")
    config = _profile(
        tmp_path,
        "model:\n  default: m1\n  provider: deepseek\n  api_key_env: PROBE_KEY\n",
    )
    with pytest.raises(DialectError) as exc:
        LLM.from_merged_config(config, "probe")
    message = str(exc.value)
    for style in API_STYLES:
        assert style in message, message


def test_model_api_style_in_profile_is_also_explicit(tmp_path, monkeypatch):
    """``model.api_style`` 与 env 等价（同一个显式通道）。"""
    config = _profile(
        tmp_path,
        "model:\n  default: m1\n  provider: deepseek\n  api_key_env: PROBE_KEY\n"
        "  base_url: http://127.0.0.1:8000/v1\n  api_style: anthropic\n",
    )
    llm = LLM.from_merged_config(config, "probe")
    assert llm.api_style == "anthropic"


# ══════════════════════════════════════════════════════════════════════
# 归一化 / 推断 · 单元面（校验器与运行时共用同一函数）
# ══════════════════════════════════════════════════════════════════════

@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("http://127.0.0.1:8000/v1/", "http://127.0.0.1:8000/v1"),
        ("https://api.deepseek.com/anthropic", "https://api.deepseek.com/anthropic"),
        ("  https://h/v1  ", "https://h/v1"),
        ("http://h", "http://h"),
    ],
)
def test_normalize_accepts_prefixes(raw, expected):
    normalised, error = normalize_base_url(raw)
    assert error == ""
    assert normalised == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "127.0.0.1:8000/v1",
        "ftp://h/v1",
        "http:///v1",
        "http://user:pw@h/v1",
        "http://h/v1?x=1",
        "http://h/v1#frag",
        "http://h/v1/chat/completions",
        "http://h:99999/v1",
    ],
)
def test_normalize_rejects_bad_values(raw):
    normalised, error = normalize_base_url(raw)
    assert normalised == ""
    assert error


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://api.deepseek.com/anthropic", "anthropic"),
        ("https://api.deepseek.com/anthropic/v1", "anthropic"),
        ("http://127.0.0.1:8000/v1", "openai_chat"),
        ("https://ark.cn-beijing.volces.com/api/v3", "openai_chat"),
        ("https://api.anthropic.com", "anthropic"),
    ],
)
def test_infer_api_style(url, expected):
    assert infer_api_style(url) == expected
