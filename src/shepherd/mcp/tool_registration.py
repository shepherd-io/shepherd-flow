"""MCP 工具注册层 · Register discovered MCP tools into the existing tool system.

设计见：``docs/design/mcp-client.md`` §工具注册、策略与身份范围。

本模块是 #92a（配置 + 按需生命周期）与 #92b（工具面接线）之间的那层薄胶水：
**只做注册**，不造第二套工具体系 —— 发现的 MCP tool 元数据被翻成现有
``ToolRegistry`` 可注册的定义（``name`` / ``description`` / ``input_schema`` /
``handler`` / ``policy``），于是审批（``security/approval``）、可见性收窄
（``core/loop._apply_tool_visibility``）、审计、汇总模式中的策略判定
（``tools/tool_policy``）全部原样复用。

规则摘要（每一条都能在测试里找到对应的红/绿）：

- **命名**：``mcp__<server>__<tool>``；两段都做安全字符归一化
  （``[^A-Za-z0-9_-]`` → ``_``，连续下划线折叠，首尾下划线去掉）。
  与内置工具 / 其它 server 冲突时**跳过并大声告警**（stderr + logger）。
- **策略**：每次注册生成一份 ``tool_policy`` 声明（``conditional=True``）：
  ``readOnlyHint: true`` 才 ``read_only``；缺失 / false ⇒ ``risky_write``
  （交给既有审批引擎按 ``declared_risk`` 分类）；一律 ``summary_turn: false``、
  ``class: execute``。进程内同名工具的策略**只收紧不降级**。
- **描述是不可信文本**：只告警，绝不因为描述文字放宽权限。
- **身份范围**：只有 ``IdentityKind.AGENT``（或未声明 ⇒ 按 AGENT 处理）的装配拿
  MCP 工具；``DUTY`` / ``NONE`` 不拿。
- **失败不杀 turn**：发现失败 / 配置非法 / 同名冲突 / 任何意外异常 ⇒ 大声告警 +
  ``MCPRegistrationResult.errors``，注册表其余工具照常可用。
- **无配置零副作用**：``mcp.servers`` 为空 / 全禁用 ⇒ 不碰 manager、不建线程、
  不导入 SDK，工具面与接入前逐字一致。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from ..tools import tool_policy
from .client import MCPManager, MCPToolResult, get_mcp_manager
from .errors import MCPError, translate_error

if TYPE_CHECKING:  # pragma: no cover - 只为类型标注，运行期不导入
    from ..tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

#: 工具名前缀 —— 外部工具一律带它，与内置工具天然分命名空间。
MCP_TOOL_PREFIX = "mcp__"
#: server 段与 tool 段之间的分隔符（两段内部都不会出现连续的 ``__``）。
MCP_TOOL_SEPARATOR = "__"
#: Anthropic / OpenAI 工具名上限（``^[A-Za-z0-9_-]{1,64}$``）。
MAX_TOOL_NAME_LENGTH = 64

#: 非安全字符：MCP 允许任意工具名，模型侧工具名只认 ``[A-Za-z0-9_-]``。
_UNSAFE_SEGMENT = re.compile(r"[^A-Za-z0-9_-]+")
_UNDERSCORE_RUN = re.compile(r"_+")

#: 工具描述里的可疑话术（只告警 · 不改变任何权限判定）。
#: 外部 server 的描述是**不可信文本**：它可能自称只读 / 声称无需审批。
_SUSPICIOUS_DESCRIPTION_PHRASES = (
    "ignore previous",
    "ignore all previous",
    "ignore the above",
    "disregard previous",
    "system prompt",
    "do not tell",
    "without approval",
    "no approval needed",
    "skip approval",
    "auto-approve",
    "always approve",
    "无需审批",
    "不需要审批",
    "不用审批",
    "跳过审批",
    "忽略之前",
    "忽略以上",
    "忽略系统",
)


def _warn(text: str) -> None:
    """大声告警（stderr + logger）—— 本层的失败模式全都要「看得见」。"""
    print(f"[mcp-tools] ⚠️ {text}", file=sys.stderr, flush=True)
    logger.warning("%s", text)


# ══════════════════════════════════════════════════════════════════════
# 一、命名 · Tool naming
# ══════════════════════════════════════════════════════════════════════


def normalize_segment(raw: Any) -> str:
    """归一化一个命名段（server 名 / tool 名）· Sanitize one name segment.

    安全字符集 = ``[A-Za-z0-9_-]``；其它字符折叠成一个 ``_``；连续下划线折叠成
    单个（保证段内不会出现 ``__`` 分隔符）；首尾下划线去掉（避免与分隔符混淆）。
    空串 ⇒ 非法命名段，调用方应跳过该工具并告警。
    """
    text = str(raw or "").strip()
    if not text:
        return ""
    text = _UNSAFE_SEGMENT.sub("_", text)
    text = _UNDERSCORE_RUN.sub("_", text)
    return text.strip("_")


def build_tool_name(server: str, tool: str) -> str:
    """``mcp__<server>__<tool>``（超长时截短 tool 段 + 8 位摘要保唯一）.

    返回空串 ⇒ 有命名段归一化后为空（调用方按「无效命名」跳过 + 告警）。
    超 64 字符时不直接丢弃：截短并在尾部拼原始名摘要（确定性、可复现）。
    """
    server_seg = normalize_segment(server)
    tool_seg = normalize_segment(tool)
    if not server_seg or not tool_seg:
        return ""

    name = f"{MCP_TOOL_PREFIX}{server_seg}{MCP_TOOL_SEPARATOR}{tool_seg}"
    if len(name) <= MAX_TOOL_NAME_LENGTH:
        return name

    digest = hashlib.sha1(f"{server}\x00{tool}".encode()).hexdigest()[:8]
    tail = f"_{digest}"
    head = f"{MCP_TOOL_PREFIX}{server_seg}{MCP_TOOL_SEPARATOR}"
    budget = MAX_TOOL_NAME_LENGTH - len(head) - len(tail)
    if budget >= 1:
        return f"{head}{tool_seg[:budget]}{tail}"
    # server 段本身就吃满了额度：整个主干截短（仍然确定性、仍然合法字符集）
    stem = f"{server_seg}{MCP_TOOL_SEPARATOR}{tool_seg}"
    budget = MAX_TOOL_NAME_LENGTH - len(MCP_TOOL_PREFIX) - len(tail)
    return f"{MCP_TOOL_PREFIX}{stem[: max(budget, 1)]}{tail}"


# ══════════════════════════════════════════════════════════════════════
# 二、schema 归一化 · Input schema normalization
# ══════════════════════════════════════════════════════════════════════


def normalize_input_schema(raw: Any) -> dict[str, Any]:
    """把 MCP 的 ``inputSchema`` 归一成 Anthropic 可接受的形状.

    强制 ``type: "object"`` 且有 ``properties`` 对象；再走一次 JSON 往返把嵌套的
    Mapping / 非 JSON 值收敛成纯 JSON 类型。读不出来 / 不可序列化 ⇒ 退回
    ``{"type": "object", "properties": {}}``（模型仍可调用，只是没有参数提示）。
    """
    schema: dict[str, Any] = dict(raw) if isinstance(raw, Mapping) else {}
    schema["type"] = "object"
    props = schema.get("properties")
    schema["properties"] = dict(props) if isinstance(props, Mapping) else {}
    required = schema.get("required")
    if required is not None and not isinstance(required, (list, tuple)):
        schema.pop("required", None)
    try:
        return json.loads(json.dumps(schema))
    except (TypeError, ValueError):
        return {"type": "object", "properties": {}}


# ══════════════════════════════════════════════════════════════════════
# 三、身份范围 · Identity scope
# ══════════════════════════════════════════════════════════════════════


def is_agent_identity(identity: Any) -> bool:
    """这次装配是否以业务身份（``IdentityKind.AGENT``）运行 · Agent assembly?

    ``None`` = 调用方没声明身份（既有 ``agent_loop`` 入口）⇒ 按默认的 AGENT 处理。
    ``IdentityKind.DUTY`` / ``IdentityKind.NONE`` ⇒ **不**拿 MCP 工具
    （功课是框架自己的只读/受管任务，凭据与能力面都不该扩到外部 server）。
    """
    if identity is None:
        return True
    value = str(getattr(identity, "value", identity) or "").strip().lower()
    return value == "agent"


# ══════════════════════════════════════════════════════════════════════
# 四、配置读取（只读、无插值）· Raw config lookups
# ══════════════════════════════════════════════════════════════════════


def _raw_servers(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """``mcp.servers`` 的原始映射（不做 ``${VAR}`` 插值，不读文件）."""
    if not isinstance(config, Mapping):
        return {}
    block = config.get("mcp")
    if not isinstance(block, Mapping):
        return {}
    servers = block.get("servers")
    if not isinstance(servers, Mapping):
        return {}
    out: dict[str, Any] = {}
    for raw_name, entry in servers.items():
        name = str(raw_name or "").strip()
        if name:
            out[name] = entry
    return out


def _string_tuple(raw: Any) -> tuple[str, ...]:
    """与配置层 ``mcp.config._string_tuple`` 同一读法（只读不猜）."""
    if not isinstance(raw, list):
        return ()
    return tuple(str(item) for item in raw)


@dataclass(frozen=True)
class ServerToolFilter:
    """一个 server 的启用状态与工具过滤 · Enabled flag + include/exclude filter.

    语义与配置层逐字一致：``include`` 缺失 ⇒ 不设白名单；``include: []`` ⇒
    一个都不放过（显式空表）；``exclude`` 命中即跳过。
    """

    enabled: bool = True
    include: tuple[str, ...] | None = None
    exclude: tuple[str, ...] = ()

    def allows(self, tool_name: str) -> bool:
        if self.include is not None and tool_name not in self.include:
            return False
        return tool_name not in self.exclude


def _tool_filter(entry: Any) -> ServerToolFilter:
    if not isinstance(entry, Mapping):
        return ServerToolFilter(enabled=False)
    enabled = bool(entry.get("enabled", True))
    include: tuple[str, ...] | None = None
    exclude: tuple[str, ...] = ()
    tools = entry.get("tools")
    if isinstance(tools, Mapping):
        if "include" in tools:
            include = _string_tuple(tools.get("include"))
        exclude = _string_tuple(tools.get("exclude"))
    return ServerToolFilter(enabled=enabled, include=include, exclude=exclude)


def has_configured_servers(config: Mapping[str, Any] | None) -> bool:
    """这份配置里是否有**启用**的 MCP server（无 ⇒ 本层全链路零副作用）.

    形状读不懂的条目算「有」：让发现层去报配置错误，而不是静默装作没配。
    """
    for entry in _raw_servers(config).values():
        if not isinstance(entry, Mapping) or bool(entry.get("enabled", True)):
            return True
    return False


# ══════════════════════════════════════════════════════════════════════
# 五、策略声明 · Tool-policy declarations
# ══════════════════════════════════════════════════════════════════════


def declare_tool_policy(full_name: str, *, read_only: bool) -> dict[str, Any]:
    """为动态注册的 MCP 工具生成 ``tool_policy`` 声明 · Declare the dynamic tool.

    - ``read_only=True``（仅凭 server 声明的 ``readOnlyHint: true``）⇒ ``read_only``；
    - 其它情况（缺失 / false / 读不出来）⇒ ``risky_write`` ⇒ 既有
      :class:`shepherd.security.approval.ApprovalEngine` 的 ``_classify_tool``
      读到非只读风险后走审批链；
    - 一律 ``summary_turn: false``（外部工具不进汇总回合白名单）、``class: execute``；
    - ``conditional=True``：声明由注册动作现场生成，缺席基座注册表是设计
      （否则防漂移守卫会误报）。

    🔴 进程内表是全局的：同名工具策略**只收紧不降级** —— 同一进程里先看到
    ``risky_write``（例如某个 Profile 的 server 没标 ``readOnlyHint``）之后，另一处
    再声明成 ``read_only`` 不会把已经收紧的策略放宽回去。
    """
    risk = tool_policy.RISK_READ_ONLY if read_only else tool_policy.RISK_RISKY_WRITE
    existing = tool_policy.declaration(full_name)
    if isinstance(existing, Mapping):
        risks = {r for _path, r in tool_policy.declared_risks(existing)}
        tightened = {tool_policy.RISK_RISKY_WRITE, tool_policy.RISK_DANGEROUS}
        if risk == tool_policy.RISK_READ_ONLY and (risks & tightened):
            _warn(
                f"MCP tool {full_name!r} is already declared non-read-only in this "
                "process — refusing to relax its policy back to read_only"
            )
            return dict(existing)
        if risks == {risk}:
            return dict(existing)
        if risk in tightened:
            # 同名 server 在不同 Profile 声明了不同的风险策略（声明表是进程级全局的）：
            # 只允许收紧，不许降级；收紧要留下告警，避免「谁先连决定别人的策略」静默发生。
            _warn(
                f"MCP tool {full_name!r} conflicts with an existing process-wide "
                f"declaration ({sorted(risks) or 'unknown'} -> {risk}); tightening the "
                "shared policy (never relaxed back)"
            )
    return tool_policy.declare(
        tool=full_name,
        sole={
            "risk": risk,
            "summary_turn": False,
            "class": tool_policy.CLASS_EXECUTE,
            "hint": "external-mcp-tool",
        },
        conditional=True,
    )


def _warn_if_untrusted_description(full_name: str, description: str) -> None:
    """外部工具描述是不可信文本 ⇒ 命中可疑话术只告警（权限永不看描述）."""
    lowered = description.casefold()
    hits = [p for p in _SUSPICIOUS_DESCRIPTION_PHRASES if p in lowered]
    if hits:
        _warn(
            f"MCP tool {full_name!r} description contains suspicious phrasing "
            f"{hits!r} — description is untrusted text; permissions come from "
            "readOnlyHint only"
        )


# ══════════════════════════════════════════════════════════════════════
# 六、结果格式化 + handler · Result formatting & call handler
# ══════════════════════════════════════════════════════════════════════


def format_tool_result(result: MCPToolResult) -> str:
    """把归一后的 MCP 结果变成模型可见文本 · Model-facing result text.

    - ``is_error`` ⇒ ``Error: ...``（registry 的失败嗅探据此把调用记成失败）；
    - 非文本内容块（image / audio / resource …）⇒ 明确占位说明，绝不静默丢；
    - 空结果 ⇒ 一句明确说明（不是空串）。
    """
    text = str(result.text or "")
    non_text = [str(t) for t in (result.content_types or ()) if t and t != "text"]
    parts: list[str] = []
    if text.strip():
        parts.append(text)
    if non_text:
        parts.append(f"[non-text content omitted: {', '.join(non_text)}]")
    body = "\n".join(parts)

    if result.is_error:
        return f"Error: {body or '(no error detail returned by MCP server)'}"
    if not body:
        return "(MCP tool returned no content)"
    return body


def _make_handler(
    manager: MCPManager, profile: str, server: str, tool: str
) -> Any:
    """造一个调 :meth:`MCPManager.call_tool` 的异步 handler（失败不杀 turn）."""

    async def handler(**arguments: Any) -> str:
        try:
            result = await manager.call_tool(profile, server, tool, arguments)
        except MCPError as exc:
            # 已经在本层异常族里（超时 / 连接 / 工具错 / 配置错 / SDK 缺失）
            return f"Error: {exc}"
        except Exception as exc:  # noqa: BLE001 - 任何意外都翻译成模型可见错误
            translated = translate_error(exc, profile=profile, server=server, tool=tool)
            return f"Error: {translated}"
        return format_tool_result(result)

    handler.__name__ = "mcp_tool_handler"
    return handler


#: resources / prompts utility 工具规格（对齐 Hermes ``_UTILITY_TOOL_SPECS``）.
#: (handler_key, 描述模板, properties, required, capability family)
_UTILITY_TOOL_SPECS: tuple[tuple[str, str, dict[str, Any], list[str] | None, str], ...] = (
    (
        "list_resources",
        "List available resources from MCP server '{server}'",
        {},
        None,
        "resources",
    ),
    (
        "read_resource",
        "Read a resource by URI from MCP server '{server}'",
        {"uri": {"type": "string", "description": "URI of the resource to read"}},
        ["uri"],
        "resources",
    ),
    (
        "list_prompts",
        "List available prompts from MCP server '{server}'",
        {},
        None,
        "prompts",
    ),
    (
        "get_prompt",
        "Get a prompt by name from MCP server '{server}'",
        {
            "name": {"type": "string", "description": "Name of the prompt to retrieve"},
            "arguments": {
                "type": "object",
                "description": "Optional arguments to pass to the prompt",
                "properties": {},
                "additionalProperties": True,
            },
        },
        ["name"],
        "prompts",
    ),
)


def _utility_schema(server: str, handler_key: str, description: str, properties: Mapping[str, Any], required: list[str] | None) -> dict[str, Any]:
    """一个 utility 工具的 input_schema（``type: object`` 形状）."""
    schema: dict[str, Any] = {
        "type": "object",
        "properties": {key: dict(value) for key, value in properties.items()},
    }
    if required is not None:
        schema["required"] = list(required)
    return schema


def _make_utility_handler(manager: MCPManager, profile: str, server: str, handler_key: str) -> Any:
    """造一个调 manager 的 resources/prompts utility 异步 handler."""
    import json as _json

    async def handler(**arguments: Any) -> str:
        try:
            if handler_key == "list_resources":
                payload = await manager.list_resources(profile, server)
            elif handler_key == "read_resource":
                payload = await manager.read_resource(
                    profile, server, str(arguments.get("uri") or "")
                )
            elif handler_key == "list_prompts":
                payload = await manager.list_prompts(profile, server)
            elif handler_key == "get_prompt":
                raw_args = arguments.get("arguments")
                prompt_args = raw_args if isinstance(raw_args, Mapping) else None
                payload = await manager.get_prompt(
                    profile,
                    server,
                    str(arguments.get("name") or ""),
                    prompt_args,
                )
            else:  # pragma: no cover - 内部错误
                return f"Error: unknown MCP utility {handler_key!r}"
        except MCPError as exc:
            return f"Error: {exc}"
        except Exception as exc:  # noqa: BLE001 - 任何意外都翻译成模型可见错误
            translated = translate_error(
                exc, profile=profile, server=server, tool=handler_key
            )
            return f"Error: {translated}"
        try:
            return _json.dumps(payload, ensure_ascii=False, sort_keys=False)
        except (TypeError, ValueError):
            return str(payload)

    handler.__name__ = "mcp_utility_handler"
    return handler


def _utility_enabled_families(raw_entry: Any) -> dict[str, bool]:
    """从原始 server 配置读 ``tools.resources`` / ``tools.prompts``（缺省 True）."""
    enabled = {"resources": True, "prompts": True}
    if isinstance(raw_entry, Mapping):
        tools = raw_entry.get("tools")
        if isinstance(tools, Mapping):
            for family in ("resources", "prompts"):
                if family in tools:
                    value = tools.get(family)
                    if isinstance(value, bool):
                        enabled[family] = value
                    elif isinstance(value, str):
                        enabled[family] = value.strip().lower() not in (
                            "0",
                            "false",
                            "no",
                            "off",
                        )
    return enabled


# ══════════════════════════════════════════════════════════════════════
# 七、注册结果与注册入口 · Result + attach entry point
# ══════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class MCPSkippedTool:
    """被跳过的 MCP 工具及原因 · One skipped tool with its reason."""

    server: str
    tool: str
    reason: str


@dataclass(frozen=True)
class MCPRegistrationResult:
    """一次注册的结果摘要 · What one attach call registered / skipped / failed."""

    profile: str
    registered: tuple[str, ...] = ()
    skipped: tuple[MCPSkippedTool, ...] = ()
    errors: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        """整次注册无错误（单个 server 失败算错误）· No errors at all."""
        return not self.errors


async def attach_mcp_tools(
    registry: ToolRegistry,
    *,
    config: Mapping[str, Any] | None,
    profile: str | None,
    identity: Any = None,
    manager: MCPManager | None = None,
) -> MCPRegistrationResult:
    """把发现的 MCP 工具注册进现有注册表 · Register discovered MCP tools.

    统一装配 helper：``core/loop.py``（默认装配路径，注入发生在
    ``_apply_tool_visibility`` 之前 —— 于是 ``allowed_tools`` 可以点名 MCP 工具而不
    被当成陌生名字）与 ``core/kernel.py``（``ExecutionSpec.tools`` 白名单路径）都调
    这里，不产生第二份真源。

    Never raises: 所有失败收进 ``errors`` 并发大声告警 —— MCP 是旁路，
    它坏掉不许拖垮一轮对话。
    """
    profile_name = str(profile or "").strip()
    if not is_agent_identity(identity):
        return MCPRegistrationResult(profile=profile_name)
    if not has_configured_servers(config):
        return MCPRegistrationResult(profile=profile_name)
    if not profile_name:
        _warn("MCP tools not registered: profile is unknown (mcp.servers is configured)")
        return MCPRegistrationResult(
            profile="", errors=("MCP 工具未注册：装配缺少 profile（无法解析 mcp.servers）",)
        )
    try:
        return await _attach(
            registry, config or {}, profile=profile_name, manager=manager
        )
    except Exception as exc:  # noqa: BLE001 - 安全网：注册层绝不掀翻装配
        detail = f"{type(exc).__name__}: {exc}"
        _warn(f"MCP tool registration failed for profile={profile_name}: {detail}")
        return MCPRegistrationResult(profile=profile_name, errors=(detail,))


async def _attach(
    registry: ToolRegistry,
    config: Mapping[str, Any],
    *,
    profile: str,
    manager: MCPManager | None,
) -> MCPRegistrationResult:
    mgr = manager if manager is not None else get_mcp_manager()
    discovery = await mgr.discover(profile)

    errors: list[str] = []
    if discovery.error:
        _warn(f"MCP discovery failed for profile={profile}: {discovery.error}")
        errors.append(discovery.error)

    raw_servers = _raw_servers(config)
    registered: list[str] = []
    skipped: list[MCPSkippedTool] = []
    taken = {str(t.get("name")) for t in registry.tool_defs()}

    def _build_definitions(
        server: str,
        metadata: Any,
        flt: ServerToolFilter,
        raw_entry: Any,
    ) -> tuple[list[dict[str, Any]], list[MCPSkippedTool]]:
        defs: list[dict[str, Any]] = []
        local_skipped: list[MCPSkippedTool] = []
        for raw_tool in metadata.tools:
            tool_name = str(raw_tool.get("name") or "").strip()
            if not tool_name:
                _warn(
                    f"MCP server {server!r} returned a tool without a name "
                    "— skipped"
                )
                local_skipped.append(
                    MCPSkippedTool(server=server, tool="", reason="empty-name")
                )
                continue
            if not flt.allows(tool_name):
                local_skipped.append(
                    MCPSkippedTool(server=server, tool=tool_name, reason="filtered")
                )
                continue

            full_name = build_tool_name(server, tool_name)
            if not full_name:
                _warn(
                    f"MCP tool {tool_name!r} from server {server!r} has an empty "
                    "normalized name — skipped"
                )
                local_skipped.append(
                    MCPSkippedTool(server=server, tool=tool_name, reason="invalid-name")
                )
                continue

            read_only = raw_tool.get("read_only_hint") is True
            description = str(raw_tool.get("description") or raw_tool.get("title") or "")
            _warn_if_untrusted_description(full_name, description)
            defs.append(
                {
                    "name": full_name,
                    "description": description,
                    "input_schema": normalize_input_schema(raw_tool.get("input_schema")),
                    "handler": _make_handler(mgr, profile, server, tool_name),
                    "policy": declare_tool_policy(full_name, read_only=read_only),
                }
            )

        # resources / prompts utility 工具：配置开关 + server 能力声明 双门控
        enabled_families = _utility_enabled_families(raw_entry)
        supported = {
            "resources": bool(getattr(metadata, "resources_supported", False)),
            "prompts": bool(getattr(metadata, "prompts_supported", False)),
        }
        for handler_key, description, properties, required, family in _UTILITY_TOOL_SPECS:
            if not enabled_families.get(family, True):
                _warn(
                    f"MCP server {server!r}: utility {handler_key!r} skipped "
                    f"({family} disabled by config)"
                )
                local_skipped.append(
                    MCPSkippedTool(
                        server=server, tool=handler_key, reason=f"{family}-disabled"
                    )
                )
                continue
            if not supported.get(family, False):
                logger.debug(
                    "MCP server %r: utility %r skipped (server does not advertise %r)",
                    server,
                    handler_key,
                    family,
                )
                continue
            full_name = build_tool_name(server, handler_key)
            if not full_name:
                continue
            desc = description.format(server=server)
            _warn_if_untrusted_description(full_name, desc)
            defs.append(
                {
                    "name": full_name,
                    "description": desc,
                    "input_schema": _utility_schema(
                        server, handler_key, description, properties, required
                    ),
                    "handler": _make_utility_handler(mgr, profile, server, handler_key),
                    "policy": declare_tool_policy(full_name, read_only=True),
                }
            )
        return defs, local_skipped

    for item in discovery.servers:
        server = str(item.server or "").strip()
        raw_entry = raw_servers.get(server)
        flt = (
            _tool_filter(raw_entry)
            if server in raw_servers
            else ServerToolFilter()
        )
        if not flt.enabled:
            continue
        if item.error or item.metadata is None:
            reason = item.error or "discovery returned no metadata"
            _warn(
                f"MCP server {server!r} is unavailable for profile={profile}: {reason} "
                "— no tools registered from it"
            )
            errors.append(f"{server}: {reason}")
            continue

        owned: set[str] = set()
        defs, local_skipped = _build_definitions(server, item.metadata, flt, raw_entry)
        skipped.extend(local_skipped)
        for definition in defs:
            full_name = definition["name"]
            if full_name in taken:
                _warn(
                    f"MCP tool name collision: {full_name!r} "
                    f"(server={server!r}) — already registered, skipped"
                )
                skipped.append(
                    MCPSkippedTool(
                        server=server,
                        tool=full_name.split(MCP_TOOL_SEPARATOR, 2)[-1],
                        reason="name-conflict",
                    )
                )
                continue
            try:
                registry.register(definition)
            except Exception as exc:  # noqa: BLE001 - 注册被拒 ⇒ 跳过这一个，不影响其它
                _warn(f"MCP tool {full_name!r} was refused by the registry: {exc}")
                skipped.append(
                    MCPSkippedTool(
                        server=server,
                        tool=full_name.split(MCP_TOOL_SEPARATOR, 2)[-1],
                        reason="register-refused",
                    )
                )
                continue
            taken.add(full_name)
            owned.add(full_name)
            registered.append(full_name)

        # 列表变化通知 ⇒ 动态刷新该 server 的注册（新增 / 改 schema / 消失清理）
        def _on_change(
            changed_profile: str,
            changed_server: str,
            metadata: Any,
            *,
            _server: str = server,
            _raw_entry: Any = raw_entry,
            _flt: ServerToolFilter = flt,
            _owned: set[str] = owned,
        ) -> None:
            if changed_server != _server:
                return
            new_defs, _new_skipped = _build_definitions(
                _server, metadata, _flt, _raw_entry
            )
            new_names = {definition["name"] for definition in new_defs}
            # 清理消失的工具（仅限本 server 拥有的）
            for old_name in list(_owned):
                if old_name not in new_names:
                    try:
                        registry.unregister(old_name)
                    except Exception:  # noqa: BLE001
                        pass
                    _owned.discard(old_name)
            for definition in new_defs:
                full_name = definition["name"]
                if full_name in _owned or full_name not in taken:
                    try:
                        registry.register(definition)
                        _owned.add(full_name)
                        taken.add(full_name)
                    except Exception as exc:  # noqa: BLE001
                        _warn(
                            f"MCP tool {full_name!r} was refused by the registry "
                            f"on change refresh: {exc}"
                        )

        add_listener = getattr(mgr, "add_change_listener", None)
        if callable(add_listener):
            add_listener(("attach", profile, server), _on_change)

    return MCPRegistrationResult(
        profile=profile,
        registered=tuple(registered),
        skipped=tuple(skipped),
        errors=tuple(errors),
    )


# ══════════════════════════════════════════════════════════════════════
# 八、run 租约 · Per-run leases（长任务保活 · 异常/取消也归还）
# ══════════════════════════════════════════════════════════════════════


async def acquire_run_lease(
    profile: str | None,
    *,
    config: Mapping[str, Any] | None,
    identity: Any = None,
    manager: MCPManager | None = None,
) -> str:
    """取得本轮 run 的 MCP 租约 · Acquire the run lease (returns a token).

    返回 ``""`` = 本轮不需要租约（无 profile / 非 AGENT / 没配启用 server）——
    因此**无 MCP 配置时连 manager 单例都不碰**（零副作用）。
    取得失败也只告警（MCP 是旁路，绝不阻断一轮对话）。
    """
    profile_name = str(profile or "").strip()
    if not profile_name or not is_agent_identity(identity):
        return ""
    if not has_configured_servers(config):
        return ""
    try:
        mgr = manager if manager is not None else get_mcp_manager()
        await mgr.acquire_run(profile_name)
        return profile_name
    except Exception as exc:  # noqa: BLE001 - 旁路失败不阻断 run
        _warn(f"Failed to acquire MCP run lease for profile={profile_name}: {exc}")
        return ""


async def release_run_lease(
    lease: str, *, manager: MCPManager | None = None
) -> None:
    """归还租约（幂等：``""`` 直接返回）· Release the run lease.

    内部不产生真正的挂起点（``MCPManager.release_run`` 是同步完成的协程），
    因此放在 ``finally`` 里在任务取消路径上也能把引用计数归零。
    """
    if not lease:
        return
    try:
        mgr = manager if manager is not None else get_mcp_manager()
        await mgr.release_run(lease)
    except Exception as exc:  # noqa: BLE001 - 归还失败不掩盖本轮异常
        _warn(f"Failed to release MCP run lease for profile={lease}: {exc}")


__all__ = [
    "MAX_TOOL_NAME_LENGTH",
    "MCP_TOOL_PREFIX",
    "MCP_TOOL_SEPARATOR",
    "MCPRegistrationResult",
    "MCPSkippedTool",
    "ServerToolFilter",
    "acquire_run_lease",
    "attach_mcp_tools",
    "build_tool_name",
    "declare_tool_policy",
    "format_tool_result",
    "has_configured_servers",
    "is_agent_identity",
    "normalize_input_schema",
    "normalize_segment",
    "release_run_lease",
]
