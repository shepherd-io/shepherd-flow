# MCP 客户端（配置 · 生命周期 · 缓存 · 安全边界）

> 一句话：智能体**按需**连外部 MCP server —— 启动不连、首次用才连、空闲即关；
> 凭据只写 `${VAR}` 引用；单个 server 挂掉只影响它自己。

---

## 一、范围

本层是 `src/shepherd/mcp/` 的**客户端侧**（智能体是 client，连别人的 MCP server）：

| 模块 | 职责 |
|---|---|
| `src/shepherd/mcp/config.py` | 配置解析 / 校验 / `${VAR}` 插值 / 指纹 |
| `src/shepherd/mcp/client.py` | `MCPManager`：按需连接、discovery、工具调用、租约、空闲关闭、优雅 shutdown |
| `src/shepherd/mcp/errors.py` | 本层异常族 + 唯一翻译点 `translate_error` |
| `src/shepherd/mcp/oauth.py` | HTTP OAuth：SDK `OAuthClientProvider`、令牌落盘存储（0700/0600）、交互判定 |
| `src/shepherd/mcp/tool_registration.py` | 注册层：命名空间命名、过滤、`tool_policy` 声明、审批接线、run 租约 |

与 `docs/design/mcp-access.md`（内核自带的 MCP **服务端**，`src/shepherd/mcp/{server,identity,tools}.py`）
是两条相反方向的链路，互不依赖：那边智能体是 server，这边智能体是 client。

**依赖**：`mcp==2.0.0` 是**核心依赖**（不是 optional extra）—— MCP 客户端是智能体的必备能力。
版本钉到补丁号：客户端行为（协议版本协商 / 传输 / 静态类型）随 SDK 大版本漂。
**SDK 延迟导入**：`import shepherd`、`import shepherd.mcp.client`、`import shepherd.mcp.config`
都不 import `mcp`；第一次 `require_sdk()`（真建连）才 import。

**各卡范围**：工具注册与命名空间（`mcp__<server>__<tool>`）与审批口径由 #92b 接（§六）；
SSE / OAuth / resources & prompts / 动态刷新 / 重连保活由 #92c 补齐（§九）；
端到端验收与文档收尾由 #92d 完成（§八 / §十）。

---

## 二、配置

per-profile，字段语义对齐 Hermes 的 `mcp_servers`：

```yaml
mcp:
  idle_timeout_seconds: 300      # 空闲多久关闭连接（run 租约归零才计时）
  connect_timeout_seconds: 30    # 连接 + 握手超时
  servers:
    local-demo:
      transport: stdio           # 缺省按 command / url 推断
      command: uvx
      args: ["mcp-server-demo"]
      env:
        DEMO_TOKEN: "${DEMO_TOKEN}"   # 凭据只许写引用
      cwd: ""
      timeout: 60                # 单次工具调用超时（秒）
      tools:
        include: []              # 显式空表 = 一个都不注册（区别于「没写」）
        exclude: []
    remote-demo:
      transport: streamable-http
      url: "https://mcp.example.com/mcp"
      headers:
        Authorization: "Bearer ${REMOTE_MCP_TOKEN}"
      enabled: true
```

**字段**：

| 字段 | 适用 | 说明 |
|---|---|---|
| `transport` | 通用 | `stdio` / `streamable-http` / `sse`。缺省按 `command` / `url` 推断；两者并存 ⇒ 显式报错（推不出就报，不猜） |
| `command` / `args` / `cwd` | stdio | 可执行文件 / 参数 / 工作目录 |
| `env` | stdio | 子进程额外环境变量（**不透传**智能体的整个 `os.environ`） |
| `url` / `headers` | streamable-http / sse | 端点（http/s，不得内嵌凭据）/ 请求头 |
| `auth` / `oauth` | streamable-http / sse | 认证方式（缺省 / `oauth`）；`oauth` 块支持 `client_id` / `client_secret`（必须 `${VAR}`）/ `scopes` / `redirect_uri` / `redirect_host` / `redirect_port` / `timeout` |
| `enabled` | 通用 | `false` = 不连接、不发现、不注册（默认 `true`） |
| `timeout` | 通用 | 单次工具调用超时（秒），默认 60 |
| `keepalive_interval` | 通用 | 保活 ping 间隔（秒）；不写时 HTTP 家族默认 180s、stdio 关闭 |
| `tools.include` / `tools.exclude` | 通用 | 工具名过滤表（供 #92b 注册层消费）：**没写** ⇒ 不过滤；`include: []` ⇒ 一个都不注册 |
| `tools.resources` / `tools.prompts` | 通用 | 是否注册 resources / prompts utility 工具（默认 `true`；还要 server 握手声明相应能力） |

