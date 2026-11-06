"""飞书域名可配置（``FEISHU_BASE_URL``）· 判据与单一真源.

设计：``docs/design/configuration.md`` §7.1「飞书域名」。三件事：

1. **默认行为逐字不变** —— 不设变量 ⇒ 常量与请求域名仍是
   ``https://open.feishu.cn/open-apis``（Lark 国际版之前的既有形态）
2. **覆盖生效** —— ``FEISHU_BASE_URL`` 归一化后（去尾 ``/``）同一条链路全用上：
   适配器（含模块级 ``_fetch_tenant_token``）与 ``shepherd.feishu`` 的裸发路径
3. **非法取值 ⇒ 早在启动期失败** —— ``FeishuConfigError`` 点明原因 + 改法，
   **不**静默退回官方域名（退回了就是「鉴权失败」那种极难查的现象）

外加一条**结构**判据：官方域名在本仓只有一个字面量出处
（``git grep -c 'open.feishu.cn' -- src`` 必须为 1）—— 抄第二份就是改一处漏一处。
"""

from __future__ import annotations

import os

import pytest

import shepherd.feishu as feishu
from shepherd.feishu import (
    FEISHU_BASE,
    FEISHU_BASE_ENV_VAR,
    FeishuConfigError,
    resolve_feishu_base,
)

OFFICIAL = "https://open.feishu.cn/open-apis"
LARK_INTL = "https://open.larksuite.com/open-apis"
LOCAL_PLAIN = "http://127.0.0.1:9000/open-apis"


# ── 假 httpx：只记 URL、不给网络 · Fake client: record URLs, no network ──


class _FakeResponse:
    """最小响应替身 —— 只提供 ``raise_for_status`` / ``json`` / ``status_code``。"""

    status_code = 200

    def __init__(self, payload: dict):
        self._payload = payload
        self.text = str(payload)

    def json(self) -> dict:
        return self._payload

    def raise_for_status(self) -> None:
        return None


class _FakeClient:
    """记下每次出站的完整 URL（判据落在**调用记录**上，不靠自述）。"""

    calls: list[str] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        _FakeClient.calls.append(str(url))
        if "tenant_access_token" in str(url):
            return _FakeResponse(
                {"code": 0, "tenant_access_token": "t-fake", "expire": 7200}
            )
        return _FakeResponse({"code": 0, "data": {"message_id": "om_fake"}})


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """每个用例都从「没设 FEISHU_BASE_URL」的干净态起步。"""
    monkeypatch.delenv(FEISHU_BASE_ENV_VAR, raising=False)
    # 凭据只求「非空」（本文件判的是域名，不判凭据）；值不落仓库
    monkeypatch.setenv("FEISHU_APP_ID", "cli_fake")
    monkeypatch.setenv("FEISHU_APP_SECRET", "fake-secret")
    _FakeClient.calls = []
    monkeypatch.setattr(feishu.httpx, "AsyncClient", _FakeClient)


# ── ① 默认：常量与请求域名都不变 ───────────────────────────────────────────


def test_default_constant_is_unchanged():
    """不设变量 ⇒ 常量仍是官方域名（默认行为逐字不变）。"""
    assert FEISHU_BASE == OFFICIAL
    assert resolve_feishu_base({}) == OFFICIAL
    # 空白值等同「没填」（profile.env 里写 `FEISHU_BASE_URL=` 是常态）
    assert resolve_feishu_base({FEISHU_BASE_ENV_VAR: "   "}) == OFFICIAL


async def test_default_request_urls_are_unchanged():
    """裸发路径（``shepherd.feishu``）不设变量 ⇒ 请求仍打官方域名。"""
    await feishu.send_message("oc_chat", "hello")
    assert _FakeClient.calls == [
        f"{OFFICIAL}/auth/v3/tenant_access_token/internal",
        f"{OFFICIAL}/im/v1/messages",
    ]


# ── ② 覆盖生效：Lark 国际版 / 自建网关 ─────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (LARK_INTL, LARK_INTL),
        (LOCAL_PLAIN, LOCAL_PLAIN),
        (LOCAL_PLAIN + "/", LOCAL_PLAIN),          # 去尾斜杠（不让 base 与路径拼出 //）
        ("https://open.larksuite.com:8443/open-apis", "https://open.larksuite.com:8443/open-apis"),
    ],
)
def test_override_is_normalised(raw, expected):
    """覆盖值经同一套归一化（去尾 ``/``、保留显式端口）。"""
    assert resolve_feishu_base({FEISHU_BASE_ENV_VAR: raw}) == expected


