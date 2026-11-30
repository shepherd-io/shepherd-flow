# 运行时事件钩子（Shepherd 内核）

> 面向读者：内核贡献者、运行时集成者、安全策略维护者
> 前置阅读：[工具系统](tool-system.md)、[审批与风险分级](approval.md)、[配置](configuration.md)
> 实现：`src/shepherd/core/hooks.py`；接入点：`src/shepherd/core/loop.py::agent_loop`

运行时事件钩子是在 Agent 生命周期的固定位置执行外部代码的扩展点。它不是业务状态机，也不是审批系统；它负责三件事：**在工具执行前守住边界、在关键事件后留下观测、在模型调用前后提供受控的上下文与指标**。

当前版本（v1）覆盖两个事件：`pre_tool_call`（守卫）与 `post_tool_call`（审计）。

---

## 一、边界

### 1.1 钩子不做什么

- **不替代审批**。需要持久化、可查询、可回放的决策走审批表与审批接口。
- **不替代工作项状态机**。状态迁移由命令服务负责，钩子只能阻止或观察一次工具调用。
- **不记录完整对话或完整工具结果**。钩子审计默认只记录元数据摘要。
- **不是沙箱**。钩子进程以网关用户身份运行，仍能访问该用户可访问的文件；真正的安全边界仍然是工具白名单、审批与操作系统权限。
- **不在热路径做慢查询或网络请求**。前置守卫必须有超时上限。
- **不做全局钩子**。v1 只做 Profile 级（不同实例/Profile 各自选择，互不误伤）。

### 1.2 两种接入方式

- **Shell hooks**：在管理员注册表里指向脚本；适合路径/命令正则、简单阻断和审计。本版唯一支持的形态。
- **Python 插件 hooks**：需要读数据库、判角色、创建审批的复杂策略，未来可通过内核模块接入；**不要**用 shell 钩子硬凑这类需求。

选择顺序：能用 shell 表达且无状态，就用 shell；需要业务上下文或持久化，才上插件。

---

## 二、为什么配置分两层

Profile 目录中的 `profile.yaml` **可能被智能体自己的文件工具修改**。如果允许 Profile 直接写：

```yaml
hooks:
  pre_tool_call:
    - command: /some/script        # ❌ v1 明确禁止
```

那么任何能写 Profile 的智能体都能在下一次网关重启后获得任意命令执行能力 —— 这是权限提升，不是 Hook 功能。

因此配置拆成两层：

- **注册表**（管理员维护）：定义 Hook 的 id、事件、命令、超时、失败策略。
- **Profile**（智能体可写）：只**选择**注册表里的 hook id 与工具匹配规则，不定义命令。

### 2.1 注册表

默认路径：`$SHEPHERD_HOME/hooks/registry.yaml`（`paths.get_hooks_dir()` 解析，不硬编码主机路径）。

部署要求（**内核强制校验，不是建议**）。威胁模型很直白：智能体以部署用户身份运行，**凡是它能写的东西，它都能改**，而注册表/脚本可改 = 下一次 run 可执行任意命令。

- 属主：注册表、`hooks/` 目录、`hooks/bin/` 目录、每个 `command[0]` 都必须属于**受信任管理员 uid**。
  - 默认 `0`（root）。
  - 非 root 部署用环境变量 `SHEPHERD_HOOKS_ADMIN_UID=<uid>` 声明管理员。该值只能来自**部署侧**（systemd `Environment=`），**绝不从 Profile 读取** —— 否则智能体写自己的 Profile 就能「自封管理员」。
- 权限：注册表 `0644`、目录 `0755`、脚本 `0755`。**group-writable 与 world-writable 一律拒收**（`S_IWGRP | S_IWOTH`）。
- `hooks/bin/` 必须与注册表同目录（`<hooks>/bin/`），`command[0]` 的 `realpath` 不得越界。
- 目录也要查属主：属主能在自己的目录里删/换文件，所以「文件是 root 的、目录是智能体的」并不安全。

一条命令按部署形态落盘（root 执行，`umask 002` 的系统必须显式 `-m`）：

```bash
install -d -m 0755 -o root -g root <SHEPHERD_HOME>/hooks <SHEPHERD_HOME>/hooks/bin
install -m 0644 -o root -g root registry.yaml <SHEPHERD_HOME>/hooks/registry.yaml
install -m 0755 -o root -g root tool-audit    <SHEPHERD_HOME>/hooks/bin/tool-audit
```

校验失败的错误信息会直接说明是哪一面不可信（`group-writable` / `owned by uid N, not the trusted administrator uid M`）。

示例：