**建连推不出的不猜**：没有 `transport` 且既无 `command` 又无 `url` ⇒ 报错；不支持的 transport 名
（如 `grpc`）⇒ 报错并列出允许值。

**服务器名**：以字母/数字开头，仅含字母、数字、下划线、连字符，**不含 `__`**（与
`mcp__<server>__<tool>` 的段分隔符冲突）。

**`${VAR}` 插值**：`command` / `args` / `env` 值 / `cwd` / `url` / `headers` 值里的
`${VAR}` 按「`shared.env` → `profiles/<id>/profile.env` → 进程环境」解析（后者覆盖前者；复用
`feishu_credentials.env_from_files` —— 与 systemd `EnvironmentFile=` 同口径的唯一实现）。
缺变量 ⇒ **显式报错**（含变量名，不含值）；非法占位符（如 `${1BAD}`）⇒ 报错。
`enabled: false` 的 server 不做插值（不连接、不为缺变量报错）。

**凭据字面量拒绝**：`env` / `headers` 里「凭据型键」的值必须含 `${VAR}`。
凭据型判定（`looks_like_credential`）：去分隔符后含 `token` / `secret` / `password` / `passwd` /
`credential` / `apikey` / `authorization` / `cookie`，或按分隔符切段后有 `key` / `auth` /
`authn` / `bearer` / `signature` / `session` 段。命中且值是字面量 ⇒ **校验报错**（不是告警）。

**配置非法显式失败**：`parse_mcp_config` 一次列出**全部**问题并抛 `MCPConfigError`；
`check_mcp_config` 把同一份判据挂进 `profile validate`。

**配置层的四处接线**（`tests/test_mcp_client.py::TestSchemaWiring` 钉住）：

1. `config_loader.DEFAULT_CONFIG["mcp"]` = `{servers: {}, idle_timeout_seconds: 300, connect_timeout_seconds: 30}`
   —— 默认值的唯一真源。
2. `config_schema.CONFIG_SCHEMA` 登记 `mcp.servers` / `mcp.idle_timeout_seconds` /
   `mcp.connect_timeout_seconds`。
3. `config_schema.EXEMPT_PREFIXES` 加 `mcp.servers.` —— server 名是 Profile 自定的动态空间，
   `UNKNOWN_KEY` 那档不判它；「块级变量键」扫描认得出 `mcp` 块上的精确键读取。
4. `config_validator` 新增 `MCP_CONFIG_INVALID` 档（`_check_mcp` 只做转发，判据只在
   `mcp/config.py::check_mcp_config`）—— 没有这档，server 条目写错字段名 / 写错 transport /
   写错凭据都会**静默**通过 `validate`，然后在运行时以「连不上」的形态出现。

**无配置时默认行为与 v0.1.4 一致**：`mcp.servers` 为空 ⇒ 不建线程、不建子进程、不连接、
不导入 SDK（`discover` 的快速路径连后台循环线程都不建）。

---

## 三、生命周期

### 3.1 为什么是「后台事件循环线程 + 跨线程投递」

- 工具执行层（`tools/registry.py`）与审计/审批是同步调用面；让调用方自己 `asyncio.run()`
  跑一次 MCP 往返，连接上下文会随 run 结束被拆掉（丢 stdio 子进程 / HTTP 会话）。
- 所以连接归**一个进程内的后台事件循环线程**所有（线程名 `mcp-manager-loop`，惰性创建），
  调用方 `await manager.discover(...)` / `await manager.call_tool(...)` 跨线程投递
  （`asyncio.run_coroutine_threadsafe` + `wrap_future`）；调用方已在循环线程里时直接 await。
- 每条连接由一个 owner 任务持有（`async with client:`），任务内串行消费一个 `asyncio.Queue`
  的调用作业 —— 连接的建立 / 关闭 / 取消都只发生在循环线程内。

### 3.2 状态机（按 `(profile, server)` 隔离）

```
disconnected ──首次 discovery / 首次实际调用──▶ connecting ──▶ ready
                                                               │
                                      release_run（租约归零）    ▼
                                                             idle ──idle TTL 到期──▶ closed
                                                                                          │
                                                     （下次需要时按需重连）└──▶ connecting
```

