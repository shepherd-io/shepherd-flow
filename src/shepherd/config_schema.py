"""配置键的元数据表 · Per-key metadata for the configuration surface.

设计：``docs/design/configuration.md`` §2.1（事实模型）/ §2.2（生效语义）/
§2.4（权限边界）。本模块只承载**无法从代码推导**的元数据：

- ``type`` / ``optional`` / ``enum`` / ``min`` / ``max`` —— 取值约束
- ``reload`` / ``processes`` —— 生效语义（四态，见 :data:`RELOAD_STATES`）
- ``writable_by`` —— 写权限护栏（三档，见 :data:`WRITABLE_BY`）
- ``deprecated`` / ``alias_of`` —— 弃用与别名

🔴 **不存默认值**（``KeySpec`` 没有 ``default`` 字段）：默认值只在
``config_loader.DEFAULT_CONFIG``。第二份默认值就是下一次漂移的种子 ——
``tests/test_config_schema.py`` 对此有断言。

🔴 **不存消费者行号**：消费者由 ``scripts/gen-config-table.py`` 扫描生成
（``docs/design/configuration-facts.md``），人工登记的行号必然漂移。
本模块里的 ``note`` 只写**判据**（为什么是 live / 为什么是死键），不写易腐的行号清单。

``reload`` 四态（``docs/design/configuration.md`` §2.2）:

- ``startup`` —— 进程启动读一次，改了要重启（模块导入期读进变量 / 构造期传入）
- ``live``    —— 每次调用现读（经 ``load_config_value`` / ``load_feature_flag``，
  或消费方每次现读 loader —— loader 无缓存 ⇒ 写文件即生效）
- ``process`` —— 只对某个进程生效（必须同时声明 ``processes``）
- ``never``   —— 死键：改了不生效（改了也白改，必须能被表达出来）
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from .providers.provider_dialect import REASONING_EFFORT_VALUES

# ── 枚举 · Enumerations ───────────────────────────────────────

#: 生效语义四态 · The four reload states (``docs/design/configuration.md`` §2.2).
ReloadState = Literal["startup", "live", "process", "never"]
RELOAD_STATES: frozenset[str] = frozenset({"startup", "live", "process", "never"})

#: 写权限三档 · The three write tiers (``docs/design/configuration.md`` §2.4).
#: 🔴 这是**护栏**，不是鉴权：同 UID 下 CLI 拦不住有意越权，价值在「误触被挡、
#: 越权留痕」。真正的边界在单元 ``EnvironmentFile`` 权限 / 审批引擎 / 工具执行层。
WritableBy = Literal["agent", "human", "none"]
WRITABLE_BY_TIERS: frozenset[str] = frozenset({"agent", "human", "none"})

#: 合法类型名 · Canonical type names used by :attr:`KeySpec.type`.
TYPE_NAMES: frozenset[str] = frozenset(
    {"str", "int", "float", "bool", "list", "dict", "null"}
)

#: 凭据类键名片段 · Credential-ish key fragments（**唯一真源**）.
#: 三处共用：``profile_cli/set.py``（拒写明文 / 报错分流）、``profile_cli/facts.py``
#: （读面脱敏）、``scripts/install.sh`` 的 doctor ``C11 明文凭据``（扫 profile.yaml）。
#: 别处再抄一份词表 = 三处判据漂移。
#:
#: 🔴 这是**最宽**的判据（含引用键 ``*_env``）：``set`` 与 doctor 要的是「这个键属不属于
#: 凭据面」。**读面脱敏用更窄的** :func:`is_secret_value_key` —— 引用键的值是变量名，
#: 不是密钥，抹掉它只会让排障时看不出「去哪个变量取 key」。
CREDENTIAL_KEY_WORDS: tuple[str, ...] = (
    "token",
    "secret",
    "api_key",
    "apikey",
    "password",
    "passwd",
    "private_key",
    "credential",
)

#: 「值即密钥」的键的引用后缀 · The reference suffix (``app_id_env`` / ``flute_token_env``).
#: 带这个后缀的键，值是**变量名**；值本身在 ``profile.env`` / ``shared.env``。
SECRET_REFERENCE_SUFFIX = "_env"

#: 豁免命名空间 · Exempt namespaces（§2.1「豁免命名空间集中成一个常量」）.
#: 这些路径**不做** UNKNOWN_KEY 判定：由 Profile / 平台 / 部署者自管。
#: ``deployment.<platform>.`` 的 ``<platform>`` 是**单个**路径段（``deployment.gateway_mode``
#: 不在豁免内 —— 它有内置默认与校验规则）。
EXEMPT_PREFIXES: tuple[str, ...] = (
    "profile.",
    "providers.",
    "deployment.<platform>.",
    "custom.",
    "x-",
    # MCP server 名是 Profile 自定的动态命名空间（``mcp.servers.<name>.<field>``）：
    # 字段结构由 ``mcp/config.py::check_mcp_config`` 校验并挂进 validate，
    # 这里只负责「别让 UNKNOWN_KEY 把合法的 server 条目判成未知键」。
    "mcp.servers.",
)

#: 环境变量覆盖前缀（L4）· Environment-override prefix.
ENV_OVERRIDE_PREFIX = "SHEPHERD_OVERRIDE_"


# ── 键规格 · Key spec ─────────────────────────────────────────

@dataclass(frozen=True)
class KeySpec:
    """一个配置叶子键的元数据 · Metadata for one config leaf key.

    🔴 没有 ``default``：默认值唯一真源是 ``DEFAULT_CONFIG``。
    """

    #: 合法类型（可多选：``("int", "null")`` = 可空整数）· Allowed type name(s).
    type: str | tuple[str, ...] = "str"
    #: 内置默认里**不存在**、但合法的键（缺省由消费方容错）· Absent from
    #: ``DEFAULT_CONFIG`` by design; the consumer tolerates absence.
    optional: bool = False
    #: 取值闭集（非空 ⇒ 只允许这些值）· Closed value set, if any.
    enum: tuple[Any, ...] | None = None
    #: 数值下限 / 上限（含端点；仅数值类型有意义）· Inclusive numeric bounds.
    min: float | int | None = None
    max: float | int | None = None
    #: 生效语义（四态）· Reload semantics.
    reload: ReloadState = "startup"
    #: ``reload == "process"`` 时必填：只对哪些进程生效 · Process scope.
    processes: tuple[str, ...] | None = None
    #: 写权限档（护栏，不是鉴权）· Write tier (guard rail, not authz).
    writable_by: WritableBy = "agent"
    #: 已弃用（读兼容，``validate`` 告警）· Deprecated key.
    deprecated: bool = False
    #: 新名的点分路径（``deprecated`` 时给出替换目标）· Replacement path.
    #: 🔴 这是**值别名**：新键承担同一份值，读面装配时旧值顶替新键（见
    #: :func:`shepherd.profile_cli.facts.build_fact`）。**值语义变了**的替换不要用它，
    #: 用 :attr:`replaced_by` —— 否则读面会把旧值当成新键的值来报。
    alias_of: str | None = None
    #: 语义替换：新键**代替**本键，但两者值语义不同（如「明文令牌」→「环境变量引用」）。
    #: 与 ``alias_of`` 互斥；不参与值装配，只在读面把「已弃用 → 新名」说清楚。
    replaced_by: str | None = None
    #: 判据备注：**为什么**是这个 ``reload``（不写易腐的行号清单）.
    note: str = ""

    @property
    def types(self) -> tuple[str, ...]:
        """类型名的有序元组（单值与多值统一形态）· Type names as a tuple."""
        return (self.type,) if isinstance(self.type, str) else tuple(self.type)


def _S(type_: str | tuple[str, ...], **kwargs: Any) -> KeySpec:
    """构造 :class:`KeySpec` 的简写 · Terse constructor for the table below."""
    return KeySpec(type=type_, **kwargs)


# ── 类型判据 · Type matching ──────────────────────────────────

def matches_type(value: Any, spec: KeySpec) -> bool:
    """``value`` 是否符合 ``spec`` 的类型约束（**唯一实现**，loader 与测试共用）.

    - ``bool`` 不算 ``int``（Python 里 ``True == 1``，配置面上不允许这种混淆）
    - ``int`` 算 ``float``（``temperature: 1`` 是合法浮点）
    - ``null`` 只匹配 ``None``
    """
    if value is None:
        return "null" in spec.types
    for name in spec.types:
        if name == "bool" and isinstance(value, bool):
            return True
        if name == "int" and isinstance(value, int) and not isinstance(value, bool):
            return True
        if (
            name == "float"
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            return True
        if name == "str" and isinstance(value, str):
            return True
        if name == "list" and isinstance(value, list):
            return True
        if name == "dict" and isinstance(value, dict):
            return True
    return False


# ── 豁免命名空间判据 · Exempt-namespace predicate ──────────────

def is_exempt(path: str) -> bool:
    """``path`` 是否落在豁免命名空间（§2.1）.

    ``deployment.<platform>.`` 按**单段**匹配：``deployment.feishu.app_id_env`` 豁免，
    ``deployment.gateway_mode`` 与 ``deployment.cron_enabled`` 不豁免。
    """
    dotted = (path or "").strip()
    if not dotted:
        return False
    for prefix in EXEMPT_PREFIXES:
        if prefix == "deployment.<platform>.":
            parts = dotted.split(".")
            if len(parts) >= 3 and parts[0] == "deployment" and parts[1]:
                return True
            continue
        if dotted.startswith(prefix) and len(dotted) > len(prefix):
            return True
    return False


def _credential_segments(path: str) -> tuple[str, ...]:
    """把键路径拆成**词段**，并对 ``*_env`` 段额外产出剥后缀的形态.

    为什么不是子串匹配：``model.max_tokens`` 里含 ``token``，但它是**预算数字**，
    不是密钥。子串匹配会把它当凭据 ⇒ 读面把 8192 抹成 ``***``、doctor 对干净实例
    误报明文凭据。判据按 ``.`` 分段、段内按 ``_`` 关系比对（``flute_token`` =
    ``flute`` + ``token``），并且**引用键命中时剥掉 ``_env`` 再比**（``flute_token_env``
    ⇒ ``flute_token``），这样「引用键属凭据面」与「值不是密钥」两件事仍然分得开。
    """
    segments: list[str] = []
    for raw in (path or "").lower().split("."):
        segment = raw.strip()
        if not segment:
            continue
        segments.append(segment)
        if segment.endswith(SECRET_REFERENCE_SUFFIX):
            stem = segment[: -len(SECRET_REFERENCE_SUFFIX)]
            if stem:
                segments.append(stem)
    return tuple(segments)


def _is_credential_segment(segment: str) -> bool:
    """单个词段是否是凭据词（整段相等，或以 ``_<词>`` 结尾）."""
    return any(
        segment == word or segment.endswith("_" + word) for word in CREDENTIAL_KEY_WORDS
    )


def is_credential_key(path: str) -> bool:
    """``path`` 是否属于凭据面 · Does this key belong to the credential surface?

    判据只有键名（:data:`CREDENTIAL_KEY_WORDS`）。**``*_env`` 引用键同样命中** ——
    「凭据面」是比「值即密钥」更宽的概念：``set`` 不许任何人往 ``profile.yaml`` 里写
    凭据面的**明文值**，doctor 要扫的也是这一整片。

    匹配是**词段级**的（见 :func:`_credential_segments`）：``model.max_tokens``
    是预算数字，不是凭据面。

    读面脱敏**不要**用它，用更窄的 :func:`is_secret_value_key`。
    """
    return any(_is_credential_segment(seg) for seg in _credential_segments(path))


def is_secret_value_key(path: str) -> bool:
    """``path`` 的值**本身就是密钥**吗（读面据此脱敏）· Is the value itself a secret?

    与 :func:`is_credential_key` 的差别只有一处，但那处很要紧：``*_env`` 是**引用**
    （值是变量名，例如 ``DEEPSEEK_API_KEY``），抹掉它只会让排障时看不出「这台机器
    到底去哪个变量取 key」—— 那恰恰是 ``get`` 最该回答的问题之一。

    - 脱敏：``flute_token`` / ``app_secret`` / ``*.api_key`` / ``*.password``
    - 不脱敏：``flute_token_env`` / ``app_secret_env`` / ``model.api_key_env`` / ``app_id``
    """
    return is_credential_key(path) and not (path or "").strip().endswith(
        SECRET_REFERENCE_SUFFIX
    )


# ── 可选项白名单 · Optional keys (absent from DEFAULT_CONFIG by design) ──
#
# 🔴 每一条都必须写明**消费方的容错位置**：为什么「没有这个键」也能正常工作。
# 没有容错证据的键不能进白名单 —— 否则「可选」就成了「没人读」的遮羞布。

OPTIONAL_KEY_WHITELIST: dict[str, str] = {
    "model.api_key_env": (
        "core/llm.py 缺省回退 SHEPHERD_API_KEY；config_validator._check_security_warnings "
        "缺省仅告警（不阻断）"
    ),
    "model.default": (
        "core/llm.py::LLM.from_merged_config 缺省即空串 ⇒ 抛 LLMError"
        "（内置默认不含模型名：不把部署信息写进默认值；缺 key 是硬失败，不静默换模型）"
    ),
    "role": (
        "security/roles.py::get_profile_role 缺省回退 ROLE_STANDARD"
        "（未声明 / 未知值一律不扩权，fail-closed）；deploy/profile_role.py 只补不覆盖"
    ),
    "model.base_url": (
        "providers/provider_dialect.py::resolve_base_url 回退 providers 注册表"
        "（providers.<id>.base_url）"
    ),
    "workspace.path": (
        "paths.py::get_workspace_path 运行时解析（SHEPHERD_WORKSPACE 可覆盖）；"
        "config_loader 模块头明示「workspace.path 不设内置默认」"
    ),
    "language": "process/ 执行体 resolve_body() 里语言缺省回退 \"zh\"（L264）",
    "developer_mode": "security/roles.py:197 只认显式 True，缺省即「非开发者模式」",
    "agent.handle_suffix": "identity.py:301 缺省回退空串（无后缀）",
    "hooks.pre_tool_call": "core/hooks.py 缺省即无钩子（Registry 为空 ⇒ 直通）",
    "hooks.post_tool_call": "core/hooks.py 缺省即无钩子（Registry 为空 ⇒ 直通）",
    "model.compress_threshold": (
        "deprecated：window.py::compression_policy 只在新键未被显式声明时回看它"
        "（provider 自身仍是 0.50 兜底）；新键为 context.compression.threshold"
    ),
    "model.context_length_verified": (
        "context/window.py::resolve_context_window 只认显式 True，缺省即「未核验」"
        "（走名单 / 族表 / 兜底告警）"
    ),
    "deployment.flute.flute_token_env": (
        "plugins/platforms/flute/__init__.py::_resolve_flute_token 缺省即「无显式令牌」"
        "⇒ 沿用运行期 _ensure_token（两键都缺时不硬失败，与接线前行为逐字一致）"
    ),
    "deployment.flute.flute_token": (
        "plugins/platforms/flute/__init__.py::_resolve_flute_token 缺省即「无明文令牌」"
        "（迁移后的常态；明文路径只为读兼容）"
    ),
}


# ── 键元数据表 · The metadata table ───────────────────────────
#
# 覆盖范围：``DEFAULT_CONFIG`` 的**每一个叶子键**（含内置 provider 条目 ——
# ``providers.*`` 是豁免命名空间，但内置条目仍登记，新增 provider 时须补一条，
# 这是「被看见」的机会）。白名单里的 ``optional`` 键另行登记（内置默认里没有）。
#
# ``reload`` 的判据：
#   live    —— 消费方经 load_config_value / load_feature_flag，或每次现读 loader
#   startup —— 模块导入期 / 构造期读进变量
#   never   —— 本仓 grep 零命中（死键；等 DEAD_CONFIG 基线复核）

CONFIG_SCHEMA: dict[str, KeySpec] = {
    # ── 提供商注册表 · Provider registry（豁免命名空间，内置条目登记）──
    "providers.deepseek.type": _S(
        "str", writable_by="human", note="providers.* 为动态命名空间（EXEMPT_PREFIXES）"
    ),
    "providers.deepseek.base_url": _S("str", writable_by="human", note="providers.* 动态命名空间"),
    "providers.deepseek.api_key_env": _S("str", writable_by="human", note="providers.* 动态命名空间"),
    "providers.doubao.type": _S("str", writable_by="human", note="providers.* 动态命名空间"),
    "providers.doubao.base_url": _S("str", writable_by="human", note="providers.* 动态命名空间"),
    "providers.doubao.api_key_env": _S("str", writable_by="human", note="providers.* 动态命名空间"),

    # ── 模型默认值 · Model defaults（能力与成本边界 ⇒ human）──
    "model.provider": _S("str", writable_by="human", note="core/llm.py 构造期解析 provider"),
    "model.context_length": _S(
        ("int", "null"), min=1, writable_by="human",
        note=(
            "内置默认 null（窗口是模型属性，不由框架编一个数）；"
            "消费方为 context/window.py::resolve_context_window ⇒ gateway/web 导入期解析"
        ),
    ),
    "model.context_length_verified": _S(
        "bool", optional=True, writable_by="human",
        note=(
            "人工核验标记；context/window.py::resolve_context_window 只认显式 true，"
            "为 true 时 validate 把窗口提示降为 info 并注明「人工声明」"
        ),
    ),
    "model.reasoning_effort": _S(
        "str", enum=REASONING_EFFORT_VALUES, reload="startup", writable_by="human",
        note=(
            "core/llm.py 构造期读；只有 GPT-6.x / DeepSeek V4.1 发送 "
            "reasoning_effort（DeepSeek none = 关闭 thinking），映射在 "
            "providers/provider_dialect.py；其余模型忽略"
        ),
    ),
    "model.max_tokens": _S(
        "int", min=1, writable_by="human",
        note="core/llm.py::_coerce_max_tokens 构造期读",
    ),
    "model.thinking_budget": _S(
        ("int", "null"), min=0, writable_by="human",
        note="core/llm.py 构造期读（null ⇒ 请求里不出现思考参数）",
    ),
    "model.max_retries": _S(
        "int", min=0, writable_by="human",
        note="core/llm.py 构造期读（额外重试次数；0 = 完全不重试，行为与改动前一致）",
    ),
    "model.retry_base_delay": _S(
        "float", min=0, writable_by="human",
        note="core/llm.py 构造期读（指数退避基数秒）",
    ),
    "model.retry_max_delay": _S(
        "float", min=0, writable_by="human",
        note="core/llm.py 构造期读（指数退避上限秒）",
    ),
    "model.timeout": _S(
        "float", min=0.1, writable_by="human",
        note="core/llm.py 构造期读（单次 HTTP 请求超时秒数）",
    ),
    "model.fallback": _S(
        "list", writable_by="human",
        note=(
            "core/llm.py 构造期读：同 provider / endpoint / api_key 下的 fallback "
            "模型 id 列表（主模型可重试错误耗尽重试预算后按序各尝试一次；显式 "
            "model= 调用不走 fallback）；providers/model_catalog.py 亦作候选来源"
        ),
    ),

    # ── 运行时默认值 · Runtime defaults（普通调参 ⇒ agent）──
    "runtime.max_turns": _S(
        "int", min=1, max=200, writable_by="agent",
        note="core/loop.py 每会话从合并配置取值（会话开始后不再变）",
    ),
    "runtime.closeout_turns": _S(
        "int", min=0, max=200, writable_by="agent",
        note="core/loop.py 每会话读（最后 N 轮不给工具，强制产出文本）",
    ),
    "runtime.length_continuation_max": _S(
        "int", min=0, writable_by="agent", note="core/loop.py 每会话读"
    ),
    "runtime.tool_result_max_chars": _S(
        "int", min=256, writable_by="agent",
        note="core/loop.py 每会话读（单个 tool_result 进入 messages 前的字符上限）",
    ),
    "runtime.max_parallel_tool_calls": _S(
        "int", min=1, max=32, writable_by="agent",
        note="core/loop.py 每轮调度读（并行工具组滚动池上限；1 = 串行）",
    ),
    "runtime.gateway_timeout": _S(
        "int", min=30, max=3600, writable_by="agent", note="gateway 启动期读"
    ),
    "runtime.streaming": _S(
        "bool", reload="never", writable_by="agent",
        note="本仓 grep 零命中（该死键待 DEAD_CONFIG 基线）",
    ),
    "runtime.clarify_timeout": _S(
        "int", min=0, reload="never", writable_by="agent",
        note="本仓 grep 零命中（clarify 工具不在本仓 ⇒ 该死键待复核）",
    ),
    "runtime.temperature": _S(
        ("float", "null"), reload="never", writable_by="agent",
        note="本仓 grep 零命中（该死键待 DEAD_CONFIG 基线）",
    ),
    "runtime.ack.mode": _S(
        "str", enum=("reaction", "text", "none"), writable_by="agent",
        note="gateway 启动期读（回执策略）",
    ),
    "runtime.ack.text_fallback": _S("bool", writable_by="agent", note="gateway 启动期读"),
    "runtime.ack.done_prefix": _S("bool", writable_by="agent", note="gateway/core.py 启动期读"),

    # ── 能力默认值 · Capabilities（工具面 = 能力边界 ⇒ human）──
    "capabilities.toolsets": _S(
        "list", reload="never", writable_by="human",
        note="本仓 grep 零命中（历史形状声明；工具面由 disabled_tools / enabled_tools 决定）",
    ),
    "capabilities.disabled_tools": _S(
        "list", writable_by="human",
        note=(
            "core/loop.py::_apply_tool_visibility 会话构造期读"
            "（可见性减法：默认全开，名单里的工具被切掉）"
        ),
    ),
    "capabilities.enabled_tools": _S(
        "list", writable_by="human",
        note=(
            "core/loop.py::_apply_tool_visibility 会话构造期读"
            "（可见性加法：打开默认隐藏的 dangerous 工具 / 点名装上条件工具）"
        ),
    ),
    "capabilities.allowed_tools": _S(
        "list", writable_by="human", deprecated=True,
        # 主替换目标是减法表；加法表那一半写在 note 里（两键换算，单个 replaced_by
        # 装不下 —— 值语义不同的替换也只能指一个）。
        replaced_by="capabilities.disabled_tools",
        note=(
            "旧语义仍生效（写了 = 白名单，未列名 = 不可见）；"
            "core/loop.py::_apply_tool_visibility 会话构造期读。"
            "换算式：被裁掉的名字搬进 disabled_tools、默认隐藏但要保留的（含条件工具）"
            "搬进 enabled_tools，然后删掉本键"
        ),
    ),
    "capabilities.remember": _S(
        "bool", reload="live", writable_by="human",
        note=(
            "core/loop.py::_register_opt_in_tools 会话构造期读"
            "（灰度授予：装上自有长期记忆写入工具 remember，归属锁 = 本 Profile）"
        ),
    ),
    "capabilities.session_search_allow": _S(
        "list", reload="live", writable_by="human",
        note=(
            "core/loop.py::_register_session_search 会话构造期读"
            "（跨 profile 只读会话检索的可见范围：缺省 [] = 只能查自己；"
            "列出的 profile 名才可被查，不支持通配符）"
        ),
    ),
    "capabilities.skills_dirs": _S(
        "list", writable_by="human",
        note="扫描确认无配置读取点：curator_reflector 的 dirs 由调用方传入，没人从本键取",
    ),
    "capabilities.preload_skills": _S(
        "list", reload="live", writable_by="human",
        note="skills/skill_index.py 每次扫描直接读 profile.yaml（现读）",
    ),
    "capabilities.capability_domains": _S(
        "list", reload="live", writable_by="agent",
        note=(
            "perception/capability_matrix.py::_build_from_declarations 每次 build 经 "
            "``load_config_value`` 现读（本 Profile 声明的能力域；缺省 [] = 无声明）。"
            "声明源口径与投影规则见 docs/design/profile-registry.md §5.4 / "
            "感知层 docs/design/perception.md §六"
        ),
    ),

    # ── 部署默认值 · Deployment（部署边界 ⇒ human）──
    "deployment.gateway_mode": _S(
        "str", enum=("shared", "standalone"), writable_by="human", note="启动期读（决定部署形态）"
    ),
    "deployment.platforms": _S("list", writable_by="human", note="启动期读（平台装配）"),
    "deployment.cron_enabled": _S(
        "bool", writable_by="human", note="cron/scheduler.py::start_cron_scheduler 启动期读"
    ),
    # ── 子智能体 worker · Subagent worker（docs/design/agent-branches.md §20）──
    "deployment.subagent_worker.enabled": _S(
        "bool", writable_by="human",
        note=(
            "gateway 内 subagent worker 开关（缺省开）；"
            "gateway/subagent_worker.py::start_subagent_worker 启动期读（后台循环随网关进程生灭）"
        ),
    ),
    "deployment.subagent_worker.max_concurrent": _S(
        "int", min=1, writable_by="human",
        note=(
            "subagent worker 并发上限（缺省 3，与同一父 run 最多 3 个活跃子 run 对齐）；"
            "start_subagent_worker 启动期读"
        ),
    ),
    # ── 事件自动化 runner · Event automation runner（0.7.0 · #432 M2）──
    "deployment.automation.enabled": _S(
        "bool", writable_by="human",
        note=(
            "gateway 内事件自动化 runner 开关（缺省开）；"
            "flow/automation_runner.py::start_automation_runner 启动期读"
            "（后台守护线程随网关进程生灭）"
        ),
    ),
    "deployment.automation.mode": _S(
        "str", enum=("embedded", "standalone"), writable_by="human",
        note=(
            "runner 宿主：embedded=网关内嵌线程 / standalone=shepherd automation run "
            "常驻进程；两种模式共用同一 lease，standalone 下网关不起内嵌线程"
        ),
    ),
    "deployment.automation.poll_interval": _S(
        "float", min=0.2, writable_by="human",
        note="runner 轮询间隔秒（缺省 2.0）；start_automation_runner 启动期读",
    ),
    "deployment.automation.batch_size": _S(
        "int", min=1, writable_by="human",
        note="runner 每轮最多消费的事件数（缺省 100）；start_automation_runner 启动期读",
    ),
    # ── knock 消费 · Knock consumer（docs/contracts/a2a-contract.md）──
    "deployment.knock.enabled": _S(
        "bool", writable_by="human",
        note=(
            "gateway 内 knock 轮询线程开关（缺省开）；"
            "gateway/run_feishu.py::_start_knock_consumer 启动期读"
        ),
    ),
    "deployment.knock.poll_interval": _S(
        "int", min=1, writable_by="human",
        note=(
            "knock 轮询间隔秒数（缺省 30）；"
            "gateway/run_feishu.py::_start_knock_consumer 启动期读"
        ),
    ),

    # ── wake 订阅宿主侧消费 · Wake subscription consumer（docs/design/gateway.md §8.6）──
    "deployment.wake_subscriptions.enabled": _S(
        "bool", writable_by="human",
        note=(
            "gateway 内 wake 订阅轮询线程开关（缺省开；与 deployment.knock.enabled 无关）；"
            "gateway/run_feishu.py::_start_wake_subscription_consumer 启动期读"
        ),
    ),
    "deployment.wake_subscriptions.poll_interval": _S(
        "int", min=1, writable_by="human",
        note=(
            "wake 订阅轮询间隔秒数（缺省 30）；"
            "gateway/run_feishu.py::_start_wake_subscription_consumer 启动期读"
        ),
    ),
    "deployment.wake_subscriptions.cooldown": _S(
        "int", min=0, writable_by="human",
        note=(
            "每次唤醒后按订阅冷却秒数（缺省 60）；"
            "gateway/run_feishu.py::_start_wake_subscription_consumer 启动期读"
        ),
    ),
    "deployment.wake_subscriptions.max_batch": _S(
        "int", min=1, writable_by="human",
        note=(
            "一次合并唤醒最多带几条事件（缺省 20）；"
            "gateway/run_feishu.py::_start_wake_subscription_consumer 启动期读"
        ),
    ),

    # ── 学习复盘 · Learning review（docs/design/learning-loop.md §6）──
    # 团队复盘（scope=team）挂在同一 review 配置块下（``learning_review.team``），
    # 不另造第二套配置真源；缺省关闭 ⇒ 回到既有 personal-only 路径。
    "deployment.learning_review.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="整块学习复盘开关（缺省开）；gateway/run_feishu.py 启动时读，learning_task 循环见 false 则不跑",
    ),
    "deployment.learning_review.inject_insights": _S(
        "bool", reload="live", writable_by="agent",
        note="复盘结论入收件箱开关（缺省开）；关 ⇒ 不写收件箱/不产出注入段",
    ),
    "deployment.learning_review.inject_top_n": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="结论回注条数上限（缺省 3）；只影响回注侧截断，写入侧始终有界落库",
    ),
    "deployment.learning_review.new_session_threshold": _S(
        "int", min=0, reload="live", writable_by="agent",
        note="个人复盘触发阈值（缺省 3；<=0 关掉阈值层）；learning_task.decide_review 读",
    ),
    "deployment.learning_review.team.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "团队复盘（scope=team）开关（缺省关）；learning/team_review.py 每次经 "
            "load_feature_flag 读 ⇒ 关 ⇒ 回到既有 personal-only 路径"
        ),
    ),
    "deployment.learning_review.team.controller_profile": _S(
        "str", reload="live", writable_by="human",
        note=(
            "团队复盘唯一允许执行的主控 profile（显式指定；空串 ⇒ 任何 profile 调 "
            "team scope 都 fail closed）；learning/team_review.py 经 load_config_value 读"
        ),
    ),
    "deployment.learning_review.team.interval_hours": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="团队复盘最小间隔小时数（缺省 24，按天最多一次）；team_review.should_run 读",
    ),
    "deployment.learning_review.team.min_evidence": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="升 L2 证据门槛（缺省 2：独立 profile 数或独立验收证据数）；skill_promotion 读",
    ),
    # 证据化学习决策 · Evidence-based learning review（#134 · M5 · §9.3 五键）
    # 消费方 learning/evidence_wiring.py 每次经 load_feature_flag / load_config_value
    # 现读（live）⇒ 关掉下一步不跑；改数值下一 tick 生效。
    "deployment.learning_review.evidence.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "证据化学习决策开关（缺省关）；evidence_wiring.load_settings 每次经 "
            "load_feature_flag 读 ⇒ 关 ⇒ Step 2.7 一步不跑、不读额外数据"
        ),
    ),
    "deployment.learning_review.evidence.max_suggestions_per_tick": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="每 tick 最多几提案进收件箱（缺省 3）；evidence_wiring.run_evidence_step 读",
    ),
    "deployment.learning_review.evidence.min_observations": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="repeated_failure 独立观测门槛（缺省 2；下限 1，不设零门槛）；evidence_wiring 读",
    ),
    "deployment.learning_review.evidence.provisional_ttl_days": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="provisional 默认有效期天数（缺省 30）；evidence_wiring 传 review_claim 的 ttl_days",
    ),
    "deployment.learning_review.evidence.recheck_default_days": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="复查找不到具体条件时的缺省 TTL 天数（缺省 30）；evidence_wiring 读",
    ),

    # ── 牧笛凭据 · Flute credential（明文弃用，只许写 *_env 引用）──
    # 🔴 这是「凭据只许写引用」这条规则在**豁免命名空间**里唯一的落地：platforms 块
    #    本来是平台自管（EXEMPT_PREFIXES），凭据键必须被显式登记出来才能被读面脱敏、
    #    被 doctor 扫描、被 set 拒绝明文。
    "deployment.flute.flute_token_env": _S(
        "str", optional=True, writable_by="human",
        note=(
            "牧笛令牌的**引用**（只写变量名，值在 profiles/<id>/profile.env 600，"
            "unit 的 EnvironmentFile 已加载）；"
            "plugins/platforms/flute/__init__.py::_resolve_flute_token 在网关**导入期**解析"
            " ⇒ 改完要重启；变量名非法 / 变量缺失 ⇒ 启动期硬失败（不回落运行期自动登记）"
        ),
    ),
    "deployment.flute.flute_token": _S(
        "str", optional=True, deprecated=True,
        replaced_by="deployment.flute.flute_token_env", writable_by="none",
        note=(
            "已弃用：明文令牌入库会随备份 / git diff / cat profile.yaml 外泄；"
            "读兼容仍然生效（__init__.py::_resolve_flute_token 命中时打一次性 deprecation "
            "警告到 journal），迁移路径 = 把值搬进 profile.env 后删本键；任何身份都不许 set。"
            "🔴 用 replaced_by 而不是 alias_of：两者**值语义不同**（明文令牌 vs 变量名），"
            "照抄 alias_of 会让读面把明文当成引用键的值来报"
        ),
    ),

    # ── 上下文默认值 · Context ──
    # 🔴 压缩键（target_ratio 已于 #616 退役）的唯一消费者是窗口/压缩策略（context/window.py），两个平台在**导入期**
    #    解析一次 ⇒ reload: startup（改完要重启网关/网页端）。
    "context.compression.enabled": _S(
        "bool", writable_by="agent",
        note=(
            "context/builder.py 构造期取（gateway/run_feishu.py、web/runner.py 导入期解析）；"
            "false ⇒ 完全不压缩（不是换阈值）；默认 true（reasoning-replay 模型族默认同样开，"
            "只有显式 context.compression.preserve_reasoning_history: true 才跳过压缩）；"
            "与 threshold/protect_last_n 并存 ⇒ COMPRESSION_CONFLICT，"
            "运行时保守保持开（preserve_reasoning_history: true + reasoning 模型族会跳过压缩）；"
            "preserve_reasoning_history: true 时显式 true 仍优先"
        ),
    ),
    "context.compression.preserve_reasoning_history": _S(
        "bool", writable_by="agent",
        note=(
            "显式 opt-in（默认 false）：true ⇒ 需要 reasoning replay 的模型族（DeepSeek V4.1 / "
            "GPT-6.x，判据 providers/provider_dialect.py::requires_reasoning_history_preserved）"
            "在未显式声明 enabled: true 时跳过破坏性历史压缩，策略暴露 "
            "reasoning_history_preserved=True / disabled_reason=\"reasoning_replay\"；"
            "显式 enabled: true 优先；非 reasoning 模型族不受影响（不报错）"
        ),
    ),
    "context.compression.threshold": _S(
        "float", min=0.0, max=1.0, writable_by="agent",
        note=(
            "声明阈值（缺省 0.70）；生效阈值见 context/window.py::effective_threshold"
            "（窗口 ≤512K = 512000 时 raise-only 上调到 0.70，含边界）；"
            "旧键 model.compress_threshold 为只读别名"
        ),
    ),
    "context.compression.target_ratio": _S(
        "float", min=0.0, max=1.0, deprecated=True, reload="never",
        writable_by="none",
        note=(
            "已退役：无任何效果（ignored），请删除 —— 目标压缩行为由 head / 摘要 / "
            "protect_last_n / tail_token_budget 决定（#616）；保留条目只是让存量配置"
            "不变成未知键；任何身份都不许 set"
        ),
    ),
    "context.compression.protect_last_n": _S(
        "int", min=0, writable_by="agent",
        note="至少保留的近期人类消息 + AI 文本结论条数（工具消息不计入；按整轮对齐；context/builder.py 与 core/loop.py 回合内压缩共用 tail_turn_count；尾部另受 2.5% 窗口、10K..25K token 预算封顶）",
    ),
    "context.prompt_caching.enabled": _S(
        "bool", reload="never", writable_by="human",
        note="context_prompt_caching 块在本仓 grep 零命中（该死键待 DEAD_CONFIG 基线）",
    ),
    "context.prompt_caching.cache_ttl": _S(
        "str", reload="never", writable_by="human",
        note="同上：本仓 grep 零命中",
    ),

    # ── 记忆刻印 · Memory imprint ──
    "memory.imprint.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/imprint_async.py 每次经 load_feature_flag 读（上线保险开关）",
    ),
    "memory.imprint.skill_candidates": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/imprint_async.py::imprint_exit_b_enabled 每次经 load_feature_flag 读",
    ),
    "memory.imprint.on_a2a": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/core.py::_finalize_profile_session 经 imprint_async.imprint_on_a2a_enabled 每次读（A2A 回合是否刻印，默认关）",
    ),
    "memory.imprint.model": _S(
        "str", writable_by="agent", note="gateway/run_feishu.py 模块导入期读成 _imprint_settings"
    ),
    "memory.imprint.min_sessions": _S(
        "int", min=0, writable_by="agent", note="同上（_imprint_settings 构造期快照）"
    ),
    "memory.imprint.min_confidence": _S(
        "float", min=0.0, max=1.0, writable_by="agent", note="同上（_imprint_settings 构造期快照）"
    ),
    "memory.imprint.max_candidates": _S(
        "int", min=0, writable_by="agent", note="同上（_imprint_settings 构造期快照）"
    ),
    "memory.imprint.grace_seconds": _S(
        "float", min=0.0, writable_by="agent", note="同上（_imprint_settings 构造期快照）"
    ),
    "memory.imprint.timeout_seconds": _S(
        "float", min=0.0, writable_by="agent", note="同上（_imprint_settings 构造期快照）"
    ),

    # ── 记忆注入数量 · Memory injection limits（docs/design/memory-write-channel.md §5.1）──
    # 正整数（min=1）；非法值由 config_validator::_check_memory_injection 报
    # MEMORY_INJECTION_INVALID，解析方 context/injection_config.py 也 raise ValueError。
    # reload=startup：注入器在 ContextBuilder 构造期（网关/网页端导入期、CLI 每次构建）
    # 拿一份已解析的 limits，改完要重启网关/网页端。
    "memory.injection.short_term": _S(
        "int", min=1, writable_by="agent",
        note=(
            "短期记忆段条数上限（默认 3）；context/injection_config.py::resolve_injection_limits "
            "在构造期解析，ContextBuilder 交给 MemoryInjector；超限时块尾追加「另有 N 条未注入」"
        ),
    ),
    "memory.injection.decay": _S(
        "int", min=1, writable_by="agent",
        note="衰减记忆段条数上限（默认 3）；同上（构造期解析成 MemoryInjectionLimits）",
    ),
    "memory.injection.shared_long_term": _S(
        "int", min=1, writable_by="agent",
        note="共享长期记忆段条数上限（默认 5，is_shared=1）；同上下限解析，超限块尾带截断信号",
    ),
    "memory.injection.own_long_term": _S(
        "int", min=1, writable_by="agent",
        note=(
            "自有长期记忆段条数上限（默认 8，与 docs/design/memory-write-channel.md §5.1 一致）；"
            "同上（构造期解析成 MemoryInjectionLimits）"
        ),
    ),
    "memory.injection.group_user": _S(
        "int", min=1, writable_by="agent",
        note=(
            "GroupAwareInjector 每个被 @ 用户的记忆条数上限（默认 3）；"
            "构造期解析成 MemoryInjectionLimits 后注入"
        ),
    ),
    "memory.injection.group_agent": _S(
        "int", min=1, writable_by="agent",
        note="GroupAwareInjector Agent 本体记忆条数上限（默认 3）；同上",
    ),

    # ── 事实关键词双通道 · Fact keywords（0.9.0 M2 · memory-retrieval-governance §7.8）──
    "memory.keywords.auto_promote_after": _S(
        "int", min=1, reload="startup", writable_by="agent",
        note=(
            "候选关键词被刻印看到多少次才转正进 memories.keywords（默认 2）；"
            "MemoryGate.from_profile_config 在构造期读（网关导入期快照），改后需重启网关"
        ),
    ),
    "memory.keywords.max": _S(
        "int", min=1, reload="live", writable_by="agent",
        note=(
            "单条记忆已确认关键词上限（默认 12，显式 hard cap 与自动转正共用）；"
            "remember 每次经 load_config_value 现读（即时生效），刻印侧同属构造期快照"
        ),
    ),

    # ── 用户画像 · User profile（#537 M1 · docs/design/session-and-memory.md §4.8）──
    "memory.profile.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "周画像阶段总开关（默认 true）；memory/curator.py::_run_profile_stage "
            "每轮经 load_feature_flag 读，关 ⇒ 周整理不重建 user_profiles（注入读路径不变）"
        ),
    ),
    "memory.profile.max_llm_calls": _S(
        "int", min=0, writable_by="agent",
        note=(
            "每轮周整理里 (user_id, agent_profile) 的 LLM 归纳调用上限（默认 3，0 = 不调用）；"
            "memory/curator.py::_run_profile_stage 每轮经 load_config_value 读"
        ),
    ),

    # ── 记忆压缩 · Memory compaction（#538-a · 0.9.0 M6 · docs/design/memory-retrieval-governance.md §3.5）──
    "memory.compaction.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "周整理第 8 步 compaction 总开关（默认 false，灰度）；"
            "memory/curator.py::_run_compaction_stage 每轮经 load_feature_flag 读，"
            "关 ⇒ 周整理与 0.8.3 逐字一致"
        ),
    ),
    "memory.compaction.min_observations": _S(
        "int", min=2, reload="live", writable_by="agent",
        note=(
            "compaction 生成 pattern 的最少观测数（默认 3；另需至少 2 个不同 object）；"
            "memory/curator.py::_run_compaction_stage 每轮经 load_config_value 读，"
            "非法 / 低于下限 ⇒ 回默认值 + warning"
        ),
    ),
    "memory.compaction.window_days": _S(
        "int", min=1, reload="live", writable_by="agent",
        note=(
            "compaction 只看最近 N 天内更新过的观测（默认 28，按 MAX(updated_at, created_at)）；"
            "memory/curator.py::_run_compaction_stage 每轮经 load_config_value 读"
        ),
    ),

    # ── 记忆过期 · Memory expiration（#538-b · 0.9.0 M7 · docs/design/memory-retrieval-governance.md §3.5）──
    "memory.expiration.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "周整理第 0 步过期 sweep 总开关（默认 true：只处理显式 expires_at 的行，"
            "NULL 行行为不变）；memory/curator.py::_run_expiration_stage 每轮经 "
            "load_feature_flag 读，关 ⇒ 不扫任何行（等价 0.8.3 行为）"
        ),
    ),

    # ── 逐轮事实预取 · Per-turn fact prefetch（0.9.0 M5 · #534 P4 · §7.12）──
    "memory.prefetch.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "逐轮事实预取总开关（默认 true，按 profile 可关）；"
            "memory/prefetch.py::resolve_prefetch_settings 每轮经 load_feature_flag 读，"
            "关 ⇒ 组装结果与 0.8.3 逐字节一致（Zone 3 不出现该块）"
        ),
    ),
    "memory.prefetch.limit": _S(
        "int", min=1, reload="live", writable_by="agent",
        note=(
            "单轮最多注入条数（默认 5，硬上限）；同 resolve_prefetch_settings 每轮经 "
            "load_config_value 读"
        ),
    ),
    "memory.prefetch.max_tokens": _S(
        "int", min=1, reload="live", writable_by="agent",
        note=(
            "预取整块 token 预算（默认 500，TokenBudget.estimate_tokens 口径）；"
            "超预算直接停止加入（不截半句）"
        ),
    ),
    "memory.prefetch.min_trust": _S(
        "float", min=0.0, max=1.0, reload="live", writable_by="agent",
        note="候选最低 trust_score（默认 0.3）；低于此值的行不进候选池",
    ),
    "memory.prefetch.repeat_suppress_turns": _S(
        "int", min=0, reload="live", writable_by="agent",
        note=(
            "同一 session 最近多少轮已注入的 id 不再重复（默认 6，0 = 不去重）；"
            "进程内 LRU，重启重置，不新增表"
        ),
    ),

    # ── 业务线成长闭环 · Business-line analyzer ──
    "business_line.analyzer.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="learning/business_line_analyzer.py 每次经 load_feature_flag 读",
    ),
    "business_line.analyzer.agent": _S(
        "str", reload="live", writable_by="agent",
        note="learning/business_line_analyzer.py:130 每次经 load_config_value 读",
    ),
    "business_line.analyzer.min_samples": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="learning/business_line_analyzer.py:152 每次经 load_config_value 读",
    ),

    # ── 项目知识库灰度 · Project-KB rollout（默认全关 ⇒ 上线保险）──
    # 依据：docs/design/kb-rollout-canary.md。消费方统一是 ``rollout.py``
    # （唯一读取点：读不到 / 未声明 ⇒ 关 + 留痕，绝不静默变成「开」）。
    "projects.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "rollout.py::projects_enabled 每次经 load_feature_flag 读；"
            "gateway/core.py 用它在建会话时决定是否带项目域"
            "（关 = 会话键回落 per-user，与接线前逐字一致）"
        ),
    ),
    "knowledge.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "rollout.py::knowledge_enabled 每次经 load_feature_flag 读；"
            "关 ⇒ scaffold/search 受门禁入口零副作用（不建目录、不检索），"
            "knowledge 工具入口返回 knowledge_disabled（不读文件）"
        ),
    ),
    "curator.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note=(
            "rollout.py::curator_enabled 每次经 load_feature_flag 读；"
            "关 ⇒ 整理一轮都不跑（收件箱只进不出）；只门禁 CLI 按需 curate（无自动调度）；"
            "与 curator.agent 独立"
        ),
    ),

    # ── 项目知识库整理者 · Project KB curator ──
    "curator.agent": _S(
        ("str", "null"), reload="live", writable_by="agent",
        note=(
            "knowledge/curator.py::resolve_curator_agent 每次读；null ⇒ 无整理者"
            "（知识只进不出，不兜底到主智能体；此时单开 curator.enabled 是 no-op）；"
            "项目角色 curator 优先于本键"
        ),
    ),

    # ── 安全默认值 · Security（安全档 = 能力边界 ⇒ human）──
    "security.approval_mode": _S(
        "str", enum=("smart", "off"), writable_by="human",
        note="config_validator 启动/校验期读（off ⇒ 告警）",
    ),
    "security.tool_safety_level": _S(
        "str", reload="never", writable_by="human",
        note="本仓 grep 零命中（该死键待 DEAD_CONFIG 基线）",
    ),
    "security.dangerous_tools_require_approval": _S(
        "bool", reload="never", writable_by="human",
        note="本仓 grep 零命中（该死键待 DEAD_CONFIG 基线）",
    ),
    "security.command_allowlist": _S(
        "list", reload="never", writable_by="human",
        note="本仓 grep 零命中（该死键待 DEAD_CONFIG 基线）",
    ),

    # ── Agent 行为 · Agent behaviour ──
    "agent.tool_use_enforcement": _S(
        "str", enum=("auto", "always", "never"), writable_by="agent",
        note="gateway/tool_use_enforcer.py 会话构造期读",
    ),

    # ── 分身（具现）· Avatar ──
    "flow.avatar.max_active_per_agent": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="flow/avatar.py::load_limits 每次现读 loader（不缓存）",
    ),
    "flow.avatar.max_active_global": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="同上；全局语义只在实例层生效（单本体不得改写）",
    ),
    "flow.avatar.max_suspended": _S(
        "int", min=0, reload="live", writable_by="agent", note="同上"
    ),
    "flow.avatar.max_wake_tree_depth": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="flow/avatar_wake_tree.py::load_wake_tree_limits 每次现读",
    ),
    "flow.avatar.max_wake_tree_width": _S(
        "int", min=1, reload="live", writable_by="agent", note="同上"
    ),
    "flow.avatar.max_wake_tree_rounds": _S(
        "int", min=1, reload="live", writable_by="agent", note="同上"
    ),
    "flow.avatar.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="flow/avatar.py:870 经 load_feature_flag 每次读",
    ),
    "flow.avatar.handoff_enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="flow/avatar_handoff.py:122 经 load_feature_flag 每次读",
    ),
    "flow.avatar.handoff_channel_fallback": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/run_feishu.py:6060 经 load_feature_flag 每次读",
    ),

    # ── 汇总模式 · Summary mode ──
    "flow.summary_mode.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="flow/summary_mode.py:121 经 load_feature_flag 每次读",
    ),
    "flow.summary_mode.narrow_tools": _S(
        "bool", reload="live", writable_by="agent",
        note="flow/summary_mode.py:127 经 load_feature_flag 每次读",
    ),
    "flow.summary_mode.turn_timeout_seconds": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="flow/summary_mode.py:133 经 load_config_value 每次读",
    ),
    "flow.summary_mode.block_home_reroute": _S(
        "bool", reload="live", writable_by="agent",
        note="flow/summary_mode.py:1352 经 load_feature_flag 每次读",
    ),

    # ── Story 所有者模型 · Story owner model ──
    "flow.story.owner_model": _S(
        "bool", reload="live", writable_by="agent",
        note="flow/issue_owner.py:85 经 load_feature_flag 每次读",
    ),
    "flow.story.creation_guard": _S(
        "bool", reload="live", writable_by="agent", note="同上（创建权护栏）"
    ),
    "flow.story.human_only_transfer": _S(
        "bool", reload="live", writable_by="agent", note="同上（转让护栏）"
    ),
    "flow.story.anchor_ttl_seconds": _S(
        "int", min=0, reload="live", writable_by="agent",
        note="tools/send_message.py:163 经 load_config_value 每次读",
    ),

    # ── 网关层 · Gateway ──
    "gateway.issue_url_template": _S(
        "str", reload="live", writable_by="agent",
        note="gateway/issue_display.py:56 经 load_config_value 每次读",
    ),
    "gateway.feishu.tool_display.mode": _S(
        "str", enum=("txt", "cot"), reload="live", writable_by="agent",
        note="gateway/feishu_cot.py:159 经 load_config_value 每次读",
    ),
    "gateway.storm_fuse.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/storm_fuse.py:123 经 load_feature_flag 每次读",
    ),
    "gateway.storm_fuse.window_seconds": _S(
        "int", min=1, reload="live", writable_by="agent",
        note="gateway/storm_fuse.py:141 经 load_config_value 每次读",
    ),
    "gateway.storm_fuse.max_new_conversations": _S(
        "int", min=0, reload="live", writable_by="agent", note="同上"
    ),
    "gateway.non_self_card.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/non_self_card.py:136 经 load_feature_flag 每次读",
    ),
    "gateway.non_self_card.topic_reply": _S(
        "bool", reload="live", writable_by="agent", note="同上（:154）"
    ),
    "gateway.non_self_card.queue_reports": _S(
        "bool", reload="live", writable_by="agent", note="同上（:154）"
    ),
    "gateway.non_self_card.queue_max_wait_seconds": _S(
        "int", min=0, reload="live", writable_by="agent",
        note="gateway/non_self_card.py:183 经 load_config_value 每次读",
    ),
    "gateway.non_self_card.tool_digest": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/tool_digest.py:217 经 load_feature_flag 每次读",
    ),
    "gateway.silent_events.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/silent_events.py:117 经 load_feature_flag 每次读",
    ),
    "gateway.silent_events.types": _S(
        "list", reload="live", writable_by="agent",
        note="gateway/silent_events.py:134 经 load_config_value 每次读",
    ),
    "gateway.topic_sync.enabled": _S(
        "bool", reload="live", writable_by="agent",
        note="gateway/topic_sync.py::enabled 经 load_feature_flag 每次读"
        "（关 = 回到接线前：不拉历史、不写库、不加标注）",
    ),

    # ── MCP 客户端 · MCP client（docs/design/mcp-client.md）──
    "mcp.servers": _S(
        "dict", writable_by="human",
        note=(
            "per-profile 外部 MCP server 映射（server 名 → 配置）；条目字段由 "
            "mcp/config.py::check_mcp_config 校验并挂进 validate 的 MCP_CONFIG_INVALID 档"
            "（server 名动态 ⇒ mcp.servers. 属豁免命名空间，UNKNOWN_KEY 不判它）"
        ),
    ),
    "mcp.idle_timeout_seconds": _S(
        "float", min=0, reload="live", writable_by="human",
        note=(
            "mcp/client.py::MCPManager 每次连接/进入空闲时经 config_provider 现读；"
            "run 租约归零才计时，超过即关闭 stdio 子进程 / HTTP 会话"
        ),
    ),
    "mcp.connect_timeout_seconds": _S(
        "float", min=0.001, reload="live", writable_by="human",
        note="mcp/client.py::MCPManager 每次建连现读（连接 + 握手超时，默认 30 秒）",
    ),

    # ── 工具默认值 · Tool defaults（资源上限属部署口径 ⇒ human）──
    "tools.file_read.direct_max_bytes": _S(
        "int", min=1, reload="live", writable_by="human",
        note="tools/read_file.py::_read_limits 每次现读 loader（不缓存）",
    ),
    "tools.file_read.direct_max_chars": _S(
        "int", min=1, reload="live", writable_by="human", note="同上"
    ),
    "tools.file_read.range_max_bytes": _S(
        "int", min=1, reload="live", writable_by="human", note="同上"
    ),
    "tools.file_read.range_default_limit": _S(
        "int", min=1, reload="live", writable_by="human", note="同上"
    ),
    "tools.file_read.range_max_limit": _S(
        "int", min=1, reload="live", writable_by="human", note="同上"
    ),
    "tools.cron.max_runs_limit": _S(
        "int", min=1, max=10000, reload="live", writable_by="human",
        note=(
            "Agent 侧 cron 工具的 max_runs 硬上限（边界 4）；"
            "tools/cron_tool.py::max_runs_limit 每次现读 loader（不缓存）"
            "⇒ 改 profile.yaml 即生效"
        ),
    ),
    "tools.cron.max_concurrent_runs": _S(
        "int", min=1, max=16, reload="live", writable_by="human",
        note=(
            "一个调度 tick 内并发执行的到期任务数上限（#123）；默认 1 = 串行（现状）；"
            "cron/scheduler.py::CronScheduler._max_concurrent_runs 每 tick 现读"
            "（不缓存）⇒ 改 profile.yaml 即生效；越界 / 非法回退默认 1"
        ),
    ),

    # ── 内核工具钩子 · Kernel tool hooks ──
    "hooks.enabled": _S(
        "bool", writable_by="human",
        note="core/hooks.py 启动期读（默认关 ⇒ 行为与接线前一致）",
    ),

    # ── 可选项（内置默认里没有，白名单 + 容错位置见 OPTIONAL_KEY_WHITELIST）──
    "model.default": _S(
        "str", optional=True, writable_by="human",
        note="模型名不写进内置默认（部署信息不入库）；core/llm.py 构造期读，缺 key ⇒ 硬失败",
    ),
    "role": _S(
        "str", optional=True, writable_by="human",
        note="security/roles.py::_declared_role_in 现读 profile.yaml 顶层（未知值不扩权）",
    ),
    "model.api_key_env": _S(
        "str", optional=True, writable_by="none",
        note="凭据**引用**（只写变量名，值永远在 profile.env）",
    ),
    "model.base_url": _S("str", optional=True, writable_by="human", note="端点覆盖（缺省走 providers 注册表）"),
    "workspace.path": _S("str", optional=True, writable_by="human", note="不设内置默认（SHEPHERD_WORKSPACE 可覆盖）"),
    "workspace.mode": _S(
        "str", enum=("team", "solo"), writable_by="human",
        note=(
            "布局模式（实例级；shared.yaml 覆盖）：team=单团队共用 $SHEPHERD_HOME/workspaces/team，"
            "solo=按 profile 分目录。paths.py::get_workspace_mode 每次调用现读；"
            "网关在 import 期解析一次 ⇒ 改了要重启网关；非法值报错不静默回退"
        ),
    ),
    "workspace.scratch_ttl_hours": _S(
        "int", min=1, writable_by="human",
        note=(
            "scratch 文件过期小时数（默认 24）；过期先进 "
            "scratch/quarantine/<日期>/ 再等 quarantine_ttl_days。"
            "workspace/lifecycle.py::ttl_settings 每次清扫现读"
        ),
    ),
    "workspace.handoff_ttl_days": _S(
        "int", min=1, writable_by="human",
        note=(
            "handoff 文件过期天数（默认 7）；交接产物给下一个人留出窗口。"
            "workspace/lifecycle.py::ttl_settings 每次清扫现读"
        ),
    ),
    "workspace.quarantine_ttl_days": _S(
        "int", min=1, writable_by="human",
        note=(
            "隔离区存活天数（默认 7）；到期才真删 —— 知识库永不自动清理。"
            "workspace/lifecycle.py::ttl_settings 每次清扫现读"
        ),
    ),
    "workspace.scratch_gate": _S(
        "bool", writable_by="human",
        note=(
            "完成闸门开关（默认 true）：scratch 有未处置文件时拒绝 story_flow complete / "
            "看板完成。workspace/gate.py::gate_enabled 每次完成现读"
        ),
    ),
    "language": _S("str", optional=True, enum=("zh", "en"), writable_by="human", note="缺省 zh"),
    "developer_mode": _S("bool", optional=True, writable_by="human", note="只认显式 true（SelfGuard 开发者模式）"),
    "agent.handle_suffix": _S("str", optional=True, writable_by="human", note="本机 handle 后缀（安装器写入）"),
    "hooks.pre_tool_call": _S("list", optional=True, writable_by="human", note="钩子 id 列表（管理员注册表内）"),
    "hooks.post_tool_call": _S("list", optional=True, writable_by="human", note="钩子 id 列表（管理员注册表内）"),
    "model.compress_threshold": _S(
        "float", optional=True, min=0.0, max=1.0, deprecated=True,
        alias_of="context.compression.threshold", writable_by="none",
        note=(
            "只读别名：读兼容（窗口/压缩策略在**新键未被显式声明时**才回看它）；"
            "validate 报 DEPRECATED_KEY 并给出替换命令；任何身份都不许 set"
        ),
    ),
}


# ── 环境变量名映射（L4）· Environment-variable names ──────────
#
# 两种写法（``docs/design/configuration.md`` §2.1 与设计评审 D2）:
#   · 新写法：``__`` 分隔路径段 ⇒ SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH
#   · 旧写法：``path.replace(".", "_").upper()`` 生成的**精确别名**（不做 split）
# 旧写法**不是**「切分」出来的：正是「按 _ 切分」把 MODEL_CONTEXT_LENGTH 切成
# model.context.length 后静默丢弃（本次事故根因）。

def env_var_name(path: str) -> str:
    """新写法的环境变量名 · New-style name (``__``-separated path)."""
    segments = [seg for seg in str(path).strip().split(".") if seg]
    return ENV_OVERRIDE_PREFIX + "__".join(seg.upper() for seg in segments)


def legacy_env_var_name(path: str) -> str:
    """旧写法的环境变量名（精确别名）· Legacy exact-alias name."""
    return ENV_OVERRIDE_PREFIX + str(path).strip().replace(".", "_").upper()


@dataclass(frozen=True)
class EnvAliasIndex:
    """L4 环境变量名索引 · Index of accepted env-var names.

    - ``new``：新写法 → 路径（已剔除 ``optional`` 之外的歧义？不：新写法恒唯一）
    - ``legacy``：旧写法 → 路径（**只收录无碰撞的**）
    - ``ambiguous``：旧写法 → 多个路径（这些键**只接受** ``__`` 写法）
    """

    new: dict[str, str]
    legacy: dict[str, str]
    ambiguous: dict[str, tuple[str, ...]]

    def candidates(self) -> list[str]:
        """全部可接受的环境变量名（用于「最近似候选」提示）· All accepted names."""
        return sorted({*self.new, *self.legacy})


def build_env_index(schema: dict[str, KeySpec] | None = None) -> EnvAliasIndex:
    """从 schema 生成环境变量名索引 · Build the env index from the schema.

    旧写法碰撞（两个路径映射到同一个旧名，如 ``a.b_c`` 与 ``a_b.c``）⇒ 两边都
    进 ``ambiguous``：旧写法不再被接受，必须用 ``__``（``AMBIGUOUS_ENV_ALIAS``）。
    """
    table = CONFIG_SCHEMA if schema is None else schema
    new: dict[str, str] = {}
    by_legacy: dict[str, list[str]] = {}
    for path in table:
        new[env_var_name(path)] = path
        by_legacy.setdefault(legacy_env_var_name(path), []).append(path)
    legacy: dict[str, str] = {}
    ambiguous: dict[str, tuple[str, ...]] = {}
    for name, paths in by_legacy.items():
        if len(paths) == 1:
            legacy[name] = paths[0]
        else:
            ambiguous[name] = tuple(sorted(paths))
    return EnvAliasIndex(new=new, legacy=legacy, ambiguous=ambiguous)


def schema_version() -> int:
    """schema 版本（``get --json`` 契约里承诺的字段）· Schema version."""
    return 1
