"""牧笛出站通道 · Flute delivery transport —— 归**插件**所有的通道实现。

范围
----
本文件是 ``flute`` 平台插件的出站通道：``DeliveryEngine``（唯一出口）按注册表
取到它，然后再投递。插件只提供**通道**，不提供任何「直发句柄」——出站必须经由
投递层（见 ``docs/design/scheduling.md`` §十 10.2 / ``docs/design/gateway.md``）。

🔴 对外接口签名**逐字不变**（``platform`` / ``supports_rich`` / ``send_text`` /
``send_rich``）：本次只换位置，不改语义（搬迁 = 换位置，不换行为）。
迁移前的落点：``src/shepherd/gateway/delivery_channels.py``。
"""

from __future__ import annotations

from typing import Any


def _rejection_excerpt(resp: Any, *, limit: int = 300) -> str:
    """非 2xx 响应里的「拒绝原文」摘要 · Readable rejection reason from a failed response.

    牧笛的拒绝信封形如 ``{"error":…, "reason":"…", "code":…}`` —— 其中 ``reason``
    就是那句**给发送方模型看的话**（docs/protocol.md §6.3「拒绝时必须给出可读原因」）。
    优先取 ``reason`` / ``error`` / ``message`` / ``msg``；取不到结构化字段时回落
    **原始响应体**；再空则回落 ``<empty body>``（绝不退化成只有状态码）。

    为什么要这一步：``httpx`` 的 ``resp.raise_for_status()`` 抛出的异常串里**
    只有** ``Client error '400 Bad Request' for url …`` —— 拒绝原因被丢掉，agent /
    运维**看不出「我违反了哪一条」**（2026-10-01 17:36:56 实测日志）。
    """
    raw = str(getattr(resp, "text", "") or "").strip()
    detail = raw
    try:
        payload = resp.json()
    except Exception:  # noqa: BLE001 - 非 JSON 响应体
        payload = None
    if isinstance(payload, dict):
        for key in ("reason", "error", "message", "msg"):
            value = payload.get(key)
            if value:
                detail = str(value)
                break
    if not detail:
        return "<empty body>"
    return " ".join(detail.split())[:limit]


class FluteTransport:
    """牧笛通道：A2A 消息只支持文本形态（富形态能力不足 → 降级并留痕）。"""

    platform = "flute"
    supports_rich = False
    #: 牧笛是 A2A 投递，没有送达回执 ⇒ 上限 = provider_accepted（#122）
    supports_receipt = False

    def __init__(self, endpoint: str | None = None):
        # 端点解析**只有一处**（``identity.flute_api_base``）：显式参数 → env
        # （``SHEPHERD_FLUTE_ENDPOINT``）→ ``deployment.flute.endpoint`` → 默认值，
        # 且统一归一成 ``…/api/v1``。此前本类只看 env ＋ 写死 localhost 默认
        # ⇒ 「牧笛不在本机」的部署出站永远打回 localhost（#60）。
        # 🔴 延迟导入：只在本类实例化时取，模块导入期不读配置。
        from shepherd import identity as _identity

        self.endpoint = endpoint or _identity.flute_api_base()

    async def send_rich(self, ident: str, form: Any = None) -> dict[str, Any]:  # pragma: no cover
        raise NotImplementedError("flute 无富形态 · no rich form on flute")

    async def send_text(self, ident: str, text: str) -> dict[str, Any]:
        import httpx

        from shepherd import identity as _identity

        # 出站身份 / 凭据的**唯一出口**（真源 §七.1 / §七.2）：
        #   · sender = uid（已注册）或存量回落 ``shepherd:<profile>``
        #   · 有 agent_key 才带 ``Authorization: Bearer`` —— 无 key 的存量部署
        #     保持原行为（服务端只在本机回环放行无凭据路径）
        sender = _identity.agent_id()
        headers = _identity.auth_headers()
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                f"{self.endpoint}/messages/to",
                json={"sender": sender, "target": ident, "content": text, "msg_type": "chat"},
                headers=headers,
            )
            # ⚠️ 不要用 resp.raise_for_status()：非 2xx 时 httpx 的异常串里**只有**
            #    "Client error '400 Bad Request' for url …"，牧笛返回的**拒绝原文**全被丢掉
            #    ⇒ agent / 运维看不出「我违反了哪一条」（出站拒绝原文可见性）。
            #    这里把**响应体原文**（优先拒绝信封的 reason）带进异常串 —— 上层
            #    ``ChannelDelivery.deliver`` 会把它记进 ``result.error`` 与 warning 日志。
            #    注意：status_code 必须是**真的 int** 才判定（httpx.Response 恒为 int）；
            #    非 int（测试替身 / 非 httpx 响应对象）表示「判不出状态码」，按旧行为
            #    继续走 ``resp.json()``，不做任何新的失败判定（旧 ``raise_for_status()``
            #    对这些对象同样是 no-op）。
            status = getattr(resp, "status_code", None)
            if isinstance(status, int) and status >= 400:
                raise RuntimeError(
                    f"牧笛投递被拒 · flute rejected: HTTP {status}: {_rejection_excerpt(resp)}"
                )
            return resp.json()