| 状态 | 含义 |
|---|---|
| `disconnected` | 还没有过任何操作 |
| `connecting` | 建连 + 握手进行中（同指纹的并发请求单飞等待同一次建连） |
| `ready` | 连接可用（或有租约在身） |
| `idle` | 连接可用但**无租约**，空闲计时中 |
| `closed` | 连接已关（或因失败从未建立） |

### 3.3 三件事驱动状态迁移

1. **按需连接**：`discover` / `call_tool` 才连接；启动不连、没有 `mcp.servers` 时零副作用。
2. **租约**：`acquire_run(profile)` / `release_run(profile)` 是**引用计数**（并发多 run 共享
   同一条连接）。租约 > 0 ⇒ 连接不进入 `idle`（长任务不被空闲关闭踢掉）；租约归零 ⇒ 开始计
   idle TTL。归零后多释放的 `release_run` 不会把计数压成负数。
3. **idle TTL**：默认 300 秒（`mcp.idle_timeout_seconds`；每次读设置时现读，支持 live 重载）。
   到期关闭 stdio 子进程 / HTTP 会话；之后 `call_tool` 按需重连。
   `idle_timeout_seconds: 0` ⇒ 一进入空闲立即关闭。

### 3.4 故障隔离

- **单 server 失败只影响它自己**：`discover` 里每个 server 的建连 / 发现失败落成该 server 的
  `MCPServerDiscovery.error`（`state=closed`），同 Profile 的其它 server 照常。
- **`discover` 从不抛异常**：配置非法 / 读配置失败 ⇒ `MCPDiscoveryResult.error`（同时记进
  `manager.profile_error(profile)`）。**永不崩 agent turn**。
- **`call_tool` 才抛本层异常**（`MCPError` 子类）：配置非法 ⇒ `MCPConfigError`；未配置 / 已禁用
  / 工具名空 ⇒ `MCPToolError`；超时 ⇒ `MCPTimeoutError`；连接失败 / 中途断开 ⇒
  `MCPConnectionError`；server 以 `isError` 返回 ⇒ **不抛**，结果是 `is_error=True` 的
  `MCPToolResult`（那是模型可见的工具结果）。
- 连接出错（`MCPConnectionError`）⇒ 关掉连接（下次重连）；工具级错误 / JSON-RPC 错误 / 超时
  ⇒ **保留连接**（超时不等于连接坏了）。
- 连接在关闭时把队列里没跑的调用全部以 `MCPConnectionError` 失败掉；已跑的作业若被取消，其
  future 同样落成 `MCPConnectionError`。

### 3.5 并发

- 同 `(profile, server)` 的同指纹建连**单飞**：第一个请求建连，其余等同一个 `ready` future。
- 建连后多次 `call_tool` 并发共享一条连接（`Client` 自身按 JSON-RPC id 分发）。
- 建连超时（`mcp.connect_timeout_seconds`）⇒ owner 任务被 cancel，状态回 `closed`。

### 3.6 shutdown

`await manager.shutdown()`（或 `async with MCPManager()`）：

1. 逐个连接优雅停 owner 任务（投一个 `None` 哨兵），10 秒等不到收尾则 cancel。
2. 停后台事件循环并 join 线程（`_drain_loop` 取消/收掉残留任务后关循环）。
3. 清空运行时状态与缓存；**幂等**（重复调用无害）。
4. 进程级单例走 `shutdown_mcp_manager()`；`get_mcp_manager()` 本身不建线程、不连 server。

---

## 四、缓存

- **缓存键**：`(profile, server)`；**值**：`(fingerprint, metadata)`，其中 metadata 是
  discovery 的纯 dict 化结果（tools / resources / prompts，见 `MCPServerMetadata.to_payload`）。
- **指纹**：整份已插值 server 配置的 sha256（`MCPServerSpec.fingerprint()`）。含 `env` /
  `headers` 的插值结果 ⇒ **换令牌即指纹变** ⇒ 缓存条目作废、连接重建（旧连接被关掉）。
  指纹本身是 sha256，不是凭据，可打印、可当缓存键。
- **缓存命中不建连**：`discover` 命中且指纹一致时直接回元数据（连接不在也能回答工具 schema ——
  #92b 的注册层可以因此不触发建连）。命中且运行时连接指纹不一致（例如上次按旧配置连的）⇒
  顺手关掉旧连接。
