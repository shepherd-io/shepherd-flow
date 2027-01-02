"""MCP 服务端（stdio）· 用最少的协议面把内核工具暴露给智能体。

跑法::

    SHEPHERD_MCP_AGENT=<牧笛 uid 或内核 uid> \\
    SHEPHERD_MCP_FLUTE_TOKEN=<牧笛令牌> \\
    python -m shepherd.mcp.server

协议：JSON-RPC 2.0，按行分隔（MCP stdio 传输）。已实现
``initialize`` / ``tools/list`` / ``tools/call`` / ``ping``；不实现资源、提示词与采样
—— 这一层只做「工具」，多一分都是面。
"""

from __future__ import annotations

import argparse
import json
import sys
import traceback

from shepherd.mcp.identity import IdentityError, resolve_session
from shepherd.mcp.kernel import KernelClient, ToolError
from shepherd.mcp.tools import call_tool, tool_specs

SERVER_NAME = "shepherd-kernel-mcp"
SERVER_VERSION = "0.10.0"
DEFAULT_PROTOCOL = "2025-06-18"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")


def _ok(msg_id, result):
    return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def _err(msg_id, code: int, message: str, data=None):
    error = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": msg_id, "error": error}


def _text(payload) -> str:
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, ensure_ascii=False, indent=2)


def handle(message: dict, client: KernelClient | None) -> dict | None:
    """处理一条 JSON-RPC 消息；通知（无 id）返回 None。"""
    method = message.get("method", "")
    msg_id = message.get("id")

    if method == "initialize":
        asked = (message.get("params") or {}).get("protocolVersion")
        version = asked if asked in SUPPORTED_PROTOCOLS else DEFAULT_PROTOCOL
        return _ok(msg_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })

    if method in ("notifications/initialized", "notifications/cancelled"):
        return None

    if method == "ping":
        return _ok(msg_id, {})

    if method == "tools/list":
        return _ok(msg_id, {"tools": tool_specs()})

    if method == "tools/call":
        params = message.get("params") or {}
        name = params.get("name", "")
        args = params.get("arguments") or {}
        if client is None:
            return _ok(msg_id, {
                "content": [{"type": "text", "text": "身份未就绪：服务端没有可用会话"}],
                "isError": True,
            })
        try:
            result = call_tool(client, name, args)
        except ToolError as exc:
            return _ok(msg_id, {
                "content": [{"type": "text", "text": _text({"error": exc.as_dict()})}],
                "isError": True,
            })
        except Exception as exc:  # noqa: BLE001 - 工具内部异常不该炸掉整个会话
            return _ok(msg_id, {
                "content": [{"type": "text", "text": _text({"error": {"kind": "internal",
                                                                   "message": str(exc)}})}],
                "isError": True,
            })
        return _ok(msg_id, {
            "content": [{"type": "text", "text": _text(result)}],
            "isError": False,
        })

    if msg_id is None:
        return None
    return _err(msg_id, -32601, f"Method not found: {method}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shepherd-mcp", description="牧羊人内核 MCP 服务")
    parser.add_argument("--agent", default="", help="内核 uid 或牧笛 uid / handle")
    parser.add_argument("--flute-token", default="", help="牧笛令牌（校验身份用）")
    parser.add_argument("--api-url", default="", help="内核 API 地址（默认 127.0.0.1:8767）")
    parser.add_argument("--ttl", type=int, default=3600, help="代铸凭据的有效秒数")
    parser.add_argument("--self-check", action="store_true", help="只解析身份并打印，不进入 MCP 循环")
    args = parser.parse_args(argv)

    try:
        session = resolve_session(
            args.agent, flute_token=args.flute_token, api_url=args.api_url, token_ttl=args.ttl
        )
    except IdentityError as exc:
        print(f"[shepherd-mcp] 身份解析失败：{exc}", file=sys.stderr)
        return 2

    client = KernelClient(session)
    if args.self_check:
        print(json.dumps({
            "kernel_uid": session.uid, "handle": session.handle,
            "flute_uid": session.flute_uid, "api_url": session.api_url,
        }, ensure_ascii=False))
        return 0

    print(f"[shepherd-mcp] serving as {session.uid} → {session.api_url}", file=sys.stderr)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            print(json.dumps(_err(None, -32700, "Parse error")), flush=True)
            continue
        try:
            reply = handle(message, client)
        except Exception:  # noqa: BLE001 - 单条消息处理失败不终止服务
            traceback.print_exc(file=sys.stderr)
            reply = _err(message.get("id"), -32603, "Internal error")
        if reply is not None:
            print(json.dumps(reply, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
