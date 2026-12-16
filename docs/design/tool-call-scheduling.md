# 工具调用并发调度

> 同一 assistant 消息里的多个工具调用怎么排：谁可以重叠、谁必须当屏障、结果怎么按模型顺序提交。
> **面向读者**：改 `core/loop.py` 工具执行段、或新增/调整内置工具并发声明的贡献者。
> **前置阅读**：[工具系统](tool-system.md)、[核心循环](core-loop.md)、[配置系统](configuration.md)

---

## 一、定位

模型可以在同一条 assistant 消息里发多个 `tool_calls`。落地前 `core/loop.py` 是
严格串行 `for tc in tool_calls: await ...`；本机制把「多调用」变成**宿主级调度**问题，
而不是 prompt 问题：

- 工具必须**显式声明**可并发（一元分类器）；缺省 / 非法参数 / 抛错 / 未知工具 ⇒ 独占；
- 连续的并发安全调用组成一个**并行组**；独占调用是**单例组 + 顺序屏障**；组之间严格串行；
- 并行组内用**滚动池**（`runtime.max_parallel_tool_calls`），按模型顺序启动、完成一个补一个；
- 结果恒按**模型原顺序**提交，与完成顺序无关（`tool_call_id` 一一配对）；
- 顺序敏感逻辑（interrupt、空转守卫、审批、审计、pre/post hooks）仍在模型顺序上串行；
  **只有 dispatch + 工具主体**真正重叠。

---

## 二、契约

### 2.1 工具声明：`is_concurrency_safe(args) -> bool`

工具声明 dict 里可带一个可选键 `is_concurrency_safe`（`src/shepherd/tools/concurrency.py`
放内置工具的分类器实现）：

- **同步纯函数**：只看本次调用已解析的参数，不做 I/O、不改任何状态；
- 返回 `True` = 工具承诺「**本次调用**可与任何同样返回 `True` 的并列调用任意重叠」。
  分类器是一元函数：调度器不比较两个调用、不证明资源相容 —— 工具自己保证
  （不直接改父会话状态；共享状态自己支持并发）；
- 缺省 / 参数不是 dict / 参数形状非法 / 抛异常 / 未知工具 / 返回值非真布尔 `True` ⇒
  一律**独占**（fail-closed，`ToolRegistry.is_concurrency_safe`）；
- 调度元数据**不进入** `get_schemas()` 给模型的工具清单（模型看不到「可并发」标记）。

### 2.2 Phase 1 的 opt-in 清单

- **并发安全（4 个）**：`read_file`、`search_files`、`web_search`、`session_search`。
  - `read_file` / `search_files` 的阻塞段（路径解析、文件 IO、子进程）在 handler 内走
    `asyncio.to_thread` —— 声明并发安全就必须真能重叠；在事件循环里同步做阻塞 IO 是假并发。
  - `web_search` 是真正的 async httpx；`session_search` 查询在专用线程池执行。
- **一律独占（无 classifier）**：`terminal`（不做「命令看起来只读」的启发式）、
  `write_file`、`write_signal`、`write_doc`、PTC / `run_code`、MCP 工具（`mcp__*`）、
  其余所有未声明工具。

### 2.3 调度分组

`plan_tool_groups`（`src/shepherd/core/tool_scheduler.py`）按 `tool_calls` 模型顺序切段：

- 连续 `safe` 调用 ⇒ 一个 `parallel` 组；
- 每个非 `safe` 调用 ⇒ 一个 `single` 单例组（顺序屏障）；
- 组之间严格串行（前一组的全部结果提交完之后才启动下一组）。

实例：`[safe(read A), safe(read B), exclusive(write), safe(read C)]`
⇒ `[read(A), read(B)]` → `[write]` → `[read(C)]`。

### 2.4 组内顺序围栏与滚动池

并行组使用 `ToolCallSequencer`（分阶段游标，四个阶段全按模型顺序推进）：

| 阶段 | 内容 |
|---|---|
| `STAGE_PRE_HOOK` | pre hook + `on_start` 播报 |
| `STAGE_PRE_EXEC` | 前置门禁：未知工具 / 未知参数 / 工具策略 / 审批 + 其审计落痕 |
| `STAGE_POST_EXEC` | 审计（`audit.db`）+ `ToolCallRecord` 落痕 |
| `STAGE_POST_HOOK` | post hook |

每个调用在每个阶段 `wait(stage, i)` → 执行阶段内容 → `done(stage, i)`；阶段之间的
空隙就是可以并发的**工具主体**。`ToolRegistry.execute(order_fence=...)` 只把
dispatch + handler 放在围栏之外（`RegistryOrderFence` 适配器）。

滚动池：组内同时在途调用数上限 = `runtime.max_parallel_tool_calls`（默认 4，min 1，
max 32；`1` = 全部串行）。独占组容量恒为 1。`max_parallel_tool_calls = 1` 或批次里
没有并发安全调用时，`sequencer = None`，走与落地前逐字一致的老路径。