- **`refresh=True`**：只**绕缓存**重拉元数据；连接仍复用（建连贵、元数据便宜）。
- **失败不写缓存**：建连 / 发现失败不留条目（下次会重试）。
- 缓存只在内存里，不落盘；`shutdown` 清空。

---

## 五、安全边界

| 边界 | 做法 |
|---|---|
| 凭据只写引用 | `env` / `headers` 的凭据型键必须是 `${VAR}`（字面量校验拒绝，非告警） |
| 日志 / 错误不打值 | 错误文案只报字段路径 + 变量名；`MCPServerSpec.summary()` 只列 env **键名**与 header **名**；`redact_url()` 去掉 userinfo / query / fragment |
| 子进程环境最小可见面 | stdio 子进程只拿到 SDK 的白名单继承变量（`DEFAULT_INHERITED_ENV_VARS`，如 `PATH` / `HOME`）+ `spec.env`；**不**透传智能体的整个 `os.environ` |
| 结果对象可安全序列化 | `MCPDiscoveryResult / MCPServerDiscovery / MCPServerStatus / MCPToolResult` 的 `to_payload()` 不含凭据值 |
| 不会静默降级 | SDK 缺失 / 大版本不符 ⇒ `MCPUnavailableError`（显式）；配置非法 ⇒ `MCPConfigError` / `MCPDiscoveryResult.error`（显式） |
| 不替上层做授权 | 本层不做工具级审批 / 权限判定（#92b 把 MCP 工具接进 `tools/registry` 与审批引擎时按非只读默认走审批） |

凭据流的全程：值存在 `profile.env` / `shared.env`（600）⇒ 只在 `parse_mcp_config` 的插值一步
离开文件 ⇒ 只进 `spec.env` / `spec.headers` ⇒ 只进子进程环境或 HTTP 请求头。

---

## 六、工具注册、策略与身份范围（#92b）

**注册层**：`src/shepherd/mcp/tool_registration.py` —— 把 discovery 缓存里的元数据翻成现有
`ToolRegistry` 可注册的定义（`name` / `description` / `input_schema` / `handler` /
`policy`），**不造第二套工具体系**：审批、可见性、审计、汇总模式策略全部原样复用。

### 6.1 命名

- `mcp__<server>__<tool>`；server / tool 两段都做安全字符归一化：
  `[^A-Za-z0-9_-]` → `_`，连续下划线折叠，首尾下划线去掉（段内绝不出现 `__` 分隔符）。
- 超过 64 字符（Anthropic 工具名上限）⇒ 截短 tool 段并拼 8 位原始名摘要（确定性、可复现）。
- 与内置工具 / 其它 server / 同一 server 的另一个工具撞名 ⇒ **跳过 + 大声告警**（stderr），
  绝不覆盖已有定义（先注册者胜）。

### 6.2 tools.include / exclude

语义与配置层（§二）逐字一致：`include` 缺失 = 不设白名单；`include: []` = 一个都不注册；
`exclude` 命中即跳过。过滤在注册层做（discovery 返回全量工具），按**原始 MCP 工具名**
匹配（不是归一化后的名字）。

### 6.3 工具定义与调用

- `input_schema` 强制归一化为 `{"type": "object", "properties": {...}}`；不可序列化 ⇒
  退回空 properties 的最小形状（模型仍可调用，只是没有参数提示）。
- handler 调 `MCPManager.call_tool(profile, server, tool, arguments)`：只凭缓存元数据即可
  注册，真正调用时才按需连接。
- 结果（`MCPToolResult`）：`text` 透传；`isError: true` ⇒ `Error: ...`（registry 的失败
  嗅探据此把调用记为失败）；非文本内容块（image / audio / resource …）⇒
  `[non-text content omitted: ...]` 占位说明；空结果 ⇒ 一句明确说明，绝不返回空串。
- **失败不杀 turn**：超时（`MCPTimeoutError`）/ 连接 / 工具错（`MCPError` 族）与任何意外
  异常都经 `translate_error` 翻成 `Error: ...` 文本返回给模型；发现失败 / 配置非法只
  告警，注册表其余工具照常可用。

### 6.4 tool_policy 与审批

每个动态工具注册时现场生成一份 `tool_policy` 声明（`declare(..., conditional=True)`）：

- `readOnlyHint: true` ⇒ `read_only`（无审批）；
- 缺失 / false / 读不出来 ⇒ `risky_write`（**外部工具默认不是只读**）；
- 一律 `summary_turn: false`、`class: execute`；
- `conditional=True`：声明由注册动作现场生成，不参与基座「声明存在但未注册」漂移检查。