```yaml
version: 1
hooks:
  prod-db-guard:
    event: pre_tool_call
    description: 阻断对生产库的直接写入
    command:
      - /opt/shepherd/hooks/bin/prod-db-guard
    timeout_ms: 5000
    fail_closed: true

  tool-audit:
    event: post_tool_call
    description: 工具调用元数据审计
    command:
      - /opt/shepherd/hooks/bin/tool-audit
    timeout_ms: 3000
    fail_closed: false
```

### 2.2 注册表字段与约束

- `version`：必须为 `1`。
- `event`：只允许 `pre_tool_call` / `post_tool_call`。
- `command`：**必须是非空数组**（不是 shell 字符串）。
  - `command[0]` 必须是绝对路径；`$VAR`、`~`、PATH 查找一律不接受。
  - `command[0]` 的 `realpath` 必须落在 `hooks/bin/` 之内（符号链接逃逸被拒绝）。
  - 必须存在、可执行、非 group/world-writable、属主为受信任管理员 uid。
  - 其余元素按普通 argv 传递，**不做环境变量展开**（`$AGENT_HOOKS/x` 会原样成为参数）。
- `timeout_ms`：取值 `100`–`30000`，缺省 `5000`。
- `fail_closed`：布尔。缺省语义：`pre_tool_call` 为 `true`（守卫默认从严），`post_tool_call` 强制为 `false`（审计永远 fail open）。
- `description`：可选字符串，仅用于阅读。
- 未知键直接报错（防止 `commnad` 这类拼写错误静默失效）。

### 2.3 Profile 配置

```yaml
hooks:
  enabled: true
  pre_tool_call:
    - id: prod-db-guard
      matcher: "terminal"
  post_tool_call:
    - id: tool-audit
```

语义：

- `enabled: false` 或缺失：不加载任何 Hook（连注册表都不读，行为回到接线前）。
- `id` 必须存在于注册表，且其 `event` 必须与所在段一致。
- `matcher`：工具名的 Python 正则，使用 `re.fullmatch`；不写表示匹配所有工具。
- Profile **不允许**写 `command` / `timeout_ms` / `fail_closed`（写了即配置错误）。
- 同一事件内按配置顺序执行。

### 2.4 启动校验（不静默降级）

`agent_loop` 起点构造 `HookRunner`，`hooks.enabled: true` 时：

- 注册表必须存在、可解析、版本匹配；
- Profile 引用的每个 id 必须存在且事件一致；
- matcher 必须能编译；
- 每条命令必须通过路径安全检查。

任一失败 → 抛 `HookConfigError`，该次 run **直接失败**（网关侧表现为明确报错），而不是「以为有守卫、实际没有」。

---

## 三、事件与执行语义

### 3.1 `pre_tool_call`

触发时机：`registry.execute(...)` 之前（参数已解析、工具策略检查之前）。

输入（stdin，JSON）：

```json
{
  "event": "pre_tool_call",
  "profile": "<profile-id>",
  "session_id": "s-...",
  "call_id": "call-...",
  "turn": 3,
  "cwd": "/path/to/workspace",
  "tool_name": "terminal",
  "tool_input": {"command": "sqlite3 ..."}
}
```

输出（stdout，JSON，二者都接受）：

```json
{"action": "allow"}
{"action": "block", "message": "生产库写入被 Hook 阻断"}
{"decision": "block", "reason": "..."}
```

退出码语义：

- `0` + 空输出 / `{}` / `{"action":"allow"}`：允许。
- `0` + `{"action":"block"}` / `{"decision":"block"}`：阻断。
- `2`：阻断（stdout 里的 `message` / `reason` 会作为原因）。
- 其它非零：按该 Hook 的 `fail_closed` 处理。
- 超时：按 `fail_closed` 处理。
- 输出无法解析：按 `fail_closed` 处理。

多个 Hook（同一事件内）：

- 顺序执行；第一个 `block` 立即停止后续 Hook。
- 被阻断 ⇒ **不执行工具**、不产生真实结果、不增加工具调用计数、不向人类播报 `tool_called` / `tool_done`。
- 回给模型的文本：`Hook <id> blocked tool <name>: <message>`。
- 阻断仍会在 `tool_result` 里占一个位置 —— 模型当轮就知道「这条路走不通」，不会以为已经执行。

### 3.2 `post_tool_call`

触发时机：`registry.execute(...)` 返回后（无论成功或异常）。

输入：

