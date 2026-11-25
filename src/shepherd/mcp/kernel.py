"""内核 API 的最小 HTTP 客户端（只为标准库；MCP 不该把依赖带进来）。"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any


class ToolError(RuntimeError):
    """可回给模型的失败：带语义分类，而不是裸 HTTP 状态码。"""

    def __init__(self, kind: str, message: str, *, status: int = 0, detail: Any = None):
        super().__init__(message)
        self.kind = kind            # denied | conflict | invalid | not_found | unavailable | internal
        self.message = message
        self.status = status
        self.detail = detail

    def as_dict(self) -> dict:
        out = {"kind": self.kind, "message": self.message}
        if self.status:
            out["status"] = self.status
        if self.detail is not None:
            out["detail"] = self.detail
        return out


def _classify(status: int, code: str, message: str) -> str:
    if status in (401, 403):
        return "denied"
    if status == 404:
        return "not_found"
    if status == 409 or code in ("version_conflict", "claim_held", "already_exists"):
        return "conflict"
    if status == 400 or status == 422:
        return "invalid"
    if status == 429 or status >= 500:
        return "unavailable"
    return "internal"


class KernelClient:
    """按智能体身份调用内核；令牌由 :class:`Session` 提供并在临期时续铸。"""

    def __init__(self, session: Any, timeout: float = 20.0):
        self.session = session
        self.timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        *,
        if_match: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict:
        url = f"{self.session.api_url}{path}"
        data = None
        headers = {
            "Authorization": f"Bearer {self.session.fresh_token()}",
            "Accept": "application/json",
        }
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode()
            headers["Content-Type"] = "application/json"
        if if_match:
            headers["If-Match"] = if_match if if_match.startswith('"') else f'"{if_match}"'
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode() or "{}"
                return json.loads(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode(errors="replace")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = {"raw": raw[:500]}
            # 内核的错误信封是**扁平**的 {code, message, request_id, retryable, details}；
            # 也兼容 {"error": {...}} 这种包裹形态。
            err = None
            if isinstance(payload, dict):
                err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
            code = str((err or {}).get("code", "")) if isinstance(err, dict) else ""
            message = str((err or {}).get("message", raw[:300])) if isinstance(err, dict) else raw[:300]
            raise ToolError(
                _classify(exc.code, code, message),
                message or f"HTTP {exc.code}",
                status=exc.code,
                detail=payload,
            ) from exc
        except urllib.error.URLError as exc:
            raise ToolError("unavailable", f"内核不可达：{exc.reason}") from exc

    # ── 读 ───────────────────────────────────────────────────────────
    def get(self, path: str) -> dict:
        return self._request("GET", path)

    # ── 写 ───────────────────────────────────────────────────────────
    def post(self, path: str, body: dict | None = None, **kw) -> dict:
        return self._request("POST", path, body, **kw)

    def delete(self, path: str, body: dict | None = None, **kw) -> dict:
        return self._request("DELETE", path, body, **kw)