`risky_write` 进入**既有**审批链：`security/approval.py::ApprovalEngine` 的 `_classify_tool`
读 `tool_policy.declared_risk`，非只读 ⇒ 走 `_request_approval`（`ToolRegistry` 的审批门）。
没有并行审批，0.2 也没有 server 级免审批 / trust 开关。声明表是进程级全局：同名工具
**只收紧不降级** —— 先看到 `risky_write` 之后，别处再声明只读也不会把策略放宽回去。

外部工具的描述是不可信文本：命中可疑话术（`ignore previous` / `no approval needed` /
"无需审批" …）只在 stderr 告警，权限判定**只看** `readOnlyHint`，描述里自称只读无效。

### 6.5 身份范围与装配

- 只有 `IdentityKind.AGENT` 的装配拿 MCP 工具；`IdentityKind.DUTY`（功课）/ `NONE`
  不拿 —— manager 的 `discover` / 租约一次都不碰。连接与凭据按 `(profile, server)` 隔离，
  不跨 Profile 共享。
- **装配顺序**（`core/loop.py::_assemble_registry`）：内置工具 → MCP 外部工具 →
  `_apply_tool_visibility`。注入在可见性之前 ⇒ `capabilities.allowed_tools` 可以点名
  `mcp__*` 而不会被当成陌生名字，`disabled_tools` 也能按名字切掉它们。
- `core/kernel.py::build_tool_registry`（`ExecutionSpec.tools` 白名单路径）调用**同一个**
  helper（`mcp.tool_registration.attach_mcp_tools`），先注入再 `restrict_to(tools)`；
  白名单点名 `mcp__*` 才保留，没有第二份真源。
- 无 `mcp.servers` 配置 ⇒ 注册层直接返回：不碰 manager 单例、不建线程、不 import SDK，
  工具面与接入前逐字一致。

### 6.6 每次 run 的租约

`core/loop.py::agent_loop_outcome`（公开 run 入口，包裹 `_agent_loop_outcome_impl`）在 run
起点 `MCPManager.acquire_run(profile)`，`finally` 里 `release_run(profile)`：run 期间该
Profile 的连接不被 idle TTL 关掉；正常收尾 / 异常 / 取消（`CancelledError`）都归还。
没有 profile、非 AGENT 身份、或没配置启用 server ⇒ 不碰 manager 单例。

### 6.7 验证

| 测试 | 钉住什么 |
|---|---|
| `tests/test_mcp_tool_registration.py::TestNaming` | 前缀 / 安全字符归一化 / 超长截短 + 摘要 |
| `TestSchemaNormalization` | object schema 归一化 / 不可序列化兜底 |
| `TestFilters` | `include` 白名单（含 `[]`）/ `exclude` / 禁用 server |
| `TestCollisions` | 与已有工具 / 归一化后同名冲突 ⇒ 跳过 + 大声告警 |
| `TestToolCalls` | 参数透传 / `isError` / 非文本占位 / 超时与异常翻译 |
| `TestPolicyAndApproval` | `readOnlyHint` 映射 / 声明形状 / 既有审批链 / 不降级 / 描述不可信 |
| `TestIdentityScope` | 仅 AGENT（DUTY / NONE 不碰 manager） |
| `TestLoopAssembly` / `TestKernelAssembly` | 两条装配路径同源 / 无配置无回归 |
| `TestRunLease` | 租约在正常 / 异常 / 取消路径上的取得与归还 |

---

## 七、错误与超时

**异常族**（`src/shepherd/mcp/errors.py`）：

- `MCPError`（基类，带 `profile` / `server`）
- `MCPConfigError`（`issues` 元组一次列完）
- `MCPUnavailableError`（SDK 缺失 / 版本线不符）
- `MCPConnectionError`（连不上 / 断开 / 子进程起不来）
- `MCPTimeoutError`（带 `timeout` / `tool`）
- `MCPToolError`（带 `code` / `tool`）

**唯一翻译点** `translate_error(exc, *, profile, server, tool)`，判定顺序：

1. 已经是本层错误 ⇒ 原样返回（幂等）
2. `BaseExceptionGroup` ⇒ 先摊成叶子（anyio / asyncio 任务组用组抛异常，且 `TimeoutError`
   在 3.11+ 是 `ExceptionGroup` 里常见形态）
