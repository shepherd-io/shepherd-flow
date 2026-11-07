"""端点判据 · 定向验收（P2-1 / P2-2 / P2-3 收敛）。

对齐 ``docs/design/provider-endpoint.md`` §十 与 ``docs/design/configuration.md`` §7.1：
三条原本「静默失败」的端点形态，现在在**配置期**（``validate_config``）与
**运行时**（``LLM.from_merged_config``）各判一次，判据只有一份
（``shepherd.providers.endpoint_checks``）。

钉住的八件事：

1. ``SHEPHERD_BASE_URL=http://8.8.8.8:8000/v1`` + 空 ``model.base_url`` ⇒ 明文 warning，
   且 ``path == "SHEPHERD_BASE_URL"``（env 端点不再绕过告警）
2. 同一个位置换成环回地址 ⇒ 无警告
3. https 官方端点 + anthropic ⇒ 无警告（行为保持）
4. ``openai_chat`` 前缀缺版本段 ⇒ warning，文案带**实际会请求的完整 URL**
5. ``openai_chat`` 带 ``/v1`` ⇒ 无警告（行为保持）
6. Azure 形态 ⇒ error，文案点明 ``Azure`` / ``api-version``
7. 通用 query（非 Azure）⇒ 仍是「只填前缀」原文案（逐字不变）
8. 运行时兜底：告警进日志、同进程不重复、不抛异常

判据只落在校验器输出、日志与纯函数上；不写任何真实端点值（只用保留地址）。
"""

from __future__ import annotations

import logging

import pytest

