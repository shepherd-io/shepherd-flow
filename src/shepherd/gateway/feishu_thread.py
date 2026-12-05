"""话题历史消息客户端 · Feishu **thread** history client — 分页 / 错误分类 / 重试.

为什么单独一个模块
    群聊历史走 ``container_id_type=chat``，**普通对话群里的一个话题只返回根消息**；
    要拿话题回复的全部消息，必须换容器：``container_id_type=thread`` +
    ``container_id=omt_…``（飞书「获取会话历史消息」官方口径）。这条口径、错误分类
    与重试策略值得写一份、测一份 —— 复制到调用方就是「三处各写一遍、各自漂移」。

三条与官方文档对齐的硬口径（都在本文件内实现）
    1. **不做时间过滤** —— ``thread`` 容器**不支持** ``start_time`` / ``end_time``
       （传了也不会生效，容易被当成「过滤没命中」误判）。本模块的函数签名里根本没有
       这两个参数，调用方连传错的机会都没有。
    2. **分页只翻一页** —— ``page_token`` 是入参、``has_more`` / ``next_page_token``
       是出参；要全量就由调用方循环（topic 增量同步就是「命中即停」，不能由客户端
       替它拉满）。
    3. **单页上限 50** —— ``page_size`` 夹到 1..50（越界飞书侧会拒绝/夹住，静默夹在
       客户端一处，调用方看到的就是实际取值）。

错误分类（调用方永远拿到 :class:`FeishuThreadError` 的子类，``kind`` 可直接判）
    ================  ==================  ========  ==========================
    kind              异常                可重试    典型原因
    ================  ==================  ========  ==========================
    ``permission``    ThreadPermissionError 否      缺 scope / 机器人不在群内
    ``rate_limited``  ThreadRateLimitedError 是      99991400、HTTP 429
    ``invalid_thread`` ThreadInvalidThreadError 否  thread 不可见 / 已删除 / 类型不支持
    ``network``       ThreadNetworkError  是        超时、连接失败、响应不是 JSON
    ``api_error``     ThreadApiError      否        其它非 0 业务码、取 token 失败
    ================  ==================  ========  ==========================

    重试只对**可重试**类生效：默认最多 **2 次**重试（共 3 次尝试），指数退避
    ``base, 2*base``（``retry_base_delay=0.5s`` ⇒ 0.5s / 1.0s）。权限错误**绝不**
    重试 —— 重试只会把「该去开权限」变成「怎么还是不行」。

    🔴 ``230027``（``Lack of necessary permissions``）是**群历史**那条的实测错误码：
    私聊 ``im:message:readonly`` 够用，**群聊另需 ``im:message.group_msg``**。提示
    文案在权限集合里专列一条，不混进「多半是没有 readonly」的泛化提示。

只读
    本模块只调 ``GET /open-apis/im/v1/messages``，**没有任何写副作用**。

Design: docs/design/feishu-thread-history.md
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx

from shepherd.feishu import resolve_feishu_base
from shepherd.feishu_credentials import CredentialError, resolve_feishu_credentials

from .feishu_adapter import (
    _PERMISSION_HINT_CODES,
    _fetch_tenant_token,
    _normalize_message,
)

logger = logging.getLogger(__name__)

# ── 常量：容器 / 排序 / 分页 ────────────────────────────────────────────────

#: 飞书容器类型：话题（``container_id = thread_id``）。
CONTAINER_TYPE_THREAD = "thread"

#: 消息排序方式（与飞书 ``sort_type`` 逐字一致）。
SORT_BY_CREATE_TIME_DESC = "ByCreateTimeDesc"
SORT_BY_CREATE_TIME_ASC = "ByCreateTimeAsc"
SORT_TYPES = (SORT_BY_CREATE_TIME_DESC, SORT_BY_CREATE_TIME_ASC)

#: 单页条数：默认 50 = 飞书上限（话题回填一次要尽量装满）。
DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 50

#: 默认重试次数（= 额外尝试次数，共 ``max_retries + 1`` 次）。
DEFAULT_MAX_RETRIES = 2

#: 指数退避基数（秒）：第 1 次重试等 ``base``，第 2 次等 ``2*base``。
DEFAULT_RETRY_BASE_DELAY = 0.5

#: 请求默认超时（秒）—— 只覆盖单次 HTTP 请求，不含退避等待。
DEFAULT_TIMEOUT = 10.0

# ── 错误分类 ────────────────────────────────────────────────────────────────

ERROR_PERMISSION = "permission"
ERROR_RATE_LIMITED = "rate_limited"
ERROR_INVALID_THREAD = "invalid_thread"
ERROR_NETWORK = "network"
ERROR_API = "api_error"

#: 限流：``99991400`` = 请求触发限频；``230020`` = 操作太频繁（同源现象）。
_RATE_LIMIT_CODES = frozenset({"99991400", "230020"})

#: 话题无效 / 不可见 / 消息已删 / 容器类型不支持（重试无意义）。
_INVALID_THREAD_CODES = frozenset({"230073", "230110", "231203", "231204"})

#: 权限类 —— 与 ``feishu_adapter`` 的提示集合**同一份**（含 ``230027``），
#: 不另抄一套：两处口径漂移的后果是「一个模块说有权限、另一个说没有」。
_PERMISSION_CODES = frozenset(_PERMISSION_HINT_CODES)

_HINT_PERMISSION = (
    "（权限不足：私聊需要 im:message:readonly；"
    "群聊另需 im:message.group_msg，且机器人须在该群/话题内）"
)
_HINT_INVALID_THREAD = (
    "（话题无效或不可见：确认 thread_id 是 omt_… 且机器人已在群内；"
    "群关闭「新成员可查看历史消息」时，入群前创建的话题需被动订阅才可见）"
)
_HINT_RATE_LIMITED = "（飞书限流：已按指数退避重试，仍失败）"


class FeishuThreadError(Exception):
    """话题历史调用的**分类错误基类** · Base class for classified thread errors.

    调用方只需 ``except FeishuThreadError as exc`` 再按 :attr:`kind` 分派 ——
    裸 ``RuntimeError`` / ``httpx`` 异常不会漏出本模块。

    Attributes:
        kind: 见模块头「错误分类」（``permission`` / ``rate_limited`` /
            ``invalid_thread`` / ``network`` / ``api_error``）。
        code: 飞书原始错误码（网络类为 ``None``）。
        msg: 飞书原始错误描述（网络类为异常摘要）。
        thread_id: 本次请求的话题 id（排障用；**不含凭据**）。
        retryable: 该错误是否属于「重试有意义」的一类。
    """

    kind = ERROR_API
    retryable = False

    def __init__(
        self,
        message: str,
        *,
        code: Any = None,
        msg: str = "",
        thread_id: str = "",
        attempts: int = 1,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.msg = msg
        self.thread_id = thread_id
        self.attempts = attempts


class ThreadPermissionError(FeishuThreadError):
    """权限 / 可见性不足（缺 scope、机器人不在会话内）——**不重试**。"""

    kind = ERROR_PERMISSION


class ThreadRateLimitedError(FeishuThreadError):
    """限流（``99991400`` / HTTP 429）——重试耗尽后抛出。"""

    kind = ERROR_RATE_LIMITED
    retryable = True


class ThreadInvalidThreadError(FeishuThreadError):
    """话题无效 / 不可见 / 已删除 / 容器类型不支持 ——**不重试**。"""

    kind = ERROR_INVALID_THREAD


class ThreadNetworkError(FeishuThreadError):
    """网络层失败：超时、连接中断、响应不是 JSON —— 可重试。"""

    kind = ERROR_NETWORK
    retryable = True


class ThreadApiError(FeishuThreadError):
    """未归类的非 0 业务码 / 取 token 失败 —— 已分类，调用方仍可按 kind 处理。"""

    kind = ERROR_API


def classify_error(
    code: Any, msg: str, *, thread_id: str = "", attempts: int = 1
) -> FeishuThreadError:
    """飞书业务错误码 ⇒ 分类异常（**纯函数**，便于单独校验分类口径）.

    未知码不会逃出分类：一律落到 :class:`ThreadApiError`（``kind='api_error'``），
    并原样带上 ``code`` / ``msg`` —— 静默或抛出未分类异常都会让排障失去第一手证据。
    """
    code_str = str(code)
    if code_str in _RATE_LIMIT_CODES:
        return ThreadRateLimitedError(
            f"飞书限流 code={code} msg={msg}{_HINT_RATE_LIMITED}",
            code=code,
            msg=msg,
            thread_id=thread_id,
            attempts=attempts,
        )
    if code_str in _INVALID_THREAD_CODES:
        return ThreadInvalidThreadError(
            f"飞书返回 code={code} msg={msg}{_HINT_INVALID_THREAD}",
            code=code,
            msg=msg,
            thread_id=thread_id,
        )
    if code_str in _PERMISSION_CODES:
        return ThreadPermissionError(
            f"飞书返回 code={code} msg={msg}{_HINT_PERMISSION}",
            code=code,
            msg=msg,
            thread_id=thread_id,
        )
    return ThreadApiError(
        f"飞书返回未归类错误 code={code} msg={msg}（thread_id={thread_id or '空'}）",
        code=code,
        msg=msg,
        thread_id=thread_id,
    )


# ── 单页结果 / 消息归一化 ────────────────────────────────────────────────────


@dataclass(frozen=True)
class ThreadMessagePage:
    """一页话题消息 · One page of thread history (asc/desc 由请求的 ``sort`` 决定).

    ``messages`` 里每条是**只读归一化视图**（至少含 ``message_id`` / ``root_id`` /
    ``thread_id`` / ``sender`` / ``create_time`` / ``body`` / ``deleted``）。
    本对象支持 ``len()`` / 迭代 / 下标，调用方可以当列表用；要继续翻页读
    :attr:`next_page_token`。
    """

    messages: list[dict[str, Any]] = field(default_factory=list)
    has_more: bool = False
    next_page_token: str = ""
    requested_page_token: str = ""

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self.messages)

    def __len__(self) -> int:
        return len(self.messages)

    def __getitem__(self, index: int) -> dict[str, Any]:
        return self.messages[index]

    def as_list(self) -> list[dict[str, Any]]:
        """裸列表副本（需要 list 语义的调用方用；**不共享内部引用**）。"""
        return list(self.messages)


def normalize_thread_message(item: dict[str, Any]) -> dict[str, Any]:
    """飞书话题消息对象 ⇒ 归一化只读视图（复用适配器的归一化口径）.

    在 ``feishu_adapter._normalize_message`` 的字段之上补齐两处下游要用的形态：

    - ``sender``：``{id, id_type, sender_type, name}`` —— 姓名优先用接口返回值
      （飞书一般**不**回姓名，下游退到 ``chat_members_cache``）；
    - ``body``：``{"content": <原始 content JSON 字符串>}`` —— 解析交给调用方
      （``text`` 已经是按 ``msg_type`` 提取好的纯文本）。
    """
    view = _normalize_message(item)
    sender = item.get("sender") or {}
    body = item.get("body") or {}
    view["sender"] = {
        "id": str(sender.get("id") or view.get("sender_id") or ""),
        "id_type": str(sender.get("id_type") or ""),
        "sender_type": str(sender.get("sender_type") or view.get("sender_type") or ""),
        "name": str(sender.get("name") or ""),
    }
    view["body"] = {"content": str(body.get("content") or "")}
    view["chat_id"] = str(item.get("chat_id") or "")
    return view


def _clamp_page_size(page_size: Any) -> int:
    """``page_size`` 夹到 1..50（非数字 ⇒ 默认值，不抛）。"""
    try:
        value = int(page_size)
    except (TypeError, ValueError):
        return DEFAULT_PAGE_SIZE
    return max(1, min(value, MAX_PAGE_SIZE))


# ── 客户端 ──────────────────────────────────────────────────────────────────


@dataclass
class FeishuThreadClient:
    """话题历史只读客户端 · Read-only thread-history client.

    ``app_id`` / ``app_secret`` 为空时按框架统一口径解析凭据
    （``feishu_credentials.resolve_feishu_credentials``：env → per-profile JSON →
    全局 JSON）；``profile`` 给定时按该 Profile 声明的环境变量名解析（例如
    ``TUNAN_FEISHU_APP_ID``），**不要**让它回落到通用 ``FEISHU_APP_ID`` ——
    一台机器跑多个 App 时通用名会串号。``base_url`` 为空时用
    ``resolve_feishu_base()``（支持 Lark 国际版）。

    ``sleep`` 可注入（默认 ``asyncio.sleep``）—— 测试据此**零等待**校验退避次序。
    """

    app_id: str = ""
    app_secret: str = ""
    profile: str = ""
    base_url: str = ""
    timeout: float = DEFAULT_TIMEOUT
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_base_delay: float = DEFAULT_RETRY_BASE_DELAY
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep

    def __post_init__(self) -> None:
        if not self.base_url:
            self.base_url = resolve_feishu_base()
        self.base_url = self.base_url.rstrip("/")
        self.timeout = float(self.timeout)
        self.max_retries = max(0, int(self.max_retries))
        self.retry_base_delay = max(0.0, float(self.retry_base_delay))

    # -- 凭据 / token -------------------------------------------------------

    def _credentials(self) -> tuple[str, str]:
        if self.app_id and self.app_secret:
            return self.app_id, self.app_secret
        try:
            return resolve_feishu_credentials(self.profile or None)
        except CredentialError as exc:
            raise ThreadApiError(f"飞书凭据不可用：{exc}") from exc

    async def _token(self, thread_id: str) -> str:
        app_id, app_secret = self._credentials()
        try:
            token = await _fetch_tenant_token(app_id, app_secret)
        except Exception as exc:  # 取 token 失败也要分类，不漏裸异常
            raise ThreadApiError(
                f"取 tenant_access_token 失败（{type(exc).__name__}: {exc}）"
                f"（thread_id={thread_id}）",
                thread_id=thread_id,
            ) from exc
        if not token:
            raise ThreadApiError(
                "取 tenant_access_token 失败（返回空 token；检查 app_id / app_secret）",
                thread_id=thread_id,
            )
        return token

    # -- 单次请求 -----------------------------------------------------------

    def _params(self, thread_id: str, page_size: int, sort: str, page_token: str) -> dict[str, Any]:
        """查询参数 —— **只有**官方支持的键（thread 容器无 ``start_time``/``end_time``）。"""
        params: dict[str, Any] = {
            "container_id_type": CONTAINER_TYPE_THREAD,
            "container_id": thread_id,
            "sort_type": sort,
            "page_size": page_size,
        }
        if page_token:
            params["page_token"] = page_token
        return params

    async def _request_once(
        self, params: dict[str, Any], *, thread_id: str
    ) -> dict[str, Any]:
        """一次 HTTP GET ⇒ 飞书响应 JSON（业务错误已分类抛出，网络错误已分类抛出）。"""
        token = await self._token(thread_id)
        url = f"{self.base_url}/im/v1/messages"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        try:
            async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout)) as client:
                resp = await client.get(url, params=params, headers=headers)
        except httpx.TimeoutException as exc:
            raise ThreadNetworkError(
                f"请求话题历史超时（{self.timeout:g}s，thread_id={thread_id}）："
                f"{type(exc).__name__}",
                msg=str(exc),
                thread_id=thread_id,
            ) from exc
        except httpx.HTTPError as exc:
            raise ThreadNetworkError(
                f"请求话题历史失败（thread_id={thread_id}）：{type(exc).__name__}: {exc}",
                msg=str(exc),
                thread_id=thread_id,
            ) from exc

        # HTTP 429 = 限流（响应体不一定是可解析的 JSON，先看状态码）
        if resp.status_code == 429:
            raise ThreadRateLimitedError(
                f"飞书限流 HTTP 429（thread_id={thread_id}）{_HINT_RATE_LIMITED}",
                code=429,
                msg="HTTP 429",
                thread_id=thread_id,
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise ThreadNetworkError(
                f"话题历史响应不是 JSON（HTTP {resp.status_code}，thread_id={thread_id}）",
                msg=f"HTTP {resp.status_code}",
                thread_id=thread_id,
            ) from exc
        if not isinstance(data, dict):
            raise ThreadNetworkError(
                f"话题历史响应结构异常（thread_id={thread_id}）",
                msg=str(type(data).__name__),
                thread_id=thread_id,
            )

        code = data.get("code")
        if code in (0, "0"):
            return data
        raise classify_error(
            code, str(data.get("msg") or ""), thread_id=thread_id
        )

    async def _request_with_retry(
        self, params: dict[str, Any], *, thread_id: str
    ) -> dict[str, Any]:
        """带指数退避的执行：只重试 ``retryable`` 的错误，最多 ``max_retries`` 次. """
        total = self.max_retries + 1
        last: FeishuThreadError | None = None
        for attempt in range(1, total + 1):
            if attempt > 1:
                delay = self.retry_base_delay * (2 ** (attempt - 2))
                logger.warning(
                    "话题历史重试 %d/%d（%.2fs 后，thread_id=%s，原因：%s）",
                    attempt - 1,
                    self.max_retries,
                    delay,
                    thread_id,
                    last,
                )
                await self.sleep(delay)
            try:
                return await self._request_once(params, thread_id=thread_id)
            except FeishuThreadError as exc:
                if not exc.retryable:
                    raise
                exc.attempts = attempt
                last = exc
        assert last is not None  # 循环至少跑一次；防御性断言，不代表业务分支
        raise last

    # -- 公开 API -----------------------------------------------------------

    async def list_chat_members(
        self, chat_id: str, *, page_size: int = 50, max_pages: int = 3
    ) -> list[dict[str, str]]:
        """群成员 ``[{open_id, name}]`` —— 只用来给消息补发言人姓名.

        失败与话题历史同分类（``FeishuThreadError``）；调用方按「缓存刷新失败」
        处理，不影响主同步。分页最多 ``max_pages`` 页（默认 3 × 50）。
        """
        cid = str(chat_id or "").strip()
        if not cid:
            return []
        token = await self._token(cid)
        url = f"{self.base_url}/im/v1/chats/{cid}/members"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json; charset=utf-8",
        }
        out: list[dict[str, str]] = []
        page_token = ""
        for _ in range(max(1, int(max_pages))):
            params: dict[str, Any] = {
                "member_id_type": "open_id",
                "page_size": max(1, min(50, int(page_size))),
            }
            if page_token:
                params["page_token"] = page_token
            try:
                async with httpx.AsyncClient(timeout=httpx.Timeout(self.timeout)) as client:
                    resp = await client.get(url, params=params, headers=headers)
            except httpx.HTTPError as exc:
                raise ThreadNetworkError(
                    f"请求群成员失败（chat_id={cid}）：{type(exc).__name__}: {exc}",
                    msg=str(exc),
                    thread_id=cid,
                ) from exc
            if resp.status_code == 429:
                raise ThreadRateLimitedError(
                    f"飞书限流 HTTP 429（chat_id={cid}）{_HINT_RATE_LIMITED}",
                    code=429,
                    msg="HTTP 429",
                    thread_id=cid,
                )
            try:
                data = resp.json()
            except ValueError as exc:
                raise ThreadNetworkError(
                    f"群成员响应不是 JSON（HTTP {resp.status_code}）",
                    msg=f"HTTP {resp.status_code}",
                    thread_id=cid,
                ) from exc
            if not isinstance(data, dict):
                raise ThreadNetworkError("群成员响应结构异常", thread_id=cid)
            if data.get("code") not in (0, "0"):
                raise classify_error(
                    data.get("code"), str(data.get("msg") or ""), thread_id=cid
                )
            payload = data.get("data") or {}
            for item in payload.get("items") or []:
                if not isinstance(item, dict):
                    continue
                open_id = str(item.get("member_id") or "").strip()
                name = str(item.get("name") or "").strip()
                if open_id:
                    out.append({"open_id": open_id, "name": name})
            page_token = str(payload.get("page_token") or "")
            if not payload.get("has_more") or not page_token:
                break
        return out

    async def list_thread_messages(
        self,
        thread_id: str,
        page_size: int = DEFAULT_PAGE_SIZE,
        sort: str = SORT_BY_CREATE_TIME_DESC,
        page_token: str | None = None,
    ) -> ThreadMessagePage:
        """拉**一页**话题历史 · Fetch one page of thread history.

        Args:
            thread_id: 话题 id（飞书 ``omt_…``；空 ⇒ :class:`ThreadInvalidThreadError`）。
            page_size: 每页条数，夹到 1..50（默认 50）。
            sort: ``ByCreateTimeDesc``（默认，新 → 旧）/ ``ByCreateTimeAsc``。
                ``page_token`` 翻页期间必须与首页一致（飞书不支持中途换排序）。
            page_token: 上一页的 ``next_page_token``；首页给 ``None``。

        Returns:
            :class:`ThreadMessagePage`（空话题 ⇒ 空 ``messages`` + ``has_more=False``）。

        Raises:
            FeishuThreadError: 及其子类 —— **不会**漏出未分类异常。
            ValueError: ``sort`` 非法（编程错误，不是接口错误）。
        """
        if sort not in SORT_TYPES:
            raise ValueError(
                f"sort 非法：{sort!r}（只支持 {' / '.join(SORT_TYPES)}）"
            )
        if not thread_id:
            raise ThreadInvalidThreadError(
                "thread_id 为空（话题历史必须给出 omt_… 话题 id）",
                thread_id="",
            )

        size = _clamp_page_size(page_size)
        requested = str(page_token or "")
        params = self._params(thread_id, size, sort, requested)
        data = await self._request_with_retry(params, thread_id=thread_id)

        body = data.get("data") or {}
        if not isinstance(body, dict):
            body = {}
        items = body.get("items") or []
        messages = [
            normalize_thread_message(item)
            for item in items
            if isinstance(item, dict)
        ]
        next_token = str(body.get("page_token") or "")
        has_more = bool(body.get("has_more"))
        return ThreadMessagePage(
            messages=messages,
            has_more=has_more,
            next_page_token=next_token if has_more else "",
            requested_page_token=requested,
        )


# ── 便捷函数（模块级）──────────────────────────────────────────────────────


async def list_thread_messages(
    thread_id: str,
    page_size: int = DEFAULT_PAGE_SIZE,
    sort: str = SORT_BY_CREATE_TIME_DESC,
    page_token: str | None = None,
    *,
    client: FeishuThreadClient | None = None,
    app_id: str | None = None,
    app_secret: str | None = None,
) -> ThreadMessagePage:
    """拉一页话题历史（无状态便捷入口）· One-page thread history convenience entry.

    生产调用方通常**复用** :class:`FeishuThreadClient`（要连续翻页）；脚本 / 一次性
    排障用本函数即可。``client`` 给了就完全按它走（测试注入 fake 的入口）。
    """
    if client is None:
        client = FeishuThreadClient(
            app_id=str(app_id or ""),
            app_secret=str(app_secret or ""),
        )
    return await client.list_thread_messages(
        thread_id, page_size=page_size, sort=sort, page_token=page_token
    )