```json
{
  "event": "post_tool_call",
  "profile": "<profile-id>",
  "session_id": "s-...",
  "call_id": "call-...",
  "turn": 3,
  "cwd": "/path/to/workspace",
  "tool_name": "terminal",
  "status": "ok",
  "duration_ms": 42.7,
  "args_digest": "sha256:...",
  "result_digest": "sha256:...",
  "error_type": ""
}
```

约束：

- **不传**工具参数原文、**不传**工具结果原文（只传摘要哈希）。
- 返回值被忽略。
- 失败、超时、非零退出只写审计，**永远不改变工具结果**（fail open）。
- 多个 Hook 全部执行，不因前一个失败中断。

### 3.3 尚未提供的事件

`agent_start` / `agent_end` / `subagent_stop` / `on_session_start` / `on_session_end` / `post_llm_call` / `pre_gateway_dispatch` 在 v1 注册表里**不允许**出现。等子智能体生命周期与观测需求落地后再逐个开放，每开一个都必须先定清失败语义（守卫类 fail closed，观测类 fail open）。

---

## 四、执行器实现

- `asyncio.create_subprocess_exec(*command, ...)` —— 不经过 shell，不存在管道/重定向/命令替换。
- `start_new_session=True`：Hook 自成进程组，超时用 `killpg(SIGKILL)` 杀**整个组**（不只是父进程）。
- `stdin` 写入 JSON 载荷；`stdout` 最多保留 64 KiB；`stderr` 最多保留 4 KiB（超出部分继续读走但不保留，避免管道阻塞）。
- 环境变量白名单：`PATH` / `HOME` / `LANG` / `SHEPHERD_PROFILE` / `SHEPHERD_HOOK_ID` / `SHEPHERD_HOOK_EVENT`。**不传**模型 API Key、飞书 Token、数据库路径等敏感变量。
- `cwd` = 该 Profile 的工作区（不存在则不设置，避免子进程起不来）。
- 计时只覆盖 `registry.execute` 本体，不含 Hook 开销。

### 4.1 失败策略

- `pre_tool_call`：`fail_closed=true` ⇒ 异常、超时、非 0/2 退出、非法 JSON 全部阻断；`fail_closed=false` ⇒ 写审计后放行。
- `post_tool_call`：永远 fail open。

---

## 五、审计

`security/audit.py` 的 `AuditLogger` 新增 `hook_audit` 表（`CREATE TABLE IF NOT EXISTS`）：

- `session_id` / `profile` / `hook_id` / `event` / `tool_name`
- `decision`（`allow` / `block`；post 为空）/ `status`（`ok` / `timeout` / `non_zero_exit` / `invalid_output` / `spawn_error`）
- `exit_code` / `duration_ms`
- `args_digest` / `result_digest`（`sha256:` 前缀的摘要）
- `error_type` / `message_preview`（截断到 200 字符）
- `created_at`

只记录：元数据、摘要哈希、截断后的错误与阻断原因。

**禁止记录**：工具参数原文、工具结果原文、环境变量、Hook 的完整 stdout / stderr。`hook_audit` 故意不是工具载荷的副本 —— 需要取证时用摘要对照 `tool_audit`，而不是在 Hook 层再存一份原文。

审计写入失败**不得**改变裁决（守卫仍按原裁决执行，只在 stderr 打告警）。

---

## 六、接入位置

### 6.1 `core/loop.py`

`agent_loop` 在注册表就绪后立即构造执行器：

```python
hook_runner = HookRunner.from_profile_config(
    profile=profile or "",
    config=config,
    session_id=session_id,
    audit_logger=getattr(registry, "_audit_logger", None),
)
```

两个模型工具入口（空 input 分支 / 常规分支）统一走 `_execute_tool_with_hooks`，它是**全内核唯一的工具执行汇合点**：

1. 调 `pre_tool_call`；
2. 阻断 ⇒ 返回阻断文本，**不执行**、不计数、不播报；
3. 执行 `registry.execute`；
4. 计算耗时与结果摘要；
5. 调 `post_tool_call`（失败只落审计）；
6. 返回原始工具结果。

ReviewAgent 的 fork 工具调用（memory / skill_manage）也**走同一个入口**：网关通过 `hook_runner_factory` 把按实际 Profile 构造的 `HookRunner` 注入 `ReviewAgent`；工厂构造失败时跳过本轮审查，不静默绕过已声明的 Hook。入口测试见 `tests/test_review_agent_hooks.py`。

被阻断时仍写入 `tool_result` 块（模型必须知道被拦），并写 `hook_audit`。

现有行为（`reporter` 播报、`tool_loop_guard` 空转守卫、汇总模式的工具收窄）保持不变：Hook 关闭时 `HookRunner` 是 no-op，调用路径与接线前逐字一致。

