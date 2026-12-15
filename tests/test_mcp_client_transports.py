"""MCP 客户端层端到端测试（真 stdio 子进程 + 真 Streamable HTTP，全走 localhost）.

只验证**传输层真的通了**：discovery → 工具调用 → 超时/错误翻译 → 空闲关闭清子进程
→ shutdown 无孤儿。状态机 / 缓存 / 租约语义在 ``tests/test_mcp_client.py``（fake client）。

不打外网：stdio 用仓库内的 JSON-RPC 桩脚本（写在 ``tmp_path``），HTTP 用 SDK 的
``MCPServer`` 起一个 ``127.0.0.1`` 的临时端口，测试结束即 terminate。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from shepherd.mcp.client import MCPManager
from shepherd.mcp.errors import MCPTimeoutError, MCPToolError

pytestmark = pytest.mark.skipif(
    not __import__("importlib").util.find_spec("mcp"),
    reason="需要 MCP SDK（mcp==2.0.0 是核心依赖；缺它就跳过传输层端到端）",
)

# ── stdio 桩 server（JSON-RPC over stdin/stdout，零第三方依赖）· Stub server ──

STDIO_STUB = r'''
import json
import os
import sys
import time

RECORD = os.environ.get("STUB_RECORD")


def record(payload):
    if not RECORD:
        return
    with open(RECORD, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload) + "\n")


record({"event": "start", "pid": os.getpid(), "env": sorted(os.environ)})

TOOLS = [
    {
        "name": "echo",
        "description": "Echo text back.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "slow",
        "description": "Sleep then answer.",
        "inputSchema": {
            "type": "object",
            "properties": {"seconds": {"type": "number"}},
            "required": ["seconds"],
        },
    },
    {
        "name": "fail",
        "description": "Return an isError result.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def handle(msg):
    method = msg.get("method", "")
    msg_id = msg.get("id")
    params = msg.get("params") or {}
    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": params.get("protocolVersion"),
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "stub-stdio", "version": "1.0.0"},
            },
        }
    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}
    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        record({"event": "call", "name": name, "args": args})
        if name == "echo":
            text = "echo:" + str(args.get("text", ""))
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": text}], "isError": False},
            }
        if name == "slow":
            time.sleep(float(args.get("seconds", 1)))
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {"content": [{"type": "text", "text": "slow done"}], "isError": False},
            }
        if name == "fail":
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "result": {
                    "content": [{"type": "text", "text": "tool failed: bad input"}],
                    "isError": True,
                },
            }
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "error": {"code": -32602, "message": "unknown tool: " + str(name)},
        }
    if msg_id is None:
        return None
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": -32601, "message": "not found"}}


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        reply = handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
'''

# ── Streamable HTTP 桩 server（SDK 的 MCPServer）· HTTP stub ──────────────


HTTP_STUB = r'''
import asyncio
import sys

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

port = int(sys.argv[1])
server = MCPServer("stub-http")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def echo(text: str) -> str:
    """Echo text."""
    return "http:" + text


asyncio.run(server.run_streamable_http_async(port=port, json_response=True, host="127.0.0.1"))
'''


# ── 测试助手 · Helpers ────────────────────────────────────────────


def _read_record(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:  # pragma: no cover - 同用户不会走到
        return True
    return True


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_port(port: int, timeout: float = 15.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.5)
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return True
        time.sleep(0.05)
    return False


async def _wait_gone(pid: int, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not _pid_alive(pid)


def _stdio_manager(
    stub: Path,
    record: Path,
    *,
    timeout: float = 5.0,
    idle_timeout: float = 300.0,
    env: dict[str, str] | None = None,
) -> MCPManager:
    config: dict[str, Any] = {
        "mcp": {
            "idle_timeout_seconds": idle_timeout,
            "connect_timeout_seconds": 10,
            "servers": {
                "stub": {
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(stub)],
                    "env": {
                        "STUB_RECORD": str(record),
                        "DEMO_TOKEN": "${DEMO_TOKEN}",
                    },
                    "timeout": timeout,
                }
            },
        }
    }
    return MCPManager(
        config_provider=lambda _profile: config,
        env_provider=lambda _profile: {"DEMO_TOKEN": "tok-xyz"} if env is None else env,
    )


# ══════════════════════════════════════════════════════════════════
#  一、stdio 端到端 · stdio end to end
# ══════════════════════════════════════════════════════════════════


class TestStdioTransport:
    """真起子进程：discovery / 调用 / 超时 / 错误 / 环境隔离 / 关子进程."""

    async def test_discover_and_call_tools(self, tmp_path: Path) -> None:
        stub = tmp_path / "stub_stdio.py"
        stub.write_text(STDIO_STUB, encoding="utf-8")
        record = tmp_path / "record.jsonl"
        manager = _stdio_manager(stub, record)
        try:
            result = await manager.discover("p")
            server = result.server("stub")
            assert server is not None and server.ok, server
            metadata = server.metadata
            assert metadata is not None
            assert metadata.tool_names() == ("echo", "slow", "fail")
            by_name = {tool["name"]: tool for tool in metadata.tools}
            assert by_name["echo"]["read_only_hint"] is True
            assert by_name["slow"]["read_only_hint"] is False
            assert by_name["echo"]["input_schema"]["required"] == ["text"]

            echoed = await manager.call_tool("p", "stub", "echo", {"text": "hi"})
            assert echoed.is_error is False
            assert echoed.text == "echo:hi"
            assert echoed.content_types == ("text",)

            # server 以 isError 返回：结果对象带标记，不抛异常
            failed = await manager.call_tool("p", "stub", "fail", {})
            assert failed.is_error is True
            assert "bad input" in failed.text

            events = _read_record(record)
            call_events = [e for e in events if e["event"] == "call"]
            assert call_events[0]["args"] == {"text": "hi"}
        finally:
            await manager.shutdown()

    async def test_unknown_tool_translated_to_tool_error(self, tmp_path: Path) -> None:
        stub = tmp_path / "stub_stdio.py"
        stub.write_text(STDIO_STUB, encoding="utf-8")
        manager = _stdio_manager(stub, tmp_path / "record.jsonl")
        try:
            with pytest.raises(MCPToolError) as exc_info:
                await manager.call_tool("p", "stub", "does_not_exist", {})
            assert exc_info.value.tool == "does_not_exist"
        finally:
            await manager.shutdown()

    async def test_slow_tool_timeout(self, tmp_path: Path) -> None:
        stub = tmp_path / "stub_stdio.py"
        stub.write_text(STDIO_STUB, encoding="utf-8")
        manager = _stdio_manager(stub, tmp_path / "record.jsonl")
        try:
            with pytest.raises(MCPTimeoutError) as exc_info:
                await manager.call_tool("p", "stub", "slow", {"seconds": 2}, timeout=0.2)
            assert exc_info.value.timeout == pytest.approx(0.2)
            assert exc_info.value.tool == "slow"
        finally:
            await manager.shutdown()

    async def test_env_hygiene_only_whitelist_plus_spec_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """子进程**不**继承智能体整套环境：只在继承白名单里 + 显式 spec.env."""
        monkeypatch.setenv("MCP_LEAK_SENTINEL", "must-not-leak")
        stub = tmp_path / "stub_stdio.py"
        stub.write_text(STDIO_STUB, encoding="utf-8")
        record = tmp_path / "record.jsonl"
        manager = _stdio_manager(stub, record)
        try:
            result = await manager.discover("p")
            assert result.server("stub").ok
            starts = [e for e in _read_record(record) if e["event"] == "start"]
            assert starts, "桩 server 应该记录到 start 事件"
            child_env = set(starts[0]["env"])
            assert "MCP_LEAK_SENTINEL" not in child_env
            assert "STUB_RECORD" in child_env
            assert "DEMO_TOKEN" in child_env  # ${VAR} 插值后才进子进程
            assert "PATH" in child_env  # SDK 白名单里的基础变量仍在
        finally:
            await manager.shutdown()

    async def test_idle_close_kills_child_and_reconnects(self, tmp_path: Path) -> None:
        stub = tmp_path / "stub_stdio.py"
        stub.write_text(STDIO_STUB, encoding="utf-8")
        record = tmp_path / "record.jsonl"
        manager = _stdio_manager(stub, record, idle_timeout=0.3)
        try:
            await manager.acquire_run("p")
            result = await manager.discover("p")
            assert result.server("stub").ok
            pid_one = _read_record(record)[0]["pid"]
            assert _pid_alive(pid_one)

            await manager.release_run("p")
            assert await _wait_gone(pid_one), "idle TTL 到期后 stdio 子进程应被关掉"
            assert manager.status("p")[0].state == "closed"

            # 按需重连：新子进程、新 pid
            echoed = await manager.call_tool("p", "stub", "echo", {"text": "again"})
            assert echoed.text == "echo:again"
            starts = [e for e in _read_record(record) if e["event"] == "start"]
            assert len(starts) == 2
            assert starts[1]["pid"] != pid_one
        finally:
            await manager.shutdown()

    async def test_shutdown_leaves_no_child_process(self, tmp_path: Path) -> None:
        stub = tmp_path / "stub_stdio.py"
        stub.write_text(STDIO_STUB, encoding="utf-8")
        record = tmp_path / "record.jsonl"
        manager = _stdio_manager(stub, record)
        await manager.discover("p")
        assert (await manager.call_tool("p", "stub", "echo", {"text": "x"})).text == "echo:x"
        pid = _read_record(record)[0]["pid"]
        assert _pid_alive(pid)

        await manager.shutdown()
        assert await _wait_gone(pid), "shutdown 后不应留下 stdio 子进程"
        assert [t for t in __import__("threading").enumerate() if t.name == "mcp-manager-loop"] == []


# ══════════════════════════════════════════════════════════════════
#  二、Streamable HTTP 端到端 · HTTP end to end
# ══════════════════════════════════════════════════════════════════


class TestStreamableHttpTransport:
    """真起一个 127.0.0.1 的 Streamable HTTP server，验 discovery + 调用."""

    async def test_discover_and_call_over_http(self, tmp_path: Path) -> None:
        stub = tmp_path / "stub_http.py"
        stub.write_text(HTTP_STUB, encoding="utf-8")
        port = _free_port()
        proc = subprocess.Popen(  # noqa: ASYNC220 - 短命桩进程，起完即等端口就绪
            [sys.executable, str(stub), str(port)]
        )
        try:
            assert _wait_port(port), "HTTP 桩 server 没起来"
            config: dict[str, Any] = {
                "mcp": {
                    "idle_timeout_seconds": 300,
                    "connect_timeout_seconds": 10,
                    "servers": {
                        "remote": {
                            "transport": "streamable-http",
                            "url": f"http://127.0.0.1:{port}/mcp",
                            "headers": {"Authorization": "Bearer ${REMOTE_TOKEN}"},
                            "timeout": 5,
                        }
                    },
                }
            }
            manager = MCPManager(
                config_provider=lambda _profile: config,
                env_provider=lambda _profile: {"REMOTE_TOKEN": "tok-remote"},
            )
            try:
                result = await manager.discover("p")
                server = result.server("remote")
                assert server is not None and server.ok, server
                assert server.metadata.tool_names() == ("echo",)
                assert server.metadata.tools[0]["read_only_hint"] is True

                echoed = await manager.call_tool("p", "remote", "echo", {"text": "hi"})
                assert echoed.is_error is False
                assert echoed.text == "http:hi"
                assert manager.status("p")[0].transport == "streamable-http"
            finally:
                await manager.shutdown()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover - 兜底
                proc.kill()
                proc.wait(timeout=5)


SSE_STUB = r'''
import asyncio
import sys

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

port = int(sys.argv[1])
server = MCPServer("stub-sse")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def echo(text: str) -> str:
    """Echo text over SSE."""
    return "sse:" + text


asyncio.run(server.run_sse_async(port=port, host="127.0.0.1"))
'''


class TestSseTransport:
    """真起 127.0.0.1 的 SSE server，验 discovery + 调用."""

    async def test_discover_and_call_over_sse(self, tmp_path: Path) -> None:
        stub = tmp_path / "stub_sse.py"
        stub.write_text(SSE_STUB, encoding="utf-8")
        port = _free_port()
        proc = subprocess.Popen(  # noqa: ASYNC220 - 短命桩进程
            [sys.executable, str(stub), str(port)]
        )
        try:
            assert _wait_port(port), "SSE 桩 server 没起来"
            config: dict[str, Any] = {
                "mcp": {
                    "idle_timeout_seconds": 300,
                    "connect_timeout_seconds": 10,
                    "servers": {
                        "sse-srv": {
                            "transport": "sse",
                            "url": f"http://127.0.0.1:{port}/sse",
                            "timeout": 5,
                        }
                    },
                }
            }
            manager = MCPManager(
                config_provider=lambda _profile: config,
                env_provider=lambda _profile: {},
                keepalive_interval_seconds=0,
            )
            try:
                result = await manager.discover("p")
                server = result.server("sse-srv")
                assert server is not None and server.ok, server
                assert server.metadata.tool_names() == ("echo",)
                echoed = await manager.call_tool("p", "sse-srv", "echo", {"text": "hi"})
                assert echoed.is_error is False
                assert echoed.text == "sse:hi"
                assert manager.status("p")[0].transport == "sse"
            finally:
                await manager.shutdown()
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:  # pragma: no cover
                proc.kill()
                proc.wait(timeout=5)
