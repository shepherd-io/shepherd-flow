"""端点判据 — 校验器与运行时**共用**的一组纯函数 · Shared endpoint predicates.

存在理由（设计 ``docs/design/provider-endpoint.md`` §十 P2-1 / P2-2 / P2-3）：
三条「静默失败」的判据原先或缺失、或只活在校验器里，导致

- ``SHEPHERD_BASE_URL``（env，安装器向导走的就是这条）绕过明文 http 告警；
- ``openai_chat`` 前缀漏版本段（``http://host:8000``）会拼出 ``/chat/completions``，
  运行时与 doctor 都不吭声（doctor 只探 ``host:port``，连通 ≠ 路径对）；
- Azure 形态（``*.openai.azure.com``）不是本内核支持的方言，报错却只说
  「不要带 query」，看不出「不是填错了，是不支持」。

一份判据放在这里，``config_validator``（配置期）与 ``core/llm.py``（运行时兜底）
各调一次，避免两处漂移。

本模块**只做纯函数**：不读 ``os.environ``、不打日志、不抛异常。

Design: docs/design/provider-endpoint.md（§十 P2-1 / P2-2 / P2-3）
"""

from __future__ import annotations

import ipaddress
from urllib.parse import urlparse

#: Azure OpenAI 的主机后缀 —— 命中即「本内核不支持这种方言」。
AZURE_HOST_SUFFIX = ".openai.azure.com"

#: 判据码（调用方按码决定级别 / 去重键）。
CODE_SECURITY_RISK = "SECURITY_RISK"
CODE_ENDPOINT_MAYBE_MISSING_VERSION = "ENDPOINT_MAYBE_MISSING_VERSION"
CODE_AZURE_UNSUPPORTED = "AZURE_UNSUPPORTED"

#: Azure 形态的说明文案 —— 让读者知道「不是填错了，是内核不支持」。
_AZURE_EXPLANATION = (
    "Azure OpenAI 端点需要 ?api-version= 与 api-key 头，当前内核按 base+路径"
    "拼接且用 Bearer 鉴权，请在前置一层 OpenAI 兼容网关后指向它"
)


def is_private_host(host: str) -> bool:
    """主机是否环回 / 私网 / 本机名 · Loopback, private, or a local hostname.

    只用于「明文 http 过公网」的**告警**判据（不阻断）：判不出来的域名一律按
    「可能过公网」处理（保守方向 = 多提示一条 warning，而不是漏掉风险）。
    """
    name = str(host or "").strip().strip("[]").lower()
    if not name:
        return True
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(name)
    except ValueError:
        return False
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_unspecified
    )


def is_azure_host(host: str) -> bool:
    """主机是否 Azure OpenAI（``*.openai.azure.com``）。"""
    return str(host or "").strip().strip("[]").lower().endswith(AZURE_HOST_SUFFIX)


def looks_like_azure(raw: str) -> bool:
    """端点字符串是否像 Azure 形态（主机后缀或带 ``api-version=`` 的 query）。

    用于 :func:`normalize_base_url` 在拒绝 query 时换一句更准确的话 ——
    带 query 本身仍然是用法错误，但错因要指向「方言不支持」。
    """
    text = str(raw or "").strip()
    if "api-version=" in text.lower():
        return True
    try:
        return is_azure_host(urlparse(text).hostname or "")
    except ValueError:
        return False


def azure_unsupported_message(host_or_url: str) -> str:
    """Azure 形态的统一说明文案 · One message for every Azure sighting."""
    subject = str(host_or_url or "").strip() or "Azure OpenAI"
    return f"模型端点 {subject} 是 Azure OpenAI 形态：{_AZURE_EXPLANATION}"


def _authority(parsed) -> str:
    """``host[:port]`` —— 只印主机与端口，不印路径（路径可能暴露内网拓扑）。"""
    host = parsed.hostname or ""
    port = parsed.port
    return f"{host}:{port}" if port else host


def _path_has_version_segment(path: str) -> bool:
    """路径最后一段是否版本段（``v1`` / ``v1beta1`` / ``/openai/v1`` 都算）。"""
    segments = [seg for seg in str(path or "").split("/") if seg]
    if not segments:
        return False
    last = segments[-1]
    return len(last) >= 2 and last[0] == "v" and last[1].isdigit()


def _security_risk_message(parsed) -> str:
    """明文 http 过公网的告警文案 —— 与 ``config_validator`` 原有那条**逐字一致**。"""
    return (
        f"模型端点用明文 http 且指向公网地址 {parsed.hostname}"
        f"{':' + str(parsed.port) if parsed.port else ''}："
        "API Key 会明文过网（收窄风险用 https，或确认这是内网专用链路）"
    )


def _missing_version_message(base_url: str, path: str) -> str:
    """``openai_chat`` 缺版本段的告警文案 —— **必须**带实际会请求的完整 URL。

    只给「补个 /v1」那种提示时，读者无法判断当前到底打到哪；把拼出来的
    ``<base>/chat/completions`` 原样写进去，对错一眼可辨。
    """
    trimmed = str(path or "").rstrip("/")
    return (
        "openai_chat 只拼 /chat/completions、不补版本段；"
        f"当前会请求 {base_url}/chat/completions。"
        "若服务在 /v1 下，请把 /v1 写进端点"
        f"（若服务端确实挂在 {trimmed}/chat/completions，可忽略本提示）"
    )


def endpoint_warnings(base_url: str, api_style: str) -> list[tuple[str, str]]:
    """端点形态判据 · Endpoint shape checks.

    返回 ``[(code, message), ...]``，空列表 = 没有问题。**不抛异常**：
    空串 / 解析失败一律返回空列表（格式错误由 :func:`normalize_base_url` 报，
    不在这里重复一遍）。

    三条判据：

    - ``AZURE_UNSUPPORTED`` —— 主机是 ``*.openai.azure.com``。**不看** ``api_style``
      （这种端点无论怎么声明方言都不通）。级别由调用方定：``error``。
    - ``SECURITY_RISK`` —— 明文 ``http`` 且指向公网主机。``warning``。
    - ``ENDPOINT_MAYBE_MISSING_VERSION`` —— ``openai_chat`` 且路径最后一段不是
      版本段（``^v[0-9]``）。``warning``。
    """
    raw = str(base_url or "").strip()
    if not raw:
        return []
    try:
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        host = parsed.hostname or ""
        _ = parsed.port  # 非法端口在这里抛 ValueError
    except ValueError:
        return []
    if not host:
        return []

    findings: list[tuple[str, str]] = []

    # Azure 形态：方言不支持（与 api_style 无关）。
    if is_azure_host(host):
        findings.append(
            (CODE_AZURE_UNSUPPORTED, azure_unsupported_message(_authority(parsed)))
        )

    # 明文 http 过公网：API Key 会明文过网。
    if scheme == "http" and not is_private_host(host):
        findings.append((CODE_SECURITY_RISK, _security_risk_message(parsed)))

    # openai_chat 前缀缺版本段：会拼出 /chat/completions（多数服务 404）。
    path = parsed.path or ""
    if str(api_style or "") == "openai_chat" and not _path_has_version_segment(path):
        findings.append(
            (
                CODE_ENDPOINT_MAYBE_MISSING_VERSION,
                _missing_version_message(f"{scheme}://{parsed.netloc}{path.rstrip('/')}", path),
            )
        )

    return findings
