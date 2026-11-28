# 运行时事件钩子

> 面向读者：内核贡献者、运行时集成者、安全策略维护者
> 前置阅读：[工具系统](tool-system.md)、[审批与风险分级](approval.md)、[对外接口与状态完整性](api-and-state-integrity.md)

运行时事件钩子是在 Agent 生命周期的固定位置执行外部代码的扩展点。它不是业务状态机，也不是审批系统；它负责三件事：**在工具执行前守住边界、在关键事件后留下观测、在模型调用前后提供受控的上下文与指标**。

---

## 一、边界

### 1.1 钩子不做什么

- 不替代审批。需要持久化、可查询、可回放的决策走审批表与审批接口。
- 不替代工作项状态机。工作项状态迁移由命令服务负责，钩子只能阻止或观察一次工具调用。
- 不记录完整对话或完整工具结果。钩子日志默认只记录元数据摘要，避免密钥和用户内容落盘。
- 不在热路径做慢查询或网络请求。前置守卫必须有超时上限。

### 1.2 四种接入方式

- **Shell hooks**：在运行时配置文件的 `hooks:` 块中指向脚本；适合路径/命令正则、简单阻断和 JSONL 审计。
- **Python 插件 hooks**：通过 `ctx.register_hook()` 注册；适合需要读数据库、判角色、创建审批、做幂等的复杂策略。
- **Gateway hooks**：只跑在网关进程，适合启动、会话、消息级观测。
- **Outbound webhooks**：把事件推给外部监控或告警系统；只观测，不能阻断。

选择顺序：能用 shell 表达且无状态，就用 shell；需要业务上下文或持久化，才用插件；只做指标和告警，用 outbound。

---

## 二、已有钩子

当前运行时已经有两条钩子，不应重复实现：

- `pre_llm_call`：流程规则注入。它把匹配到的规则追加到本轮用户消息，用于在模型调用前补充上下文。
- `gateway:startup`：网关启动后的就绪播报。

新增钩子必须与这两条共存：

- 不要再注册一个做同类上下文注入的 `pre_llm_call`，否则同一段规则会被注入两次，增加 token 并干扰提示缓存。
- 需要新的启动动作时，先看 `gateway:startup` 是否已经覆盖；不要重复播报。

---

## 三、建议补的钩子

### 3.1 `pre_tool_call`：工具执行前守卫

用途：

- 阻止递归删除、强制推送、重置工作区、直接写生产数据库、重启系统服务等高风险命令。
- 阻止写入工作区和允许目录之外的路径。
- 阻止读取明显属于凭据目录的文件。
- 对需要人工确认的操作，返回阻止并提示走审批，而不是静默放行。

实现建议：

- 第一版用 shell，规则是路径和命令的正则/前缀判断；`fail_closed: true`，脚本崩溃、超时、输出无法解析时都阻断。
- 需要按项目角色判断时，再把策略判断迁到 Python 插件；shell 只做转发。
- 返回 `{"decision": "block", "reason": "..."}`；也可以用退出码 2 阻断，但返回 JSON 更利于记录原因。
- 只做护栏，不做对抗。能改脚本的人仍然可以绕过；目标是防误操作，不是防恶意。

### 3.2 `post_tool_call`：工具执行后审计

用途：

- 记录工具名、状态、耗时、错误类型、参数摘要。
- 为「声称完成」提供可交叉校验的调用痕迹。
- 统计高频失败和慢调用。

实现建议：

- shell 脚本写 JSONL，按天轮转，保留有限天数。
- 不记录 `args` 原文和 `result` 原文；参数摘要用哈希，避免密钥和用户内容落盘。
- 审计失败默认 fail open：日志写不进去不能阻断主流程。
- 需要集中查询时，由采集器把 JSONL 送进审计库；不要在钩子里同步写 SQLite。

### 3.3 `subagent_stop`：子智能体结束

用途：

- 记录父子会话、子智能体角色、状态、耗时。
- 追踪委派链：谁把任务派给谁、成功还是失败、是否超时。
- 为多智能体协作的事后复盘提供最小事实。

实现建议：

- 只记录 id、角色、状态、耗时；不记录 `child_summary` 原文，避免项目内容进入日志。
- 与 `subagent_start` 配对使用；如果只上一条，至少上 `subagent_stop`，因为它带结果。
- 事件写 JSONL 或走 outbound webhook，不阻塞子智能体退出。

### 3.4 `on_session_start` / `on_session_end`

用途：

- 记录会话开始、结束、完成/失败/中断。
- 统计会话时长和异常退出。
- 不记录消息内容。

建议：

- 第二期再做；先确保工具审计和子智能体事件稳定。
- `on_session_end` 的 `completed`、`failed`、`interrupted` 是三个不同状态，不要合并成「结束」。

### 3.5 `post_llm_call`

用途：

- 记录响应长度、模型、平台、耗时。
- 观察异常响应和空响应。