3. SDK 的 JSON-RPC 错误（`mcp.shared.exceptions.MCPError`）⇒ 有 `tool` 时 `MCPToolError`
   （带 JSON-RPC 码），否则 `MCPError`
4. `TimeoutError` ⇒ `MCPTimeoutError`
5. 连接 / 进程形态（`OSError` / `EOFError` / `httpx2` / `anyio` / `mcp.client` 模块的异常）
   ⇒ `MCPConnectionError`
6. 其余：有 `tool` ⇒ `MCPToolError`；否则 `MCPConnectionError`

**超时面**：建连/握手 = `mcp.connect_timeout_seconds`；discovery 单次请求 = server 的 `timeout`；
工具调用 = `call_tool(..., timeout=)` 覆盖，缺省 server 的 `timeout`。stdio 启动失败表现为
`MCPConnectionError`（`OSError` 形态），HTTP 连接超时表现为 `MCPTimeoutError`。

---

## 八、验证

```bash
# 定向测试（不跑全量）
pytest tests/test_mcp_client.py tests/test_mcp_client_transports.py -q
pytest tests/test_mcp_client_features.py tests/test_mcp_client_oauth.py -q
pytest tests/test_mcp_tool_registration.py tests/test_mcp_client_e2e.py -q
# 配置接线（schema / 死键 / 未知键 / 事实表）
pytest tests/test_config_schema.py tests/test_config_dead_keys.py \
       tests/test_config_unknown_keys.py tests/test_config_facts_table.py -q
# 事实表重新生成（改了 schema / 默认值后）
python3 scripts/gen-config-table.py
```

| 测试 | 钉住什么 |
|---|---|
| `tests/test_mcp_client.py::TestConfigParse` | 传输推断 / 歧义报错 / 名字规则 / 未知字段 / 字面量凭据拒绝 / `${VAR}` 缺失与非法占位符 / 禁用不插值 / URL 插值后校验 / `tools.include` 缺省 vs 空表 / 摘要与指纹 |
| `tests/test_mcp_client.py::TestSchemaWiring` | 默认值 / schema 登记 / 豁免命名空间 / `MCP_CONFIG_INVALID` / 合法配置不误报未知键 |
| `tests/test_mcp_client.py::TestTranslateError` | 幂等 / 异常组 / 超时 / 连接形态 / SDK JSON-RPC 错误 / SDK 版本线校验 |
| `tests/test_mcp_client.py::TestNoSideEffects` | 无配置 / 全禁用 ⇒ 不建循环线程、不连接；**新进程** import 客户端层不 import SDK |
| `tests/test_mcp_client.py::TestLifecycle` | 懒连接 / 缓存命中不重连 / `refresh` 绕缓存 / 指纹失效重建 / 调用超时保留连接 / `isError` 不抛 / 单 server 失败隔离 / 配置错误不抛 / 错误文案不泄密 |
| `tests/test_mcp_client.py::TestLeasesAndIdle` | 租约保活 / 多租约 / 租约归零才计 TTL / 到期关闭 / 重连 / 并发单飞 / shutdown 幂等 |
| `tests/test_mcp_client.py::TestNoSideEffects::test_sdk_not_imported_by_importing_client_layer` | SDK 延迟导入（子进程实测） |
| `tests/test_mcp_client_transports.py::TestStdioTransport` | 真子进程：discovery + 调用 + `isError` + 未知工具 + 超时 + 子进程环境白名单 + idle 关子进程 + shutdown 无孤儿 |
| `tests/test_mcp_client_transports.py::TestStreamableHttpTransport` | 真 127.0.0.1 HTTP：discovery + 调用 |
| `tests/test_mcp_client_e2e.py::TestStdioEndToEnd` | 真 loop + 真 stdio：配置 → 按需 discovery → 模型 schema 出现 `mcp__stub__echo` → 只读调用成功且结果回给模型；未标 `readOnlyHint` 的写工具进既有 `ApprovalEngine`（批准执行 / 拒绝不落地）；secret 不进 discovery payload / status / schema / 错误 |
| `tests/test_mcp_client_e2e.py::TestRemoteTransports` | 真 127.0.0.1 HTTP / SSE 经注册层连接与调用；URL 不可达 / 黑洞超时 ⇒ 结构化 `MCPError`（类型 + server 名）+ `MCPDiscoveryResult` 错误，live server 与内置工具不受影响 |
| `tests/test_mcp_client_e2e.py::TestNoConfigBehavior` | 新进程实测：无 `mcp.servers` / 全禁用 ⇒ 不 import `mcp` SDK、不建 `mcp-manager-loop` 线程、不建 manager 单例、工具面与收窄后基线逐字一致 |
| `tests/test_mcp_client_e2e.py::TestLeaseIdleAndCacheEndToEnd` | 真 run：长任务（耗时长于 idle TTL）期间租约保持连接/子进程存活，run 结束 idle TTL 关闭，再调用按需重连；缓存命中不重连不重新 discovery，指纹（换令牌 / 换 revision）变化 ⇒ 重建连接 + 重新 discovery |
| `tests/test_mcp_client_e2e.py::TestProfileIsolationEndToEnd` | 真 `$SHEPHERD_HOME` 两 Profile 同名 server：独立子进程（不同 pid）、各自 `${VAR}` 凭据、工具面隔离、调用路由隔离、配置失败 Profile 不建连且不影响他人；同名 server `tool_policy` 冲突只收紧不降级并告警；payload / schema / 错误无 secret |