from shepherd.config_validator import validate_config
from shepherd.core import llm as llm_mod
from shepherd.core.llm import LLM
from shepherd.providers.endpoint_checks import (
    CODE_AZURE_UNSUPPORTED,
    CODE_ENDPOINT_MAYBE_MISSING_VERSION,
    CODE_SECURITY_RISK,
    endpoint_warnings,
    is_azure_host,
    is_private_host,
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """端点相关变量不许从外层 shell 漏进来（否则用例形态由运行者决定）。"""
    monkeypatch.delenv("SHEPHERD_BASE_URL", raising=False)
    monkeypatch.delenv("SHEPHERD_API_STYLE", raising=False)
    monkeypatch.setenv("PROBE_KEY", "k")
    # 运行时告警是「每进程一次」的模块级状态 ⇒ 每条用例从空开始。
    llm_mod._WARNED_ENDPOINTS.clear()


def _cfg(**model_extra) -> dict:
    model = {"default": "m1", "api_key_env": "PROBE_KEY", "provider": "deepseek"}
    model.update(model_extra)
    return {
        "profile": {"id": "probe", "name": "Probe"},
        "model": model,
        "providers": {},
        "deployment": {"gateway_mode": "shared", "platforms": []},
        "security": {"approval_mode": "smart"},
    }


def _endpoint_errors(errors):
    """只看端点判据（其余安全提示与本案无关）。"""
    codes = {
        CODE_SECURITY_RISK,
        CODE_ENDPOINT_MAYBE_MISSING_VERSION,
        CODE_AZURE_UNSUPPORTED,
        "FORMAT_INVALID",
    }
    return [e for e in errors if e.code in codes]


# ══════════════════════════════════════════════════════════════════════
# P2-2 · env 端点不再绕过明文告警（1 / 2 / 3）
# ══════════════════════════════════════════════════════════════════════


def test_env_endpoint_public_plaintext_http_is_warned(monkeypatch):
    """``SHEPHERD_BASE_URL`` 是安装器用户走的路 ⇒ 与 YAML 同一条判据。"""
    monkeypatch.setenv("SHEPHERD_BASE_URL", "http://8.8.8.8:8000/v1")
    errors = _endpoint_errors(validate_config(_cfg()))
    security = [e for e in errors if e.code == CODE_SECURITY_RISK]
    assert len(security) == 1, errors
    assert security[0].severity == "warning"  # 告警绝不阻断
    assert security[0].path == "SHEPHERD_BASE_URL"
    assert "明文" in security[0].message


def test_env_endpoint_private_or_loopback_is_not_warned(monkeypatch):
    monkeypatch.setenv("SHEPHERD_BASE_URL", "http://127.0.0.1:8000/v1")
    assert _endpoint_errors(validate_config(_cfg())) == []


def test_official_https_endpoint_stays_silent():
    """行为保持：官方 https + anthropic ⇒ 零告警（存量用例的 ``errors == []``）。"""
    assert _endpoint_errors(
        validate_config(_cfg(base_url="https://api.deepseek.com/anthropic", api_style="anthropic"))
    ) == []


def test_yaml_endpoint_keeps_its_own_path(monkeypatch):
    """来源是 YAML 时报 ``model.base_url``（照 env 变量名找会白找）。"""
    errors = _endpoint_errors(
        validate_config(_cfg(base_url="http://8.8.8.8:8000/v1", api_style="anthropic"))
    )
    assert [e.path for e in errors if e.code == CODE_SECURITY_RISK] == ["model.base_url"]


# ══════════════════════════════════════════════════════════════════════
# P2-1 · openai_chat 缺版本段（4 / 5）
# ══════════════════════════════════════════════════════════════════════


def test_openai_chat_without_version_segment_is_warned_with_real_url():
    """文案必须带**实际会请求的完整 URL** —— 那是唯一能让人一眼判断对错的信息。"""
    errors = _endpoint_errors(
        validate_config(_cfg(base_url="http://127.0.0.1:8000", api_style="openai_chat"))
    )
    missing = [e for e in errors if e.code == CODE_ENDPOINT_MAYBE_MISSING_VERSION]
    assert len(missing) == 1, errors
    assert missing[0].severity == "warning"
    assert "http://127.0.0.1:8000/chat/completions" in missing[0].message


def test_openai_chat_with_version_segment_is_silent():
    """带版本段 = 拼出来的路径正确 ⇒ 不该有提示（否则告警成噪音）。"""
    assert _endpoint_errors(
        validate_config(_cfg(base_url="http://127.0.0.1:8000/v1", api_style="openai_chat"))
    ) == []


def test_anthropic_style_without_version_segment_is_silent():
    """anthropic 方言**由代码补**版本段 ⇒ 同一端点换方言就无提示。"""
    assert _endpoint_errors(
        validate_config(_cfg(base_url="http://127.0.0.1:8000", api_style="anthropic"))
    ) == []


# ══════════════════════════════════════════════════════════════════════
# P2-3 · Azure 形态（6）
# ══════════════════════════════════════════════════════════════════════


def test_azure_endpoint_is_a_clear_error():
    """带 ``?api-version=`` 的 Azure 端点：错因是「内核不支持」，不是「填错了」。"""
    errors = _endpoint_errors(
        validate_config(
            _cfg(base_url="https://x.openai.azure.com/openai/deployments/d?api-version=2024-02-01")
        )
    )
    hard = [e for e in errors if e.severity == "error"]
    assert hard, errors
    assert "Azure" in hard[0].message
    assert "api-version" in hard[0].message
    # 不再只说「不要带 query」—— 那是误导（api-version 正是 Azure 的必需参数）
    assert "只填前缀" not in hard[0].message


def test_azure_host_without_query_is_also_an_error():
    """不带 query 的 Azure 端点同样不支持（判据不看 query，看主机形态）。"""
    errors = _endpoint_errors(
        validate_config(_cfg(base_url="https://x.openai.azure.com/openai/deployments/d"))
    )
    azure = [e for e in errors if e.code == CODE_AZURE_UNSUPPORTED]
    assert azure and azure[0].severity == "error", errors


# ══════════════════════════════════════════════════════════════════════
# 7 · 通用 query 仍是原文案（逐字不变）
# ══════════════════════════════════════════════════════════════════════


def test_generic_query_keeps_the_original_wording():
    raw = "http://127.0.0.1:8000/v1?foo=1"
    errors = _endpoint_errors(validate_config(_cfg(base_url=raw)))
    assert len(errors) == 1, errors
    assert errors[0].code == "FORMAT_INVALID"
    assert errors[0].message == (
        f"模型端点只填前缀：不要带 query（?）或 fragment（#）（当前: {raw!r}）"
    )


# ══════════════════════════════════════════════════════════════════════
# 8 · 运行时兜底：日志一次、不重复、不抛
# ══════════════════════════════════════════════════════════════════════


def _runtime_config(base_url: str, api_style: str = "openai_chat") -> dict:
    return {
        "model": {
            "default": "m1",
            "provider": "deepseek",
            "api_key_env": "PROBE_KEY",
            "base_url": base_url,
            "api_style": api_style,
        },
        "providers": {},
    }


def test_runtime_logs_endpoint_warning_once(caplog):
    config = _runtime_config("http://127.0.0.1:8000")
    with caplog.at_level(logging.WARNING, logger="shepherd.core.llm"):
        first = LLM.from_merged_config(config, "probe")
        second = LLM.from_merged_config(config, "probe")
    records = [r for r in caplog.records if CODE_ENDPOINT_MAYBE_MISSING_VERSION in r.getMessage()]
    assert len(records) == 1, [r.getMessage() for r in caplog.records]
    assert "http://127.0.0.1:8000/chat/completions" in records[0].getMessage()
    # 只记日志：返回值与语义一个字没变
    assert first.base_url == second.base_url == "http://127.0.0.1:8000"
    assert first.api_style == "openai_chat"


def test_runtime_does_not_warn_on_clean_endpoint(caplog):
    config = _runtime_config("https://api.deepseek.com/anthropic", api_style="anthropic")
    with caplog.at_level(logging.WARNING, logger="shepherd.core.llm"):
        LLM.from_merged_config(config, "probe")
    assert not [r for r in caplog.records if "模型端点" in r.getMessage()]


def test_runtime_does_not_raise_on_azure(caplog):
    """运行时**不**因 Azure 形态抛异常（那会改变启动语义）；配置期才是 error。"""
    config = _runtime_config("https://x.openai.azure.com/openai/deployments/d")
    with caplog.at_level(logging.WARNING, logger="shepherd.core.llm"):
        llm = LLM.from_merged_config(config, "probe")
    assert llm.base_url == "https://x.openai.azure.com/openai/deployments/d"
    assert [r for r in caplog.records if CODE_AZURE_UNSUPPORTED in r.getMessage()]


# ══════════════════════════════════════════════════════════════════════
# 纯函数面：不读 env、不抛异常
# ══════════════════════════════════════════════════════════════════════


def test_endpoint_warnings_is_pure_and_forgiving():
    assert endpoint_warnings("", "openai_chat") == []
    assert endpoint_warnings("http://", "openai_chat") == []          # 无主机名
    assert endpoint_warnings("not a url", "openai_chat") == []        # 解析失败
    assert endpoint_warnings("ftp://127.0.0.1/v1", "openai_chat") == []  # 非 http(s)


def test_helpers_classify_hosts():
    assert is_private_host("127.0.0.1") is True
    assert is_private_host("10.1.2.3") is True
    assert is_private_host("localhost") is True
    assert is_private_host("8.8.8.8") is False
    assert is_private_host("api.deepseek.com") is False  # 判不出 ⇒ 保守按公网
    assert is_azure_host("x.openai.azure.com") is True
    assert is_azure_host("example.com") is False