建议：

- 只做指标，不记录 prompt 和 response 原文。
- token 用量优先用 `post_api_request`，不要从文本长度猜。
- 与 `post_tool_call` 分开：一个看模型，一个看工具，不要混成一个大日志。

### 3.6 `pre_gateway_dispatch`

用途：

- 群聊里只在被提及时响应。
- 去重、限流、人工接管、按策略路由。

建议：

- 权限很高，能改写或跳过入站消息；第一版不启用。
- 只有出现具体的群聊误触发、重复消息、限流问题时再上，并且用 Python 插件，不用 shell。
- 必须 fail open：钩子异常时消息仍应进入正常分发，否则会静默丢消息。

---

## 四、不推荐的做法

- **用钩子记录完整对话**：隐私风险高，审计价值低；需要对话审计时走专门的会话存储策略。
- **用钩子替代审批**：钩子没有持久化请求、决策人、超时和回放；审批必须走审批表。
- **在 `pre_tool_call` 里查大表或发网络请求**：工具调用是热路径，慢钩子会拖垮整个回合。
- **再加一个 `pre_llm_call` 注入同类规则**：会和现有流程注入叠加，增加 token 和缓存失效。
- **把所有事件都写成阻塞钩子**：只有安全守卫需要 fail closed，其他都应该 fail open。

---

## 五、配置样例

```yaml
hooks:
  pre_tool_call:
    - matcher: "terminal"
      command: "$AGENT_HOOKS/tool-guard.sh"
      timeout: 5
      fail_closed: true
    - matcher: "write_file|patch"
      command: "$AGENT_HOOKS/path-guard.sh"
      timeout: 5
      fail_closed: true
  post_tool_call:
    - matcher: "terminal|write_file|patch|delegate_task"
      command: "$AGENT_HOOKS/tool-audit.sh"
      timeout: 3
  subagent_stop:
    - command: "$AGENT_HOOKS/subagent-event.sh"
      timeout: 3
```

`AGENT_HOOKS` 指向运行时的用户钩子目录，不放在临时目录；每个脚本从标准输入读取 JSON，先判断事件字段，再决定放行或阻断。

---

## 六、事件形状

### 6.1 工具前

至少包含：

- `tool_name`、`tool_input`、`session_id`、`cwd`。
- 可选：`task_id`、`turn_id`、`tool_call_id`。

返回：

- `{}`：放行。
- `{"decision": "block", "reason": "..."}`：阻断。
- `{"decision": "approve", "message": "..."}`：转审批；是否支持取决于运行时版本。

### 6.2 工具后

至少包含：

- `tool_name`、`status`、`duration_ms`、`error_type`、`session_id`。
- 可选：`task_id`、`turn_id`、`tool_call_id`、`args_digest`。

返回值被忽略。

### 6.3 子智能体结束

至少包含：

- `parent_session_id`、`child_session_id`、`child_role`、`child_status`、`duration_ms`。
- 可选：`parent_turn_id`、`child_summary_length`。

返回值被忽略。

---

## 七、安全

- 钩子脚本以运行时的完整用户权限执行，等同于 shell 配置或 cron；只引用自己写过或完整审阅过的脚本。
- `pre_tool_call` 守卫必须 fail closed；审计和观测 hook 必须 fail open。
- 不在脚本里 `eval` 用户输入，不做 `curl | bash`。
- 日志不写 token、cookie、完整命令中的密钥；参数摘要用哈希，不存原文。
- 多 profile 共享钩子目录时，规则按 profile 配置；不要让一个 profile 的守卫误伤另一个。
- 变更钩子后跑运行时的钩子诊断命令，检查可执行位、允许列表、脚本漂移和 JSON 输出。

---

## 八、验证

- 用运行时的钩子测试命令，对危险命令返回 block，对安全命令返回 `{}`。
- 钩子诊断命令无错误；脚本超时或崩溃时，守卫阻断、审计放行。
- 一次工具调用产生一条审计记录，字段齐全，且不包含参数原文和结果原文。
- 一次子智能体调用产生一条 `subagent_stop` 记录，父子 id 和状态正确。
- 重启网关后钩子加载；现有流程注入不重复。
- 日志按天轮转，磁盘占用有上限。

---

## 九、风险

- **钩子是护栏，不是沙箱**。拥有脚本写权限的人可以绕过；真正的安全边界仍然是工具白名单、审批和操作系统权限。
- **热路径延迟**。前置守卫必须设置短超时；任何网络调用都应移到异步观测或 outbound。
- **日志泄露**。工具参数和结果可能含密钥；默认只记元数据，任何原文记录都需要单独的脱敏评审。
- **重复注入**。多个 `pre_llm_call` 会叠加；新增上下文前先确认现有注入链。
- **跨 profile 误伤**。共享脚本加 profile 配置时，规则的作用域必须显式；不要用全局规则覆盖所有实例。
