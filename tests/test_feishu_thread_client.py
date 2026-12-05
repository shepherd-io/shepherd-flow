"""``gateway/feishu_thread.py`` —— 话题历史客户端的判据（fixture / mock，**不碰真实接口**）.

为什么值得有测试：这条能力是「@ 时只拉增量、把话题补齐给上下文」的地基，而它
**没有任何写副作用** —— 正是那种「错了也不炸、但结论全歪」的东西：

1. **容器口径**：必须是 ``container_id_type=thread`` + ``container_id=omt_…``；
   ``thread`` 容器**不支持** ``start_time`` / ``end_time``（传了等于白传，
   还容易被误读成「过滤没命中」）—— 断言这两个键**从不出现**；
2. **翻页**：``page_token`` 只在第二页起带，``has_more`` / ``next_page_token``
   如实回传（下游「命中 last_message_id 即停」全靠它）；
3. **错误分类**：权限 / 限流 / 无效话题 / 网络四类 + 兜底 ``api_error``，
   调用方永远拿到 ``FeishuThreadError`` 子类，**不出现未分类异常**；
4. **重试**：只有可重试类（限流、网络）走**最多 2 次**指数退避（0.5s / 1.0s），
   权限错误一次都不重试（重试不会把权限变出来）；
5. **超时**：单次请求带 ``httpx.Timeout``，超时算网络类。

另按 C0 结论补一条回归：``230027`` 必须给出「群聊另需 ``im:message.group_msg``」
的明确提示（``feishu_adapter.list_messages`` 的提示集合此前不含它）。

⚠️ C0 / 前置卡实测：``im:message.group_msg`` 在 6 个在跑 App 上**全部未获批**，
真实群历史调用返回 ``230027``。本测试只用 fixture，**不代表真实接口已验证**。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, ClassVar, Self

import httpx
import pytest

from shepherd.gateway import feishu_adapter, feishu_thread
from shepherd.gateway.feishu_thread import (
    ERROR_API,
    ERROR_INVALID_THREAD,
    ERROR_NETWORK,
    ERROR_PERMISSION,
    ERROR_RATE_LIMITED,
    FeishuThreadClient,
    FeishuThreadError,
    ThreadApiError,
    ThreadInvalidThreadError,
    ThreadNetworkError,
    ThreadPermissionError,
    ThreadRateLimitedError,
    classify_error,
    list_thread_messages,
    normalize_thread_message,
)

BASE = "https://open.feishu.cn/open-apis"


# ── fakes ───────────────────────────────────────────────────────────────────


class _FakeResponse:
    def __init__(self, payload: Any, status_code: int = 200):
        self._payload = payload
        self.status_code = status_code

    def json(self) -> Any:
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _FakeClient:
    """按脚本依次返回 / 抛出；记录每次请求的参数与超时设置。"""

    calls: ClassVar[list[dict[str, Any]]] = []
    script: ClassVar[list[Any]] = []
    timeouts: ClassVar[list[Any]] = []

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        type(self).timeouts.append(kwargs.get("timeout"))

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False

    async def get(self, url: str, params: Any = None, headers: Any = None) -> _FakeResponse:
        type(self).calls.append(
            {"url": url, "params": dict(params or {}), "headers": dict(headers or {})}
        )
        entry = type(self).script.pop(0)
        if isinstance(entry, Exception):
            raise entry
        if isinstance(entry, tuple):
            status, payload = entry
            return _FakeResponse(payload, status)
        return _FakeResponse(entry)


def _page(items: list[dict[str, Any]], *, has_more: bool = False, page_token: str = "") -> dict:
    return {
        "code": 0,
        "msg": "success",
        "data": {"items": items, "has_more": has_more, "page_token": page_token},
    }


def _msg(message_id: str, **overrides: Any) -> dict[str, Any]:
    """一条飞书话题消息（只放排障/上下文要用的字段）。"""
    item: dict[str, Any] = {
        "message_id": message_id,
        "root_id": "om_root",
        "parent_id": "om_root",
        "thread_id": "omt_1",
        "msg_type": "text",
        "create_time": "1790602722000",  # 毫秒 ⇒ 归一化到秒
        "update_time": "1790602722000",
        "deleted": False,
        "updated": False,
        "chat_id": "oc_x",
        "sender": {
            "id": "ou_a",
            "id_type": "open_id",
            "sender_type": "user",
            "tenant_key": "t1",
        },
        "body": {"content": json.dumps({"text": "你好"})},
    }
    item.update(overrides)
    return item


class _SleepRecorder:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def _prime(monkeypatch: pytest.MonkeyPatch, script: list[Any]) -> _SleepRecorder:
    """装好 fake transport + token + 零等待退避；返回退避记录器。"""
    async def _fake_token(app_id: str, app_secret: str) -> str:
        return "t-123"

    monkeypatch.setattr(feishu_thread, "_fetch_tenant_token", _fake_token)
    monkeypatch.setattr(feishu_thread.httpx, "AsyncClient", _FakeClient)
    _FakeClient.calls = []
    _FakeClient.timeouts = []
    _FakeClient.script = list(script)
    return _SleepRecorder()


def _client(sleep: _SleepRecorder) -> FeishuThreadClient:
    return FeishuThreadClient(
        app_id="cli_x",
        app_secret="secret",
        base_url=BASE,
        sleep=sleep,
    )


# ── ① 单页：请求形态 + 返回字段 ─────────────────────────────────────────────


def test_single_page_request_shape_and_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(monkeypatch, [_page([_msg("om_1")])])

    page = asyncio.run(_client(sleep).list_thread_messages("omt_1"))

    assert len(page) == 1 and page.has_more is False and page.next_page_token == ""
    assert sleep.delays == [], "正常请求不该退避"

    call = _FakeClient.calls[0]
    assert call["url"] == f"{BASE}/im/v1/messages"
    params = call["params"]
    assert params["container_id_type"] == "thread", "话题回复必须换 thread 容器"
    assert params["container_id"] == "omt_1"
    assert params["sort_type"] == "ByCreateTimeDesc", "默认新 → 旧（增量同步靠它先命中最新）"
    assert params["page_size"] == 50
    assert "page_token" not in params, "首页不带 page_token"
    assert "start_time" not in params and "end_time" not in params, (
        "thread 容器不支持时间过滤 —— 这两个键一次都不该发"
    )
    assert call["headers"]["Authorization"] == "Bearer t-123"
    assert isinstance(_FakeClient.timeouts[0], httpx.Timeout), "超时控制必须在请求上"

    rec = page[0]
    # 卡片要求的字段：message_id / root_id / thread_id / sender / create_time / body / deleted
    assert rec["message_id"] == "om_1"
    assert rec["root_id"] == "om_root"
    assert rec["thread_id"] == "omt_1"
    assert rec["deleted"] is False
    assert rec["create_time"] == 1790602722, "毫秒时间戳必须归一到秒"
    assert rec["sender"] == {
        "id": "ou_a",
        "id_type": "open_id",
        "sender_type": "user",
        "name": "",
    }
    assert json.loads(rec["body"]["content"])["text"] == "你好"
    assert rec["text"] == "你好", "正文按 msg_type 提取，调用方不用再解 JSON"


def test_deleted_message_is_kept_with_marker() -> None:
    """撤回的消息**照常返回**（deleted=True）—— 存成「[撤回]」是调用方的事，不在这里丢。"""
    rec = normalize_thread_message(
        _msg("om_del", deleted=True, body={"content": '{"text":""}'})
    )
    assert rec["message_id"] == "om_del" and rec["deleted"] is True


def test_unknown_message_type_does_not_explode() -> None:
    """脏数据 / 未支持的消息类型 ⇒ 不抛（探针不该被一条脏数据打断）。"""
    rec = normalize_thread_message(
        _msg("om_x", msg_type="interactive", body={"content": "{not-json"})
    )
    assert rec["message_id"] == "om_x"
    assert isinstance(rec["text"], str), "解不出文本就退到原文，绝不抛"


# ── ② 翻页 ──────────────────────────────────────────────────────────────────


def test_page_token_forwarding(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(
        monkeypatch,
        [
            _page([_msg("om_2")], has_more=True, page_token="p2"),
            _page([_msg("om_1")]),
        ],
    )
    client = _client(sleep)

    first = asyncio.run(client.list_thread_messages("omt_1", page_size=1))
    assert first.has_more is True and first.next_page_token == "p2"

    second = asyncio.run(
        client.list_thread_messages("omt_1", page_size=1, page_token=first.next_page_token)
    )
    assert second.has_more is False and second.next_page_token == ""

    assert [c["params"].get("page_token") for c in _FakeClient.calls] == [None, "p2"]
    assert [c["params"]["sort_type"] for c in _FakeClient.calls] == [
        "ByCreateTimeDesc",
        "ByCreateTimeDesc",
    ], "翻页期间排序必须一致（飞书不支持中途换）"


def test_has_more_without_token_does_not_leak_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """``has_more=true`` 但没给 token ⇒ 不编一个 token 出来（下游按 has_more 判就行）。"""
    sleep = _prime(monkeypatch, [_page([_msg("om_1")], has_more=True, page_token="")])
    page = asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert page.has_more is True and page.next_page_token == ""


# ── ③ 空话题 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("data", [{"items": [], "has_more": False}, {}, {"items": None}])
def test_empty_thread_returns_empty_page(monkeypatch: pytest.MonkeyPatch, data: dict) -> None:
    sleep = _prime(monkeypatch, [{"code": 0, "msg": "success", "data": data}])
    page = asyncio.run(_client(sleep).list_thread_messages("omt_empty"))
    assert page.messages == [] and len(page) == 0
    assert page.has_more is False and page.next_page_token == ""


# ── ④ 权限错误（含 230027 专项）─────────────────────────────────────────────


def test_230027_is_permission_error_with_group_msg_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    """230027 = 群历史缺 ``im:message.group_msg`` —— 分类 + 文案都要说对，且**不重试**."""
    sleep = _prime(
        monkeypatch,
        [{"code": 230027, "msg": "Lack of necessary permissions"}],
    )

    with pytest.raises(ThreadPermissionError) as exc:
        asyncio.run(_client(sleep).list_thread_messages("omt_1"))

    err = exc.value
    assert err.kind == ERROR_PERMISSION
    text = str(err)
    assert "230027" in text and "Lack of necessary permissions" in text
    assert "im:message.group_msg" in text, "群历史必须点名 group_msg，不能只说 readonly"
    assert "im:message:readonly" in text, "私聊口径也要说清，避免误开权限"
    assert len(_FakeClient.calls) == 1 and sleep.delays == [], "权限错误绝不重试"


@pytest.mark.parametrize("code", ["99991672", "99991668", 230013, 230002, 230006])
def test_other_permission_codes_are_classified(monkeypatch: pytest.MonkeyPatch, code: Any) -> None:
    sleep = _prime(monkeypatch, [{"code": code, "msg": "denied"}])
    with pytest.raises(ThreadPermissionError) as exc:
        asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert str(code) in str(exc.value) and len(_FakeClient.calls) == 1


# ── ⑤ 限流重试（指数退避，最多 2 次）────────────────────────────────────────


def test_rate_limit_retried_with_exponential_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(
        monkeypatch,
        [
            {"code": 99991400, "msg": "request trigger frequency limit"},
            _page([_msg("om_1")]),
        ],
    )
    page = asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert len(page) == 1
    assert len(_FakeClient.calls) == 2, "一次限流 ⇒ 重试一次"
    assert sleep.delays == [0.5], "首次重试等 0.5s"


def test_http_429_is_rate_limited_and_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(monkeypatch, [(429, {"msg": "too many requests"}), _page([_msg("om_1")])])
    page = asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert len(page) == 1 and len(_FakeClient.calls) == 2
    assert sleep.delays == [0.5]


def test_rate_limit_exhausts_after_two_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """最多重试 2 次（共 3 次尝试）后抛分类错误 —— 不无限重试."""
    sleep = _prime(
        monkeypatch,
        [{"code": 99991400, "msg": "limit"}] * 3,
    )
    with pytest.raises(ThreadRateLimitedError) as exc:
        asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert exc.value.kind == ERROR_RATE_LIMITED
    assert len(_FakeClient.calls) == 3
    assert sleep.delays == [0.5, 1.0], "指数退避：0.5s → 1.0s"


# ── ⑥ 超时 / 网络 ───────────────────────────────────────────────────────────


def test_timeout_is_retried_then_classified_as_network(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(
        monkeypatch,
        [
            httpx.ReadTimeout("slow 1"),
            httpx.ReadTimeout("slow 2"),
            httpx.ReadTimeout("slow 3"),
        ],
    )
    with pytest.raises(ThreadNetworkError) as exc:
        asyncio.run(_client(sleep).list_thread_messages("omt_1"))

    err = exc.value
    assert err.kind == ERROR_NETWORK and "超时" in str(err)
    assert len(_FakeClient.calls) == 3, "超时属可重试类：1 + 2 次重试"
    assert sleep.delays == [0.5, 1.0]
    assert err.attempts == 3


def test_timeout_then_success(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(monkeypatch, [httpx.ConnectTimeout("once"), _page([_msg("om_1")])])
    page = asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert len(page) == 1 and sleep.delays == [0.5]


def test_non_json_response_is_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """响应不是 JSON（例如反代 502 HTML）⇒ 网络类，重试耗尽后抛出."""
    sleep = _prime(monkeypatch, [(502, ValueError("bad gateway html"))] * 3)
    with pytest.raises(ThreadNetworkError) as exc:
        asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert exc.value.kind == ERROR_NETWORK and "HTTP 502" in str(exc.value)
    assert len(_FakeClient.calls) == 3 and sleep.delays == [0.5, 1.0]


def test_transport_error_is_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(monkeypatch, [httpx.ConnectError("refused")] * 3)
    with pytest.raises(ThreadNetworkError) as exc:
        asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert "refused" in str(exc.value) and exc.value.kind == ERROR_NETWORK
    assert len(_FakeClient.calls) == 3


# ── ⑦ 无效话题 ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize("code", [230073, 230110, 231203, 231204])
def test_invalid_thread_codes_are_not_retried(monkeypatch: pytest.MonkeyPatch, code: int) -> None:
    sleep = _prime(monkeypatch, [{"code": code, "msg": "thread not available"}])
    with pytest.raises(ThreadInvalidThreadError) as exc:
        asyncio.run(_client(sleep).list_thread_messages("omt_gone"))
    assert exc.value.kind == ERROR_INVALID_THREAD
    assert str(code) in str(exc.value)
    assert len(_FakeClient.calls) == 1 and sleep.delays == [], "无效话题重试无意义"


def test_empty_thread_id_fails_fast_without_http(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(monkeypatch, [])
    with pytest.raises(ThreadInvalidThreadError):
        asyncio.run(_client(sleep).list_thread_messages(""))
    assert _FakeClient.calls == []


# ── ⑧ 未归类 / 参数边界 ─────────────────────────────────────────────────────


def test_unknown_code_is_still_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    """未知业务码 ⇒ ``api_error``（带原始 code/msg），**不是**裸 RuntimeError."""
    sleep = _prime(monkeypatch, [{"code": 50001, "msg": "internal"}])
    with pytest.raises(ThreadApiError) as exc:
        asyncio.run(_client(sleep).list_thread_messages("omt_1"))
    assert exc.value.kind == ERROR_API
    assert exc.value.code == 50001 and "internal" in str(exc.value)


def test_classify_error_covers_all_four_kinds() -> None:
    """分类是纯函数：四类 + 兜底都必须落到 ``FeishuThreadError``。"""
    assert classify_error(230027, "").kind == ERROR_PERMISSION
    assert classify_error(99991400, "").kind == ERROR_RATE_LIMITED
    assert classify_error(230073, "").kind == ERROR_INVALID_THREAD
    assert classify_error(40404, "").kind == ERROR_API
    assert isinstance(classify_error(40404, ""), FeishuThreadError)


def test_token_failure_is_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    """取 token 失败 ⇒ ``api_error``（带原因），不假装「没有消息」."""

    async def _boom(app_id: str, app_secret: str) -> str:
        raise RuntimeError("auth 401")

    _prime(monkeypatch, [])
    monkeypatch.setattr(feishu_thread, "_fetch_tenant_token", _boom)
    with pytest.raises(ThreadApiError) as exc:
        asyncio.run(_client(_SleepRecorder()).list_thread_messages("omt_1"))
    assert "auth 401" in str(exc.value) and "tenant_access_token" in str(exc.value)


def test_missing_credentials_is_classified(monkeypatch: pytest.MonkeyPatch) -> None:
    from shepherd.feishu_credentials import CredentialError

    def _no_creds(profile: str | None = None) -> tuple[str, str]:
        raise CredentialError("未找到飞书凭据")

    _prime(monkeypatch, [])
    monkeypatch.setattr(feishu_thread, "resolve_feishu_credentials", _no_creds)
    client = FeishuThreadClient(base_url=BASE, sleep=_SleepRecorder())
    with pytest.raises(ThreadApiError) as exc:
        asyncio.run(client.list_thread_messages("omt_1"))
    assert "凭据" in str(exc.value)


def test_profile_is_passed_to_credential_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    """有 profile 时必须按它的前缀变量名解析，不能回落通用 ``FEISHU_APP_ID``。"""
    seen: dict[str, str | None] = {}

    def _creds(profile: str | None = None) -> tuple[str, str]:
        seen["profile"] = profile
        return ("cli_agent-a", "secret")

    monkeypatch.setattr(feishu_thread, "resolve_feishu_credentials", _creds)
    client = FeishuThreadClient(
        profile="agent-a", base_url=BASE, sleep=_SleepRecorder()
    )

    assert client._credentials() == ("cli_agent-a", "secret")
    assert seen["profile"] == "agent-a"


@pytest.mark.parametrize(("given", "expected"), [(999, 50), (0, 1), (7, 7), ("abc", 50)])
def test_page_size_is_clamped(
    monkeypatch: pytest.MonkeyPatch, given: Any, expected: int
) -> None:
    sleep = _prime(monkeypatch, [_page([])])
    asyncio.run(_client(sleep).list_thread_messages("omt_1", page_size=given))
    assert _FakeClient.calls[0]["params"]["page_size"] == expected


def test_bad_sort_is_rejected_before_http(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(monkeypatch, [])
    with pytest.raises(ValueError):
        asyncio.run(_client(sleep).list_thread_messages("omt_1", sort="Random"))
    assert _FakeClient.calls == []


def test_ascending_sort_is_passed_through(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(monkeypatch, [_page([])])
    asyncio.run(_client(sleep).list_thread_messages("omt_1", sort="ByCreateTimeAsc"))
    assert _FakeClient.calls[0]["params"]["sort_type"] == "ByCreateTimeAsc"


# ── ⑨ 模块级便捷入口（下游注入 fake client 的入口）──────────────────────────


def test_module_level_function_uses_injected_client(monkeypatch: pytest.MonkeyPatch) -> None:
    sleep = _prime(monkeypatch, [_page([_msg("om_9")])])
    page = asyncio.run(
        list_thread_messages("omt_1", page_size=10, client=_client(sleep))
    )
    assert page[0]["message_id"] == "om_9"
    assert _FakeClient.calls[0]["params"]["page_size"] == 10


# ── ⑩ 回归：230027 的提示集合（C0 指出的缺陷）──────────────────────────────


def test_adapter_230027_hint_names_group_msg(monkeypatch: pytest.MonkeyPatch) -> None:
    """``list_messages`` 遇 230027 必须提示缺 ``im:message.group_msg``（此前归因错）."""
    assert "230027" in feishu_adapter._PERMISSION_HINT_CODES, "230027 必须进提示集合"
    hint = feishu_adapter._permission_hint(230027)
    assert "im:message.group_msg" in hint and "im:message:readonly" in hint
    # 其它权限码保持原泛化文案（逐字不回归）
    assert "im:message:readonly" in feishu_adapter._permission_hint(99991672)
    assert feishu_adapter._permission_hint(12345) == ""

    async def _fake_token(app_id: str, app_secret: str) -> str:
        return "t"

    class _ListFakeClient(_FakeClient):
        async def get(self, url, params=None, headers=None):
            return _FakeResponse({"code": 230027, "msg": "Lack of necessary permissions"})

    monkeypatch.setattr(feishu_adapter, "_fetch_tenant_token", _fake_token)
    monkeypatch.setattr(feishu_adapter.httpx, "AsyncClient", _ListFakeClient)

    with pytest.raises(RuntimeError) as exc:
        asyncio.run(feishu_adapter.FeishuAdapter("cli_x", "secret").list_messages("oc_x"))
    text = str(exc.value)
    assert "230027" in text and "im:message.group_msg" in text