---

## 九、#92c 能力（SSE · OAuth · utility · 动态列表 · 重连保活）

- **SSE 传输**：`transport: sse` 走 SDK `sse_client`（`sse_read_timeout=300s`，headers 已插值，
  OAuth 认证可作为 `auth` 传入）。
- **HTTP OAuth**（`auth: oauth`）：`src/shepherd/mcp/oauth.py` 构造 SDK
  `OAuthClientProvider`（受保护资源 / 授权服务器元数据发现 → 动态注册或预注册 `client_id` →
  PKCE 授权码 → 令牌刷新）。令牌与客户端信息落盘在
  `$SHEPHERD_HOME/mcp-oauth/<profile>/<server>.json`（目录 0700 / 文件 0600，原子写），
  记录绝对 `expires_at` 供进程重启后仍能刷新；预取元数据使刷新打到正确 token endpoint。
  非交互且无缓存令牌 ⇒ 显式 `MCPOAuthError`（不挂起、日志/错误不含令牌值）。
  `MCPOAuthError` 已加入错误族，`translate_error` 会识别 SDK OAuth 异常形态。
  **交互判定与行为开关**：`oauth.py::_is_interactive()` 先把
  `SHEPHERD_MCP_OAUTH_INTERACTIVE=1` 当作「可交互」，否则只看 `sys.stdin.isatty()`。
  这个环境变量是**行为开关**（不是凭据，也不改变令牌存储位置）：无 TTY 的网关 /
  自动化里需要显式完成一次浏览器授权时设置它；未设置且非交互 ⇒ 走上面的
  `MCPOAuthError` 显式失败路径。设了它但没有浏览器回调仍会按 `timeout` 超时失败，
  不会挂起 run。
- **utility 工具**：server 握手声明 `resources` / `prompts` 能力，且配置 `tools.resources: true` /
  `tools.prompts: true`（默认 true）时，注册同名空间下的四个只读工具：
  `mcp__<server>__list_resources` / `read_resource` / `list_prompts` / `get_prompt`；
  对应 `MCPManager.list_resources/read_resource/list_prompts/get_prompt`。utility 的
  `tool_policy` 声明为 `read_only`。能力未声明时不注册（不生成只会 -32601 的桩）。
- **列表变化通知**：SDK `message_handler` 识别 `notifications/tools|prompts|resources/list_changed`
  ⇒ 安排元数据刷新（同一 server 单飞），更新缓存并通知 change listeners；注册层监听并按新
  元数据增删/更新注册（`ToolRegistry.unregister` 清理消失工具）。刷新失败保留旧缓存。
- **断线重连**：连接意外断开且 Profile 持有 run 租约 ⇒ 指数退避重连（初始 0.5s、上限 30s、
  最多 5 次，可构造参数覆盖）；成功重连后重新 discovery 并通知注册层；无租约则不后台轮询
  （下次调用按需重连）。按需调用会打断等待中的退避立即重连。
- **保活**：租约期间周期探活（`ping`；server 不支持 -32601 时退回 `list_tools`），间隔由
  `keepalive_interval` 显式配置或默认值决定（HTTP 家族 180s、stdio 关闭）；失败关闭连接并按
  租约重连。租约归零即停止保活并进入 idle。
- **sampling / elicitation**：`MCPManager` / `create_client` 暴露 SDK 回调注入点
  （`sampling_handler` / `elicitation_handler`）；未提供时不注册回调（SDK 默认明确拒绝，
  且不会在 initialize 握手宣称支持这些能力）。
