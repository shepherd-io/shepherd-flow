"""牧羊人内核的 MCP 接入层 · Shepherd kernel MCP surface.

设计要点（见 ``docs/design/mcp-access.md``）：

- **内核是唯一真源**：MCP 不做状态缓存，所有读写都落到内核 API。
- **智能体不持有内核令牌**：它用牧笛身份连入，MCP 侧完成
  「牧笛 uid → 内核 uid」的映射（``account_bindings``），再以该内核 uid
  铸一把短 TTL 凭据代其调用。内核看到的始终是**智能体自己**，
  不存在「MCP 用自己的身份替所有人办事」的越权面。
- **工具一个对一个已存在的操作**：不做万能 HTTP 转发。
"""

# 客户端层（``mcp/client.py``、``mcp/config.py``、``mcp/errors.py``）**不**在这里
# 顶层导入：``shepherd.mcp`` 包会在内核对客端路径（``mcp/identity.py``）被导入时
# 一并加载，顶层加 import 会拖进 ``config_loader``。客户端名走 PEP 562 懒导出。
_CLIENT_EXPORTS = frozenset(
    {"MCPManager", "get_mcp_manager", "shutdown_mcp_manager", "MCPSettings", "parse_mcp_config"}
)


def __getattr__(name: str):  # PEP 562 懒导出
    if name in _CLIENT_EXPORTS:
        from shepherd.mcp import client, config

        module = config if name in ("MCPSettings", "parse_mcp_config") else client
        return getattr(module, name)
    raise AttributeError(f"module 'shepherd.mcp' has no attribute {name!r}")


from shepherd.mcp.identity import Session, resolve_session  # noqa: F401
from shepherd.mcp.kernel import KernelClient, ToolError  # noqa: F401
from shepherd.mcp.tools import TOOLS, call_tool, tool_specs  # noqa: F401

__all__ = [
    "Session",
    "resolve_session",
    "KernelClient",
    "ToolError",
    "TOOLS",
    "call_tool",
    "tool_specs",
]