### 2.5 失败 / 中断语义

- **interrupt 检查点**：每个工具启动前（模型顺序）。命中后停止补池，已启动的调用跑完并
  按模型顺序提交已有结果，**未启动的调用不执行、不伪造结果**；
- **空转守卫**（`core/tool_loop_guard.py`）：`observe` 在启动侧、`note_result` 在提交侧，
  都在模型顺序上串行；`halted` 停止本批剩余调用，`denied` 合成结果占位；
- **异常**：停止新派发、取消在途调用、重抛第一个错误；未经过的阶段由
  `ToolCallSequencer.abort(i)` 解开，后面排队的调用不会死等；
- **pre hook block**：调用不进入 execute / post hook，同样 `abort(i)` 解开它的顺序位。

---

## 三、与 DeepSeek Harness / Hermes 的对比

- **DeepSeek Harness**：每工具可选 `isConcurrencySafe(args)`（同步纯函数）；连续 parallel
  成组、exclusive 是屏障；滚动池 `maxParallelToolCalls`；pre/post-execute 按模型顺序、
  execute 并发、结果按模型顺序占槽提交。本实现直接采用这套**一元分类器 + 分阶段顺序围栏**。
- **Hermes**：按工具名白名单（`_PARALLEL_SAFE_TOOLS`）+ **路径级读写冲突检测**（reader↔reader
  可重叠、与 writer 路径重叠则拆段）+ 强制屏障名单。本实现**不做路径级冲突检测**（Phase 2
  及以后；保持分类器一元契约简单可靠，写类工具整体独占），也不做 PTC 内部并发与 subagent 并发。

---

## 四、与当前 loop 的边界

- **改了什么**：`core/loop.py` 的工具执行段从单层 `for` 循环改为「分组 → 滚动池 → 顺序提交」；
  `_execute_tool_with_hooks` 增加 `sequencer` / `order_index` 参数（默认 `None` ⇒ 老行为）；
  `ToolRegistry` 增加 `is_concurrency_safe`；`ToolRegistry.execute` 增加可选 `order_fence`
  （把前置门禁 / 审计 / handler 拆成三段只为让围栏能插在中间，默认 `None` 时行为逐字不变）。
- **没改什么**：消息装配（assistant `tool_use` 块与 `tool_result` 块的顺序 / 配对）、
  steering 注入、interrupt 出口、上下文截断（`cap_tool_result_content`）、审批引擎语义、
  hooks 语义、工具策略（可见性 / 收窄）、`runtime.tool_result_max_chars`、workspace 载荷与
  context budget。
- **不碰**：`#151` prompt packs / `reasoning_effort` / provider dialect；路径级写冲突；
  PTC 内部并发；subagent 并发。

---

## 五、配置

`runtime.max_parallel_tool_calls`（默认 `4`，min `1`，max `32`，`writable_by=agent`）：
并行工具组滚动池上限；`1` = 串行。登记在 `config_loader.DEFAULT_CONFIG`、
`config_schema.CONFIG_SCHEMA`、`config_validator`（越界 / 非整数报 `VALUE_INVALID`），
消费者表见 [configuration-facts.md](configuration-facts.md)。解析入口
`core/loop.py::resolve_max_parallel_tool_calls`（非法值回落内置默认，超上限夹到上限）。

---

## 六、代码位置

- `src/shepherd/tools/concurrency.py` —— 四个 opt-in 工具的一元分类器
- `src/shepherd/tools/registry.py` —— `is_concurrency_safe` / `execute(order_fence=...)`
- `src/shepherd/core/tool_scheduler.py` —— `plan_tool_groups` / `ToolCallSequencer` /
  `RegistryOrderFence`
- `src/shepherd/core/loop.py` —— `resolve_max_parallel_tool_calls`、分组调度与顺序提交、
  `_execute_tool_with_hooks` 的阶段围栏
- `src/shepherd/tools/read_file.py`、`search_tool.py` —— 阻塞段 `asyncio.to_thread`

---

## 七、验证方式

```bash
# 调度器 / 分类器 / 重叠 / 屏障 / 池上限 / 中断 / 顺序提交
python -m pytest tests/test_tool_call_scheduler.py -q

# 顺序敏感路径零回归：hooks / interrupt / 空转守卫 / 未知工具 / 结果截断 / 读文件分层
python -m pytest tests/test_shepherd_hooks.py tests/test_interrupt.py tests/test_tool_loop_guard.py \
  tests/test_unknown_tool_selfcorrect.py tests/test_tool_result_cap.py tests/test_read_file_tiers.py -q

# 配置事实表与校验
python -m pytest tests/test_config_schema.py tests/test_config_validator.py \
  tests/test_config_facts_table.py -q
```