async def test_override_is_used_by_bare_requests(monkeypatch):
    """``FEISHU_BASE_URL`` ⇒ ``shepherd.feishu`` 的请求改用该域名（无 ``//`` 拼接）。"""
    monkeypatch.setenv(FEISHU_BASE_ENV_VAR, LARK_INTL + "/")
    await feishu.send_message("oc_chat", "hello")
    assert _FakeClient.calls == [
        f"{LARK_INTL}/auth/v3/tenant_access_token/internal",
        f"{LARK_INTL}/im/v1/messages",
    ]


async def test_override_is_used_by_adapter(monkeypatch):
    """适配器两个面：构造期解析一次（``base_url``）+ 模块级 token 取用同一域名。"""
    from shepherd.gateway import feishu_adapter as fa

    monkeypatch.setenv(FEISHU_BASE_ENV_VAR, LOCAL_PLAIN)
    adapter = fa.FeishuAdapter(app_id="cli_x", app_secret="s")
    assert adapter.base_url == LOCAL_PLAIN

    monkeypatch.setattr(fa.httpx, "AsyncClient", _FakeClient)
    fa._token_cache["token"] = ""
    fa._token_cache["expires_at"] = 0.0
    token = await fa._fetch_tenant_token("cli_x", "s")
    assert token == "t-fake"
    assert _FakeClient.calls == [f"{LOCAL_PLAIN}/auth/v3/tenant_access_token/internal"]


# ── ③ 非法取值：启动期硬失败、点明原因 ─────────────────────────────────────


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("ftp://open.example.com/open-apis", "http"),
        ("open.feishu.cn", "http"),                        # 没带 scheme
        (LARK_INTL + "?a=1", "query"),
        (LARK_INTL + "#frag", "query"),
        ("https://user:pass@open.example.com/open-apis", "凭据"),
        (LARK_INTL + "/im/v1/messages", "前缀"),           # 误填完整端点
    ],
)
def test_invalid_value_fails_with_reason(raw, reason):
    """非法取值 ⇒ ``FeishuConfigError``，文案含键名、原因与改法（不退回默认值）。"""
    with pytest.raises(FeishuConfigError) as excinfo:
        resolve_feishu_base({FEISHU_BASE_ENV_VAR: raw})
    message = str(excinfo.value)
    assert FEISHU_BASE_ENV_VAR in message, message
    assert reason in message, message
    assert OFFICIAL in message, f"要告诉人「留空 = 官方域名」: {message}"


def test_adapter_fails_at_startup_on_invalid_value(monkeypatch):
    """构造适配器（= 网关启动）就失败 —— 不带着错域名跑到出站才「鉴权失败」。"""
    from shepherd.gateway.feishu_adapter import FeishuAdapter

    monkeypatch.setenv(FEISHU_BASE_ENV_VAR, "ftp://open.example.com/open-apis")
    with pytest.raises(FeishuConfigError):
        FeishuAdapter(app_id="cli_x", app_secret="s")


# ── ④ 结构：官方域名只有一个字面量出处 ────────────────────────────────────


def test_official_domain_literal_has_single_source():
    """``src/`` 里 ``open.feishu.cn`` 只出现 1 次，且就在 ``FEISHU_BASE`` 那一行。

    「改一处漏一处」是这条卡要消灭的病灶（适配器曾自己抄了一份同值常量）。
    """
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    hits: list[tuple[str, int, str]] = []
    for dirpath, _dirnames, filenames in os.walk(os.path.join(repo_root, "src")):
        for name in filenames:
            if not name.endswith(".py"):
                continue
            path = os.path.join(dirpath, name)
            with open(path, encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, start=1):
                    if "open.feishu.cn" in line:
                        hits.append((os.path.relpath(path, repo_root), lineno, line.strip()))
    assert len(hits) == 1, f"官方域名有第二份字面量: {hits}"
    relpath, _lineno, line = hits[0]
    assert relpath == os.path.join("src", "shepherd", "feishu.py"), hits
    assert line.startswith("FEISHU_BASE ="), f"唯一那处必须是常量定义行: {line}"