- **非文本内容块**：`MCPToolResult.content_types` 记录块类型，`format_tool_result` 给出
  `[non-text content omitted: ...]` 占位说明（不静默丢）。

## 十、#92d 端到端验收与 issue #92 判据对照

验收落在 `tests/test_mcp_client_e2e.py`（真件全链路，本地 stub，不联网），
与 issue #92 / 设计 §十逐条对应：

- **无 `mcp.servers` 时与 v0.1.4 一致、启动不连接、不提前导入 SDK** ——
  `TestNoConfigBehavior`（新进程 assert：`mcp` 不在 `sys.modules`、无线程、无 manager、
  工具面 == `_apply_tool_visibility` 收窄后的基线；全禁用配置同样零副作用）。
- **stdio：按需连接 → schema 出现 → 只读调用成功** ——
  `TestStdioEndToEnd::test_config_to_schema_to_readonly_call_through_the_loop`
  （真 `agent_loop` + 假 LLM：模型看到的 tools 含 `mcp__stub__echo`，只读调用结果回到
  messages，run 租约归还为 0）。
- **未标 `readOnlyHint` 的写工具 → 既有审批链，按审批结果执行 / 拒绝** ——
  `TestStdioEndToEnd::test_unlabeled_write_tool_triggers_existing_approval_and_obeys_decision`
  （真 `ApprovalEngine`：批准后桩 server 收到调用；拒绝后不落地；只读工具不进审批；
  无 server 级免审批开关）。
- **Streamable HTTP / SSE 连接与调用** ——
  `TestRemoteTransports::test_streamable_http_connects_and_calls_via_registry`、
  `test_sse_connects_and_calls_via_registry`（真 127.0.0.1 SDK MCPServer 子进程）。
- **URL 不可达 / 超时返回结构化错误且不影响其它工具** ——
  `TestRemoteTransports::test_unreachable_and_timeout_are_structured_and_isolated`
  （connect refused + 黑洞 server 双失败：结构化 `MCPError` 子类 + server 名；
  `MCPDiscoveryResult` 记录错误；live server 与内置工具照常可用；只有失败 server
  的配置注册层告警不抛）。
- **长任务租约保持 / run 结束 idle 关闭 / 按需重连 / 缓存失效重新 discovery** ——
  `TestLeaseIdleAndCacheEndToEnd`（两条：长任务慢 LLM 期间子进程存活、结束后被 TTL 关闭、
  再调用新 pid；缓存命中不重连、换凭据/配置值后重建连接并重新 `tools/list`）。
- **两 Profile 同名 server 隔离、无 secret、`tool_policy` 冲突处理** ——
  `TestProfileIsolationEndToEnd`（独立连接/凭据/工具面/调用路由；缺失变量只失败该 Profile
  且错误只含变量名；p1 risky + p2 readOnly ⇒ 只收紧不降级 + stderr 告警、全局策略唯一；
  discovery/status/summary/schema/错误均不含凭据值）。
- **配置事实表**：`docs/design/configuration-facts.md` 由 `python3 scripts/gen-config-table.py`
  生成（`mcp.servers` / `mcp.idle_timeout_seconds` / `mcp.connect_timeout_seconds` 已被扫到）；
  事实表测试 `tests/test_config_facts_table.py` 钉住与代码同步。

## 十一、已知边界

- **保活 / 重连仅在有 run 租约时后台运行**：无租约的连接不后台心跳，空闲即按 TTL 关闭。
- **通知刷新依赖 server 主动发送**：不支持 `subscriptions/listen` 长连接的 server 不推送；
  仍可用 `discover(refresh=True)` 显式刷新。
- **只归一文本块**：`MCPToolResult.text` 只拼 `text` 块；图片 / 音频 / 嵌入资源只记类型
  （`content_types`）并输出占位说明。
- **`timeout=0` 的连接超时**：`connect_timeout_seconds` 下界 0.001；`idle_timeout_seconds`
  可以是 0（立即关闭）。
- **stdio 子进程的 stderr / 退出码** 由 SDK 处理；本层只把失败翻译成
  `MCPConnectionError`（含异常类型与文案）。
- **OAuth token 文件**：`$SHEPHERD_HOME/mcp-oauth/` 下的文件是敏感凭据，不应写入日志；
  诊断只报路径，不读值。
