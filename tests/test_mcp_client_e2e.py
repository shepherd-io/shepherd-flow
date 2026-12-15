"""MCP Client 端到端验收（#92d）：真 stdio / 真 HTTP / 真 SSE / 真审批 / 真 Profile 隔离.

与 ``test_mcp_client_transports.py``（只验传输层）和 ``test_mcp_tool_registration.py``
（fake manager 验注册/策略语义）的区别：本文件**同时用真件** —— 真 ``MCPManager``、
真 stdio 子进程 / 真 127.0.0.1 HTTP/SSE 桩 server、真 ``ToolRegistry`` /
``tool_policy`` / ``ApprovalEngine``、真 ``core.loop`` 装配与 run 租约、真
``$SHEPHERD_HOME`` 配置文件 —— 验收 issue #92 的端到端判据：

1. 配置 → 按需 discovery → 工具出现在模型 schema → 只读调用成功；
   未标 ``readOnlyHint`` 的写工具触发现有审批并按审批结果执行 / 拒绝。
   无 ``mcp.servers`` 配置时工具面与 v0.1.4 一致、启动不建连接、不提前导入 SDK。
2. Streamable HTTP / SSE（本地 mock server）连接与调用；URL 不可达 / 超时返回
   结构化错误且不影响其它工具（同 Profile 的其它 server、内置工具）。
3. 长任务期间连接保持（run 租约）；run 结束 idle TTL 关闭；再次调用按需重连；
   指纹缓存失效后重新 discovery。
4. 两个 Profile 配同名 server：连接 / 凭据 / 工具面互不共享；日志 / 错误 /
   schema / payload 无 secret（``${VAR}`` 插值结果不泄漏）；同名 server 的
   ``tool_policy`` 冲突按设计处理（只收紧不降级、告警、无全局歧义）。

不打外网；所有子进程测试结束即 shutdown / terminate。
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from shepherd.config_loader import load_profile_config
from shepherd.core import kernel
from shepherd.core.loop import _assemble_registry, agent_loop
from shepherd.mcp import tool_registration as reg
from shepherd.mcp.client import MCPManager
from shepherd.mcp.errors import (
    MCPConnectionError,
    MCPError,
    MCPTimeoutError,
)
from shepherd.security.approval import ApprovalEngine, ApprovalMode, RiskLevel
from shepherd.tools import tool_policy
from shepherd.tools.registry import ToolRegistry

pytestmark = pytest.mark.skipif(
    not __import__("importlib").util.find_spec("mcp"),
    reason="需要 MCP SDK（mcp==2.0.0 是核心依赖；缺它就跳过端到端验收）",
)

# ══════════════════════════════════════════════════════════════════
#  桩 server · Stub servers
# ══════════════════════════════════════════════════════════════════

#: stdio 桩：行为由环境变量驱动（MODE / REVISION），并记录 start / list / call 事件。
#: - ``echo``：带 ``readOnlyHint: true``（只读）
#: - ``write_note``：不标 ``readOnlyHint``（未标 => risky_write）
#: - ``op``：风险标注由 ``STUB_POLICY`` 决定（同名 server 的策略冲突探针）
#: - ``STUB_POLICY=readonly`` 时额外多一个 ``readonly_extra`` 工具（工具面隔离探针）
STDIO_STUB = r'''
import json
import os
import sys

RECORD = os.environ.get("STUB_RECORD")
REVISION = os.environ.get("STUB_REVISION", "r1")
MODE = os.environ.get("STUB_POLICY", "risky")


def record(payload):
    if not RECORD:
        return
    with open(RECORD, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(payload) + "\n")


record({
    "event": "start",
    "pid": os.getpid(),
    "env": sorted(os.environ),
    "token": os.environ.get("DEMO_TOKEN"),
    "revision": REVISION,
    "mode": MODE,
})

TOOLS = [
    {
        "name": "echo",
        "description": "Echo text back. rev:" + REVISION,
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
        "annotations": {"readOnlyHint": True},
    },
    {
        "name": "write_note",
        "description": "Write a note (no readOnlyHint).",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "op",
        "description": "Policy probe operation.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": MODE == "readonly"},
    },
]
if MODE == "readonly":
    TOOLS.append(
        {
            "name": "readonly_extra",
            "description": "Exposed only in readonly mode.",
            "inputSchema": {"type": "object", "properties": {}},
            "annotations": {"readOnlyHint": True},
        }
    )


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
        record({"event": "list", "pid": os.getpid()})
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}
    if method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        record({"event": "call", "pid": os.getpid(), "name": name, "args": args})
        if name == "echo":
            text = "echo:" + str(args.get("text", ""))
        elif name == "write_note":
            text = "wrote:" + str(args.get("text", ""))
        elif name == "op":
            text = "op:" + MODE
        elif name == "readonly_extra":
            text = "extra"
        else:
            return {
                "jsonrpc": "2.0",
                "id": msg_id,
                "error": {"code": -32602, "message": "unknown tool: " + str(name)},
            }
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {"content": [{"type": "text", "text": text}], "isError": False},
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

#: Streamable HTTP 桩（SDK MCPServer，127.0.0.1 临时端口）。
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

#: SSE 桩（SDK MCPServer.run_sse_async，127.0.0.1 临时端口）。
SSE_STUB = r'''
import asyncio
import sys

from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

port = int(sys.argv[1])
server = MCPServer("stub-sse")


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def echo(text: str) -> str:
    """Echo text."""
    return "sse:" + text


asyncio.run(server.run_sse_async(host="127.0.0.1", port=port))
'''


# ══════════════════════════════════════════════════════════════════
#  测试助手 · Helpers
# ══════════════════════════════════════════════════════════════════


def _read_record(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def _events(path: Path, event: str) -> list[dict[str, Any]]:
    return [e for e in _read_record(path) if e.get("event") == event]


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


async def _wait_gone(pid: int, timeout: float = 6.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        await asyncio.sleep(0.05)
    return not _pid_alive(pid)


def _write_stub(tmp_path: Path, name: str, source: str) -> Path:
    stub = tmp_path / name
    stub.write_text(source, encoding="utf-8")
    return stub


class _StubServer:
    """起一个 127.0.0.1 桩 server 子进程（HTTP / SSE），退出时 terminate."""

    def __init__(self, script: Path, port: int) -> None:
        self._proc = subprocess.Popen([sys.executable, str(script), str(port)])
        self.port = port

    def close(self) -> None:
        self._proc.terminate()
        try:
            self._proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - 兜底
            self._proc.kill()


class _BlackHole:
    """接受 TCP 连接但从不回包 —— 制造稳定的「连接建立后无响应」超时面."""

    def __init__(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(8)
        self._sock.settimeout(0.2)
        self.port = int(self._sock.getsockname()[1])
        self._stop = threading.Event()
        self._held: list[socket.socket] = []
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                conn, _ = self._sock.accept()
            except TimeoutError:
                continue
            except OSError:  # pragma: no cover - close 时 sock 已关
                break
            self._held.append(conn)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2)
        for conn in self._held:
            try:
                conn.close()
            except OSError:  # pragma: no cover
                pass
        try:
            self._sock.close()
        except OSError:  # pragma: no cover
            pass


def _loop_cfg(
    servers: dict[str, Any] | None = None,
    *,
    idle_timeout: float = 300.0,
    connect_timeout: float = 10.0,
    **extra: Any,
) -> dict[str, Any]:
    config: dict[str, Any] = {
        "model": {"default": "test-model", "base_url": "http://localhost"},
        "runtime": {"max_turns": 4},
        "capabilities": extra.pop("capabilities", {}),
    }
    if servers is not None:
        config["mcp"] = {
            "idle_timeout_seconds": idle_timeout,
            "connect_timeout_seconds": connect_timeout,
            "servers": servers,
        }
    return config


def _stdio_entry(
    stub: Path,
    record: Path,
    *,
    env: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> dict[str, Any]:
    merged_env = {"STUB_RECORD": str(record), "DEMO_TOKEN": "${DEMO_TOKEN}"}
    if env is not None:
        merged_env.update(env)
    return {
        "transport": "stdio",
        "command": sys.executable,
        "args": [str(stub)],
        "env": merged_env,
        "timeout": timeout,
    }


def _manager_for(config: dict[str, Any], env: dict[str, str] | None = None) -> MCPManager:
    env_map = {"DEMO_TOKEN": "tok-default"}
    if env is not None:
        env_map.update(env)
    return MCPManager(
        config_provider=lambda _profile: config,
        env_provider=lambda _profile: dict(env_map),
    )


class _CapturingLLM:
    """假 LLM：逐次返回预设响应，留存每次收到的 messages / tools."""

    def __init__(self, responses: list[dict[str, Any]]) -> None:
        self._responses = responses
        self.calls: list[dict[str, Any]] = []
        self.mock = AsyncMock()
        self.mock.chat.side_effect = self._chat

    async def _chat(self, messages: Any, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"messages": messages, "kwargs": dict(kwargs)})
        index = min(len(self.calls) - 1, len(self._responses) - 1)
        return self._responses[index]


def _text(text: str) -> dict[str, Any]:
    return {
        "content": text,
        "tool_calls": [],
        "usage": {"input_tokens": 5, "output_tokens": 2},
        "finish_reason": "end_turn",
    }


def _tool_call(tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "content": "",
        "tool_calls": [{"id": "t1", "name": tool, "input": arguments}],
        "usage": {"input_tokens": 10, "output_tokens": 3},
        "finish_reason": "tool_calls",
    }


def _messages_text(messages: Any) -> str:
    return json.dumps(messages, ensure_ascii=False, default=str)


def _patch_manager(monkeypatch: pytest.MonkeyPatch, manager: MCPManager) -> None:
    monkeypatch.setattr(reg, "get_mcp_manager", lambda: manager)


# ══════════════════════════════════════════════════════════════════
#  一、stdio 端到端：配置 → discover → schema → 调用 → 审批
# ══════════════════════════════════════════════════════════════════


class TestStdioEndToEnd:
    async def test_config_to_schema_to_readonly_call_through_the_loop(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub = _write_stub(tmp_path, "stub_stdio.py", STDIO_STUB)
        record = tmp_path / "record.jsonl"
        config = _loop_cfg({"stub": _stdio_entry(stub, record)})
        manager = _manager_for(config)
        _patch_manager(monkeypatch, manager)

        llm = _CapturingLLM([_tool_call("mcp__stub__echo", {"text": "hi"}), _text("done")])
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
        try:
            with patch("shepherd.core.loop.LLM") as llm_cls:
                llm_cls.from_merged_config.return_value = llm.mock
                out = await agent_loop(
                    "say hi", config, registry=None, profile="e2e", identity="agent"
                )
        finally:
            await manager.shutdown()

        assert out == "done"
        # ① discovery 按需发生（不是进程/循环启动时）且工具出现在模型 schema 里
        offered = {t["name"]: t for t in llm.calls[0]["kwargs"].get("tools") or []}
        assert "mcp__stub__echo" in offered
        schema = offered["mcp__stub__echo"]
        assert schema["input_schema"]["required"] == ["text"]
        assert "Echo text back." in schema["description"]
        # ② 只读调用真的打到 stdio server，结果回给模型
        calls = _events(record, "call")
        assert [c["name"] for c in calls] == ["echo"]
        assert calls[0]["args"] == {"text": "hi"}
        assert "echo:hi" in _messages_text(llm.calls[1]["messages"])
        # ③ run 租约取得并归还（无残留租约）
        assert manager.lease_count("e2e") == 0

    async def test_unlabeled_write_tool_triggers_existing_approval_and_obeys_decision(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        stub = _write_stub(tmp_path, "stub_stdio.py", STDIO_STUB)
        record = tmp_path / "record.jsonl"
        config = _loop_cfg({"stub": _stdio_entry(stub, record)})
        manager = _manager_for(config)
        _patch_manager(monkeypatch, manager)
        try:
            registry = await _assemble_registry(
                config, profile="e2e", identity=kernel.IdentityKind.AGENT
            )
            assert "mcp__stub__echo" in {t["name"] for t in registry.tool_defs()}
            assert "mcp__stub__write_note" in {t["name"] for t in registry.tool_defs()}
            assert tool_policy.declared_risk("mcp__stub__write_note") == (
                tool_policy.RISK_RISKY_WRITE
            )

            engine = ApprovalEngine(
                db_path=str(tmp_path / "audit.db"), mode=ApprovalMode.SMART
            )
            asked: list[tuple[str, RiskLevel]] = []
            decision = {"allow": True}

            async def _fake_request(
                tool_name: str, params: dict[str, Any], risk: RiskLevel
            ) -> bool:
                asked.append((tool_name, risk))
                return decision["allow"]

            engine._request_approval = _fake_request  # type: ignore[method-assign]
            registry.set_approval_engine(engine)

            # read-only 不进审批；写工具进既有审批，批准后真的执行
            assert await registry.execute("mcp__stub__echo", {"text": "ro"}) == "echo:ro"
            assert asked == []

            approved_out = await registry.execute("mcp__stub__write_note", {"text": "ok"})
            assert approved_out == "wrote:ok"
            assert asked == [("mcp__stub__write_note", RiskLevel.RISKY_WRITE)]

            # 拒绝 => 不执行（桩 server 收不到第二次 write_note 调用）
            decision["allow"] = False
            denied_out = await registry.execute("mcp__stub__write_note", {"text": "nope"})
            assert "rejected by approval engine" in denied_out
            assert asked[-1] == ("mcp__stub__write_note", RiskLevel.RISKY_WRITE)
        finally:
            await manager.shutdown()

        names = [c["name"] for c in _events(record, "call")]
        assert names.count("write_note") == 1

    async def test_secret_never_appears_in_discovery_payload_schema_or_errors(
        self, tmp_path: Path
    ) -> None:
        stub = _write_stub(tmp_path, "stub_stdio.py", STDIO_STUB)
        record = tmp_path / "record.jsonl"
        secret = "s3cr3t-e2e-token-value"
        config = _loop_cfg({"stub": _stdio_entry(stub, record)})
        manager = _manager_for(config, {"DEMO_TOKEN": secret})
        try:
            discovery = await manager.discover("e2e")
            assert discovery.ok
            surfaces = [
                json.dumps(discovery.to_payload(), default=str),
                json.dumps(manager.status("e2e")[0].to_payload(), default=str),
                json.dumps(discovery.summary(), default=str),
            ]
            registry = ToolRegistry()
            await reg.attach_mcp_tools(
                registry,
                config=config,
                profile="e2e",
                identity=kernel.IdentityKind.AGENT,
                manager=manager,
            )
            surfaces.append(json.dumps(registry.get_schemas(), default=str))
            surfaces.append(str(manager.profile_error("e2e") or ""))
            for surface in surfaces:
                assert secret not in surface

            # 凭据确实送到了子进程（否则「不泄漏」会是假命题）
            starts = _events(record, "start")
            assert starts and starts[0]["token"] == secret
        finally:
            await manager.shutdown()


# ══════════════════════════════════════════════════════════════════
#  二、远程传输：Streamable HTTP / SSE / 不可达与超时隔离
# ══════════════════════════════════════════════════════════════════


class TestRemoteTransports:
    async def test_streamable_http_connects_and_calls_via_registry(
        self, tmp_path: Path
    ) -> None:
        stub = _write_stub(tmp_path, "stub_http.py", HTTP_STUB)
        port = _free_port()
        server = _StubServer(stub, port)
        try:
            assert _wait_port(port), "HTTP 桩 server 没起来"
            config = _loop_cfg(
                {
                    "remote": {
                        "transport": "streamable-http",
                        "url": f"http://127.0.0.1:{port}/mcp",
                        "headers": {"Authorization": "Bearer ${REMOTE_TOKEN}"},
                        "timeout": 5,
                    }
                }
            )
            manager = _manager_for(config, {"REMOTE_TOKEN": "tok-remote"})
            try:
                registry = ToolRegistry()
                result = await reg.attach_mcp_tools(
                    registry,
                    config=config,
                    profile="e2e",
                    identity=kernel.IdentityKind.AGENT,
                    manager=manager,
                )
                assert "mcp__remote__echo" in result.registered
                assert all(name.startswith("mcp__remote__") for name in result.registered)
                assert await registry.execute("mcp__remote__echo", {"text": "hi"}) == "http:hi"
            finally:
                await manager.shutdown()
        finally:
            server.close()

    async def test_sse_connects_and_calls_via_registry(self, tmp_path: Path) -> None:
        stub = _write_stub(tmp_path, "stub_sse.py", SSE_STUB)
        port = _free_port()
        server = _StubServer(stub, port)
        try:
            assert _wait_port(port), "SSE 桩 server 没起来"
            config = _loop_cfg(
                {
                    "remote-sse": {
                        "transport": "sse",
                        "url": f"http://127.0.0.1:{port}/sse",
                        "timeout": 5,
                    }
                }
            )
            manager = _manager_for(config)
            try:
                registry = ToolRegistry()
                result = await reg.attach_mcp_tools(
                    registry,
                    config=config,
                    profile="e2e",
                    identity=kernel.IdentityKind.AGENT,
                    manager=manager,
                )
                assert "mcp__remote-sse__echo" in result.registered
                assert all(name.startswith("mcp__remote-sse__") for name in result.registered)
                assert (
                    await registry.execute("mcp__remote-sse__echo", {"text": "hi"})
                    == "sse:hi"
                )
            finally:
                await manager.shutdown()
        finally:
            server.close()

    async def test_unreachable_and_timeout_are_structured_and_isolated(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        stub = _write_stub(tmp_path, "stub_http.py", HTTP_STUB)
        port = _free_port()
        server = _StubServer(stub, port)
        blackhole = _BlackHole()
        dead_port = _free_port()  # 没人监听 => connect refused
        try:
            assert _wait_port(port), "HTTP 桩 server 没起来"
            config = _loop_cfg(
                {
                    "dead": {
                        "transport": "streamable-http",
                        "url": f"http://127.0.0.1:{dead_port}/mcp",
                        "timeout": 1,
                    },
                    "slow": {
                        "transport": "sse",
                        "url": f"http://127.0.0.1:{blackhole.port}/sse",
                        "timeout": 0.5,
                    },
                    "live": {
                        "transport": "streamable-http",
                        "url": f"http://127.0.0.1:{port}/mcp",
                        "timeout": 5,
                    },
                },
                connect_timeout=0.6,
            )
            manager = _manager_for(config)
            try:
                discovery = await manager.discover("e2e")
                by_name = {s.server: s for s in discovery.servers}

                assert by_name["live"].ok
                assert by_name["live"].metadata is not None
                assert by_name["live"].metadata.tool_names() == ("echo",)
                assert not by_name["dead"].ok and by_name["dead"].error
                assert not by_name["slow"].ok and by_name["slow"].error
                # 结构化结果可安全序列化（错误不是异常栈，也不带外泄面）
                json.dumps(discovery.to_payload(), default=str)

                # 失败只禁用该 server；live 照常注册并可调用
                registry = ToolRegistry()
                result = await reg.attach_mcp_tools(
                    registry,
                    config=config,
                    profile="e2e",
                    identity=kernel.IdentityKind.AGENT,
                    manager=manager,
                )
                assert "mcp__live__echo" in result.registered
                assert not [n for n in result.registered if not n.startswith("mcp__live__")]
                assert len(result.errors) == 2
                assert await registry.execute("mcp__live__echo", {"text": "ok"}) == "http:ok"

                # 直接调用失败 server：本层异常族（结构化类型 + server 名），永不裸抛
                started = time.monotonic()
                with pytest.raises(MCPError) as dead_exc:
                    await manager.call_tool("e2e", "dead", "echo", {"text": "x"})
                assert isinstance(dead_exc.value, (MCPConnectionError, MCPTimeoutError))
                assert dead_exc.value.server == "dead"
                with pytest.raises(MCPError) as slow_exc:
                    await manager.call_tool("e2e", "slow", "echo", {"text": "x"})
                assert isinstance(slow_exc.value, MCPTimeoutError)
                assert slow_exc.value.server == "slow"
                assert time.monotonic() - started < 10.0

                # 失败之后 live 依然可用（失败不污染其它工具）
                assert await registry.execute("mcp__live__echo", {"text": "again"}) == (
                    "http:again"
                )
            finally:
                await manager.shutdown()

            # 只有失败 server 的配置：注册层告警但不抛，内置工具面不受影响
            dead_only = _loop_cfg(
                {
                    "dead": {
                        "transport": "streamable-http",
                        "url": f"http://127.0.0.1:{dead_port}/mcp",
                        "timeout": 1,
                    }
                },
                connect_timeout=0.6,
            )
            dead_manager = _manager_for(dead_only)
            try:
                dead_registry = ToolRegistry()
                dead_result = await reg.attach_mcp_tools(
                    dead_registry,
                    config=dead_only,
                    profile="e2e",
                    identity=kernel.IdentityKind.AGENT,
                    manager=dead_manager,
                )
                assert dead_result.registered == ()
                assert dead_result.errors
                assert dead_registry.tool_defs() == []
                assert "unavailable" in capsys.readouterr().err
            finally:
                await dead_manager.shutdown()
        finally:
            blackhole.close()
            server.close()


# ══════════════════════════════════════════════════════════════════
#  三、无 mcp.servers：与 v0.1.4 一致、不连接、不提前导入 SDK
# ══════════════════════════════════════════════════════════════════


_NO_CONFIG_PROBE = r'''
import asyncio
import json
import sys
import threading

sdk_imported_at_import = "mcp" in sys.modules

from shepherd.core.loop import (
    _apply_tool_visibility,
    _assemble_registry,
    _build_registry,
)
from shepherd.mcp import client


async def main():
    baseline = sorted(
        str(t.get("name"))
        for t in _apply_tool_visibility(_build_registry(), {}, profile="probe").tool_defs()
    )
    plain = await _assemble_registry({}, profile="probe", identity="agent")
    plain_names = sorted(str(t.get("name")) for t in plain.tool_defs())
    disabled_cfg = {"mcp": {"servers": {"off": {"enabled": False, "transport": "stdio", "command": "/nonexistent"}}}}
    disabled = await _assemble_registry(disabled_cfg, profile="probe", identity="agent")
    disabled_names = sorted(str(t.get("name")) for t in disabled.tool_defs())
    print(json.dumps({
        "sdk_imported_at_import": sdk_imported_at_import,
        "sdk_imported_after_assembly": "mcp" in sys.modules,
        "sdk_modules": sorted(m for m in sys.modules if m == "mcp" or m.startswith("mcp.")),
        "manager_created": client._DEFAULT_MANAGER is not None,
        "mcp_threads": [t.name for t in threading.enumerate() if "mcp" in t.name],
        "baseline_equals_plain": baseline == plain_names,
        "plain_equals_disabled": plain_names == disabled_names,
        "no_mcp_tools": not [n for n in plain_names if n.startswith("mcp__")],
    }))


asyncio.run(main())
'''


class TestNoConfigBehavior:
    def test_no_mcp_servers_matches_v014_and_imports_no_sdk(self, tmp_path: Path) -> None:
        env = dict(os.environ)
        env["SHEPHERD_HOME"] = str(tmp_path / "home")
        proc = subprocess.run(
            [sys.executable, "-c", _NO_CONFIG_PROBE],
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
            env=env,
            cwd=str(Path(__file__).resolve().parents[1]),
        )
        assert proc.returncode == 0, proc.stderr
        payload = json.loads(proc.stdout.strip().splitlines()[-1])

        assert payload["sdk_imported_at_import"] is False
        assert payload["sdk_imported_after_assembly"] is False
        assert payload["sdk_modules"] == []
        assert payload["manager_created"] is False
        assert payload["mcp_threads"] == []
        assert payload["baseline_equals_plain"] is True
        assert payload["plain_equals_disabled"] is True
        assert payload["no_mcp_tools"] is True

    async def test_disabled_only_config_does_not_connect_or_touch_manager(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def _boom() -> Any:
            raise AssertionError("没有启用的 mcp.servers 时不该碰 manager 单例")

        monkeypatch.setattr(reg, "get_mcp_manager", _boom)
        config = _loop_cfg(
            {
                "off": {
                    "enabled": False,
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(tmp_path / "must-not-run.py")],
                }
            }
        )
        registry = await _assemble_registry(
            config, profile="probe", identity=kernel.IdentityKind.AGENT
        )
        plain = await _assemble_registry(
            _loop_cfg(), profile="probe", identity=kernel.IdentityKind.AGENT
        )
        assert {t["name"] for t in registry.tool_defs()} == {
            t["name"] for t in plain.tool_defs()
        }
        assert not [t["name"] for t in registry.tool_defs() if t["name"].startswith("mcp__")]


# ══════════════════════════════════════════════════════════════════
#  四、长任务租约 · idle TTL 关闭 · 按需重连 · 缓存失效重发现
# ══════════════════════════════════════════════════════════════════


class TestLeaseIdleAndCacheEndToEnd:
    async def test_lease_holds_connection_through_slow_run_then_idle_closes_and_reconnects(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stub = _write_stub(tmp_path, "stub_stdio.py", STDIO_STUB)
        record = tmp_path / "record.jsonl"
        config = _loop_cfg(
            {"stub": _stdio_entry(stub, record)}, idle_timeout=0.3
        )
        manager = _manager_for(config)
        _patch_manager(monkeypatch, manager)

        checks: dict[str, Any] = {}

        class _SlowLLM(_CapturingLLM):
            async def _chat(self, messages: Any, **kwargs: Any) -> dict[str, Any]:
                self.calls.append({"messages": messages, "kwargs": dict(kwargs)})
                # 模拟长任务：耗时 > idle TTL；租约在身 => 连接/子进程必须还活着
                await asyncio.sleep(0.9)
                starts = _events(record, "start")
                checks["pid"] = starts[0]["pid"] if starts else None
                checks["alive_during_run"] = bool(starts) and _pid_alive(starts[0]["pid"])
                checks["state_during_run"] = manager.status("e2e")[0].state
                return _text("long done")

        llm = _SlowLLM([])
        monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path / "home"))
        try:
            with patch("shepherd.core.loop.LLM") as llm_cls:
                llm_cls.from_merged_config.return_value = llm.mock
                out = await agent_loop(
                    "long task", config, registry=None, profile="e2e", identity="agent"
                )
            assert out == "long done"
            assert checks["alive_during_run"] is True, "长任务期间连接被 idle 关掉了"
            assert checks["state_during_run"] == "ready"

            pid_one = checks["pid"]
            # run 结束 + 无租约 => idle TTL 到期关闭子进程
            assert await _wait_gone(pid_one), "run 结束后 idle TTL 应关闭 stdio 子进程"
            assert manager.status("e2e")[0].state == "closed"

            # 再次调用 → 按需重连（新子进程）
            echoed = await manager.call_tool("e2e", "stub", "echo", {"text": "back"})
            assert echoed.text == "echo:back"
            starts = _events(record, "start")
            assert len(starts) == 2 and starts[1]["pid"] != pid_one
        finally:
            await manager.shutdown()

    async def test_cache_hit_skips_rediscovery_and_fingerprint_change_triggers_it(
        self, tmp_path: Path
    ) -> None:
        stub = _write_stub(tmp_path, "stub_stdio.py", STDIO_STUB)
        record = tmp_path / "record.jsonl"
        entry = _stdio_entry(
            stub,
            record,
            env={"STUB_REVISION": "${STUB_REVISION}", "DEMO_TOKEN": "${DEMO_TOKEN}"},
        )
        entry["env"].pop("STUB_RECORD", None)
        entry["env"]["STUB_RECORD"] = "${STUB_RECORD}"
        config = _loop_cfg({"stub": entry})
        env = {"DEMO_TOKEN": "tok-1", "STUB_REVISION": "r1", "STUB_RECORD": str(record)}
        manager = MCPManager(
            config_provider=lambda _profile: config,
            env_provider=lambda _profile: dict(env),
        )
        try:
            first = await manager.discover("e2e")
            assert first.ok
            first_meta = first.server("stub").metadata
            assert first_meta is not None
            desc1 = first_meta.tools[0]["description"]
            assert "rev:r1" in desc1
            starts1 = _events(record, "start")
            assert len(starts1) == 1
            pid1 = starts1[0]["pid"]
            assert len(_events(record, "list")) == 1

            # 缓存命中（指纹一致）：不重连、不重新 discovery
            cached = await manager.discover("e2e")
            assert cached.ok
            cached_meta = cached.server("stub").metadata
            assert cached_meta is not None
            assert cached_meta.tools[0]["description"] == desc1
            assert len(_events(record, "start")) == 1
            assert len(_events(record, "list")) == 1
            assert manager.status("e2e")[0].state in ("ready", "idle")

            # 换凭据 / 换配置值 => 指纹变化 => 重建连接 + 重新 discovery
            env["DEMO_TOKEN"] = "tok-2"
            env["STUB_REVISION"] = "r2"
            refreshed = await manager.discover("e2e")
            assert refreshed.ok
            refreshed_meta = refreshed.server("stub").metadata
            assert refreshed_meta is not None
            desc2 = refreshed_meta.tools[0]["description"]
            assert "rev:r2" in desc2
            starts2 = _events(record, "start")
            assert len(starts2) == 2 and starts2[1]["pid"] != pid1
            assert starts2[1]["token"] == "tok-2"
            assert len(_events(record, "list")) == 2

            # 旧连接已关、新连接可用
            assert await _wait_gone(pid1)
            echoed = await manager.call_tool("e2e", "stub", "echo", {"text": "new"})
            assert echoed.text == "echo:new"
        finally:
            await manager.shutdown()


# ══════════════════════════════════════════════════════════════════
#  五、Profile 隔离：连接 / 凭据 / 工具面 / 策略冲突 / secret
# ══════════════════════════════════════════════════════════════════


def _write_profile(
    home: Path,
    profile: str,
    stub: Path,
    record: Path,
    *,
    policy: str,
    token_line: str | None,
) -> None:
    pdir = home / "profiles" / profile
    pdir.mkdir(parents=True, exist_ok=True)
    config = {
        "model": {"default": "test-model", "base_url": "http://localhost"},
        "mcp": {
            "idle_timeout_seconds": 300,
            "connect_timeout_seconds": 10,
            "servers": {
                "shared": {
                    "transport": "stdio",
                    "command": sys.executable,
                    "args": [str(stub)],
                    "env": {
                        "STUB_RECORD": str(record),
                        "STUB_REVISION": "r1",
                        "STUB_POLICY": policy,
                        "DEMO_TOKEN": "${DEMO_TOKEN}",
                    },
                    "timeout": 10,
                }
            },
        },
    }
    (pdir / "profile.yaml").write_text(json.dumps(config), encoding="utf-8")
    if token_line is not None:
        (pdir / "profile.env").write_text(token_line + "\n", encoding="utf-8")


class TestProfileIsolationEndToEnd:
    async def test_two_profiles_same_server_name_share_nothing(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        home = tmp_path / "home"
        stub = _write_stub(tmp_path, "stub_stdio.py", STDIO_STUB)
        rec1 = tmp_path / "record-p1.jsonl"
        rec2 = tmp_path / "record-p2.jsonl"
        rec3 = tmp_path / "record-p3.jsonl"
        token1 = "secret-one-token"
        token2 = "secret-two-token"
        _write_profile(home, "p1", stub, rec1, policy="risky", token_line=f"DEMO_TOKEN={token1}")
        _write_profile(
            home, "p2", stub, rec2, policy="readonly", token_line=f"DEMO_TOKEN={token2}"
        )
        # p3 缺变量：配置错误只影响它自己，且错误文案含变量名不含值
        _write_profile(home, "p3", stub, rec3, policy="risky", token_line=None)
        monkeypatch.delenv("DEMO_TOKEN", raising=False)

        manager = MCPManager(home=str(home))
        try:
            d1 = await manager.discover("p1")
            d2 = await manager.discover("p2")
            d3 = await manager.discover("p3")

            assert d1.ok and d2.ok
            assert not d3.ok and d3.error
            assert "DEMO_TOKEN" in str(d3.error)
            assert token1 not in str(d3.error) and token2 not in str(d3.error)

            # ① 连接隔离：两个 Profile 各起自己的子进程
            starts1 = _events(rec1, "start")
            starts2 = _events(rec2, "start")
            assert len(starts1) == 1 and len(starts2) == 1
            assert starts1[0]["pid"] != starts2[0]["pid"]
            assert _pid_alive(starts1[0]["pid"]) and _pid_alive(starts2[0]["pid"])
            assert not rec3.exists(), "配置失败的 Profile 不该建连"

            # ② 凭据隔离：各自拿到自己的 ${VAR} 插值结果
            assert starts1[0]["token"] == token1
            assert starts2[0]["token"] == token2

            # ③ 工具面隔离：p2 的只读模式额外工具不出现在 p1
            cfg1 = load_profile_config("p1", str(home))
            cfg2 = load_profile_config("p2", str(home))
            registry1 = ToolRegistry()
            registry2 = ToolRegistry()
            res1 = await reg.attach_mcp_tools(
                registry1,
                config=cfg1,
                profile="p1",
                identity=kernel.IdentityKind.AGENT,
                manager=manager,
            )
            capsys.readouterr()
            res2 = await reg.attach_mcp_tools(
                registry2,
                config=cfg2,
                profile="p2",
                identity=kernel.IdentityKind.AGENT,
                manager=manager,
            )
            names1 = {t["name"] for t in registry1.tool_defs()}
            names2 = {t["name"] for t in registry2.tool_defs()}
            assert "mcp__shared__readonly_extra" not in names1
            assert "mcp__shared__readonly_extra" in names2
            assert res1.registered and res2.registered
            # p2 的只读声明撞上 p1 已收紧的全局声明 => 告警 + 不放宽
            conflict_err = capsys.readouterr().err
            assert "refusing to relax" in conflict_err
            assert "mcp__shared__op" in conflict_err

            # ④ 调用路由隔离：各自 registry 的 handler 打到自己 Profile 的 server
            assert (
                await registry1.execute("mcp__shared__echo", {"text": "one"}) == "echo:one"
            )
            assert [c["pid"] for c in _events(rec1, "call")] == [starts1[0]["pid"]]
            assert _events(rec2, "call") == []
            assert (
                await registry2.execute("mcp__shared__echo", {"text": "two"}) == "echo:two"
            )
            assert [c["pid"] for c in _events(rec2, "call")] == [starts2[0]["pid"]]

            # ⑤ 同名 server 的 tool_policy 冲突：p1 声明 risky_write 后，p2 的只读声明
            #    不能被放宽（全局声明保持 risky_write、有告警、策略唯一）
            assert tool_policy.declared_risk("mcp__shared__op") == (
                tool_policy.RISK_RISKY_WRITE
            )
            assert (
                tool_policy.declared_risk("mcp__shared__op")
                == ApprovalEngine(db_path=":memory:")._classify_tool("mcp__shared__op", {}).value
            )

            # ⑥ 无 secret 泄漏：discovery / status / registry schema / summary
            surfaces = [
                json.dumps(d1.to_payload(), default=str),
                json.dumps(d2.to_payload(), default=str),
                json.dumps([s.to_payload() for s in manager.status()], default=str),
                json.dumps(registry1.get_schemas(), default=str),
                json.dumps(registry2.get_schemas(), default=str),
                str(manager.profile_error("p1") or ""),
                str(manager.profile_error("p2") or ""),
            ]
            for surface in surfaces:
                assert token1 not in surface and token2 not in surface
        finally:
            await manager.shutdown()

    def test_same_name_policy_conflict_warns_and_never_relaxes(self, capsys) -> None:
        name_ro = "mcp__conflict_probe__ro_then_risky"
        first = reg.declare_tool_policy(name_ro, read_only=True)
        assert {r for _p, r in tool_policy.declared_risks(first)} == {
            tool_policy.RISK_READ_ONLY
        }
        # 另一个 Profile 用同名 server 声明为写工具 => 只收紧 + 告警
        second = reg.declare_tool_policy(name_ro, read_only=False)
        assert {r for _p, r in tool_policy.declared_risks(second)} == {
            tool_policy.RISK_RISKY_WRITE
        }
        err = capsys.readouterr().err
        assert "conflicts with an existing process-wide declaration" in err
        assert name_ro in err

        name_rw = "mcp__conflict_probe__risky_then_ro"
        reg.declare_tool_policy(name_rw, read_only=False)
        capsys.readouterr()
        again = reg.declare_tool_policy(name_rw, read_only=True)
        assert {r for _p, r in tool_policy.declared_risks(again)} == {
            tool_policy.RISK_RISKY_WRITE
        }
        assert "refusing to relax" in capsys.readouterr().err