### 6.2 `config_loader.py`

`DEFAULT_CONFIG` 新增默认块：

```python
"hooks": {"enabled": False}
```

Profile 的 `hooks:` 块随现有四层合并自然生效；注册表路径由 `hooks.py` 通过 `paths.get_hooks_dir()` 解析。

### 6.3 网关

不需要在 `run_feishu.py` 单独接线：`agent_loop` 是网关与 `core/kernel.py` 的共同入口。启用 Hook 的 Profile 在第一次 run 时会打印解析结果：

```text
[hooks] 🪝 profile=<id> pre=<id>[*matcher],... post=... cwd=...
```

---

## 七、验证方式

### 7.1 自动化

```bash
.venv/bin/python -m pytest tests/test_shepherd_hooks.py -q
```

覆盖：注册表校验（缺字段 / 未知事件 / 相对命令 / 越界 / 符号链接逃逸 / world-writable / 超时越界）、**部署可信度**（group-writable 注册表 / 脚本 / `hooks/` 目录 / `hooks/bin/` 目录；属主非受信任 uid 的注册表 / 脚本 / 目录；`SHEPHERD_HOOKS_ADMIN_UID` 默认 root、合法值与非法值）、Profile 越权（写 `command` 必报错）、决策解析（allow / block / exit 2 / 非法输出 / 超时 × fail_closed / fail_open）、`$AGENT_HOOKS` 不展开、环境白名单、stdout 上限、进程组清理、pre 阻断不执行/不播报、post 失败不改结果、`hook_audit` 不含原文、`agent_loop` 两个输入分支都接线。

ReviewAgent 的工具入口单独覆盖：`tests/test_review_agent_hooks.py`（pre block 不执行、配置损坏不绕过）。

同时 `tests/test_unknown_tool_selfcorrect.py` 钉住「唯一汇合点 + 两条分支入口」的源码形状。

### 7.2 手工（试点 Profile）

1. 在 `$SHEPHERD_HOME/hooks/registry.yaml` 注册一个 `post_tool_call` 审计 Hook（`fail_closed: false`）。
2. 在该 Profile 的 `profile.yaml` 写 `hooks.enabled: true` + 该 id。
3. 重启该 Profile 的网关（**由用户操作**），确认启动日志出现 `[hooks] 🪝 …`。
4. 让该 Profile 调用一次普通工具，检查 `journalctl` 与 `hook_audit` 各有一条记录、工具结果未变化。
5. 再注册一个 `pre_tool_call` 守卫（`fail_closed: true`）：先用无害命令验证 allow，再用危险命令验证 block，确认工具未执行且模型收到阻断文本。
6. 把 `hooks.enabled` 改回 `false` 重启，行为回到接入前（`hook_audit` 不再新增）。

---

## 八、风险与已知边界

- **钩子是护栏，不是沙箱**。Hook 进程与网关同用户，仍可读敏感文件；目标是防误操作与留痕，不是防恶意。运行用户可写的注册表/脚本会被内核**拒收**（属主 + 权限双重校验），但父目录（`$SHEPHERD_HOME` 本身）仍可能对运行用户可写 —— 那时智能体能做的只是**破坏性替换**（删/换 `hooks/`），下一次 run 会因属主不符而**明确失败**（而不是静默加载攻击者的注册表）。要消除这类 DoS，把 `hooks/` 部署到运行用户完全不可写的位置。
- **热路径延迟**。前置守卫必须设置短超时；任何网络调用都应移到观测层或 outbound。
- **文本层的解释器边界**。Hook 无法覆盖 `python3 -c`、`ssh`、`docker`、stdin/heredoc 等解释器逃逸；这些必须由工具策略与权限层处理。
- **审计不是唯一来源**。工具审计（`tool_audit`）仍然保留；Hook 审计只回答「Hook 做了什么」。
- **配置错误会拒跑**。`hooks.enabled: true` 而注册表缺失/非法时，该 Profile 的 run 会失败 —— 这是刻意的（宁可吵，不可静默无守卫）。
- **Hook 关闭时的保证**只到「不加载、不执行、不写审计」；它不清理历史 `hook_audit` 数据。

---

## 九、后续

1. **单 Profile 试点**（先只开 `post_tool_call` 审计，再开 `pre_tool_call` 守卫）。
2. `agent_start` / `agent_end`：等观测需求明确后开放，失败语义为 fail open。
3. `subagent_stop`：等 Shepherd 子智能体生命周期落地后再加。
4. Hook 管理 API / UI：暂不做，注册表由管理员直接维护。
