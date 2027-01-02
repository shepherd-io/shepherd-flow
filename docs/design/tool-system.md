# 工具系统

> Agent 能「动手」的边界：工具如何定义、注册、授权、执行，以及执行痕迹如何被追溯与校验。
> **面向读者**：新增工具、调整工具权限或审计的贡献者。
> **前置阅读**：[技能系统](skills.md)、[审批与风险分级](approval.md)、[架构总览](../architecture.md)

---

## 一、定位：脑子与手

> **技能装的是脑子，工具装的是手。**

- **技能**（skills）——告诉模型「怎么做」：方法、规范、可复用的流程（见[技能系统](skills.md)）
- **工具**（tools）——让模型「真的做到」：读写文件、执行命令、检索、发消息、操作系统状态

二者正交：技能可以要求「用某个工具完成某步」，但工具不感知技能。这个分工决定了本模块的设计取向——**工具只负责可靠执行与可追溯，不承载方法论**。

---

## 二、工具的定义与注册

每个工具是一个包含四项的声明：

| 字段 | 作用 |
|---|---|
| `name` | 唯一标识（模型按名调用） |
| `description` | 何时该用（模型的主要判断依据） |
| `input_schema` | 参数的 JSON Schema（模型据此生成调用参数） |
| `handler` | 异步实现（真正执行） |

**注册**：把工具声明注册进注册表；注册表负责按模型要求的格式导出工具清单（当前为 Anthropic 格式的 tool schema）。模型看到的工具面 = 注册表内容 + 该实例的工具白名单（见第五节）。

---

## 三、工具分类与安全等级

### 3.1 工具集开关（权限维度）

实例通过**工具集（toolset）**声明自己启用哪些能力域，当前四个开关：

| 工具集 | 覆盖 |
|---|---|
| `file` | 文件读写、补丁编辑、文件搜索、语法检查 |
| `terminal` | 命令执行 |
| `web` | 联网搜索 |
| `messaging` | 消息发送、智能体查询、信号写入 |

模型只能看到并调用**已启用工具集内**的工具（见第五节，能力边界即安全边界）。

### 3.2 工具功能分组

| 分组 | 工具 |
|---|---|
| **文件与检索** | `read_file`、`write_file`、`patch`、`search_files`、`list_dir`、`git`（只读六动作）、`syntax_check`、`write_doc`（条件工具，见下） |
| **执行** | `terminal` |
| **网络** | `web_search` |
| **通信与协作** | `send_message`、`list_flute_agents`、`write_signal` |
| **需求与任务** | `story`（六动作：create / list / view / bind / flow_bind / owner）、`story_flow`（四动作：start / progress / advance / complete）、`story_archive`、`story_delete`、`todo` |
| **技能与记忆** | `skill`（五动作：view / list / create / patch / archive）、`skill_manage`、`memory` |
| **数据与观测** | `db_query`、`gen_inventory` |

**新增工具时**：先确定它属于哪个工具集（决定谁能用），再声明风险等级（决定是否需审批）。

> **工具面增删的实测依据（0.8.0 · #232 设计）**：terminal 占全部工具调用近一半的实证、
> 可复算的分类法与形状信号、以及「哪些替代工具先做 / 哪些不做」见
> [terminal 的分类与替代工具](terminal-alternatives.md)。本表同步增补：
> `list_dir` **已落地**（M2 · 单动作 · 只读 · 汇总回合可用）；只读 `git` **已落地**
> （M4 · 六动作 status / log / diff / show / branch_list / rev_parse · 全部只读 · 汇总回合
> 可用 · **写动作不进工具面**）。

### 3.2.1 条件工具（按 Profile 授予）· Conditional tools

有的工具是**某个职责的专属通道**，而不是所有 Profile 的基座能力。`write_doc` 即其一：
它只能把 Markdown 写进**固定文档根目录**（`SHEPHERD_DOC_ROOT`，必须显式配置，不内置部署路径），只接受 `.md` / `.markdown`，越界 / `..` /
symlink / 非 md / 目标为目录 / 空内容 / 超 2 MiB **一律拒绝**，写入走「同目录临时
文件 + `os.replace`」原子落地。

装配规则（`core/loop.py::_apply_tool_visibility`）：**只有** Profile 显式点名
（白名单模式写 `capabilities.allowed_tools`，黑名单模式写 `capabilities.enabled_tools`）
`write_doc` 时，才懒 import 并注册进 registry，再执行 `restrict_to` ——
「点名才装」这条纪律不变，变的只是点名写在哪张表里（§5.3）。

- 未点名的 Profile（含所有旧 Profile）工具面**逐字不变**（基座仍 27 个，看不见 `write_doc`）
- 声明用 `tool_policy.declare(..., conditional=True)` 标注；防漂移守卫对「声明存在但
  基座注册表里没有」不作违规判定 —— 那是设计，不是漂移
- 它**不**替代 `write_file`：作用域是「固定根 + 单格式」，不是通用写盘

A conditional tool is granted per profile: it is registered only when
`capabilities.allowed_tools` names it, so profiles that don't ask for it keep an
unchanged tool surface.

### 3.3 安全等级

每个工具在执行前被归入风险等级（**只读 / 工作区写 / 外部写 / 危险**），等级决定是否需要人工审批：

- **只读**：无副作用，直接执行
- **工作区写**：默认放行（`smart` 模式）
- **外部写 / 危险**：需审批

细节与失败语义见[审批与风险分级](approval.md)。**新增工具必须声明其风险等级**——未声明应按保守值处理，不能默认放行。

---

### 3.4 动作组合 vs 工具拆分（判据）

**结论先行**：本仓的最小单位**不是 CRUD 动词，而是「一个能被播报、能被授权、能被判别的概念」**
—— 按**概念**合，按**责任边界**拆。

**判据（按优先级，从硬到软）**：

1. **风险 / 审批是否同档**？不同 ⇒ **拆** —— 最硬的一条：审批与白名单在本仓是
   **工具 × 动作**粒度的（见 §5.2「策略粒度 = 工具 × 动作」），把审批动作与普通动作合进一个工具，
   等于把审批粒度粗化到整个工具（"看进程"也会被拖进审批）
   > 🔴 **联动纪律**：**合并工具是安全的，前提是策略看得见动作。**
   > 判定入口必须吃「工具 + 动作」，否则合并 = **静默改权限** —— 名字级只能
   > 「一起给」或「一起不给」：一起给就放出了没人想放的那个动作（静默放宽），
   > 一起不给就把设计明文允许的动作也收掉了（`story_flow` 的 advance / complete
   > 就是这么丢的）。⇒ 合并前先确认该工具的动作**都**在声明里分档写清（§5.2 的
   > `"policy"` 键），并由防漂移守卫钉住。
2. **白名单是否需要不同**？（某实例只该"看"、不该"改"）⇒ 拆
3. **参数集重叠 < 一半**？⇒ 拆 —— 合了只会让 schema 里一半字段永远用不上，模型更容易传错
4. **是否同一对象、同风险、动作数 ≤ 8**？⇒ **合**
5. **能否一句话说清"这个工具管什么"**？说不出 ⇒ 拆

**合并时必配的两条纪律**：

- `description` **逐动作写一句**（否则发现性下降 —— 外部框架把工具拆开，正是为了让每段说明独立）
- 动作级文案 / 图标**同批登记**（§5.2），别只加动作不加登记
- 每个动作**声明策略属性**（`risk` / `approval` / `summary_turn` / `class`），
  与 `input_schema` 的 `enum` **同批改**（同增同减；守卫两个方向都查，见 §5.2）

**现状**：共 21 个工具，审批类只有 3 个（`project_create` / `story_archive` / `story_delete`）。
合并式已有 `cron` / `process`（五动作）/ `skill`（五动作）/ `story`（六动作，含二级动作
`owner.view` / `owner.transfer`）/ `story_flow`（四动作）/ `story_approval`；
`story_*` 家族已从 12 个逐动词工具收敛为 `story` + `story_flow`（**审批三类仍独立** ——
风险不同档 ⇒ 判据 1 要求拆）。
**全部 21 个工具都已带动作级策略声明**（`"policy"` 键，§5.2），
防漂移守卫 `tool_policy.validate` 在装配处跑一遍（`_build_registry`）。
合并的收益不止"省工具数"（三处登记随之变少），还有**规划友好** —— 模型一次就读到
"这几个动作属于同一个工具"，不会再猜"能不能归档"。

**已合并实例：技能家族**（`skill_view` + `skills_list` + `skill_publish` ⇒ `skill`）。
按判据 1 走：五个动作**全部非审批**（读 view/list；写 create/patch/archive 走
**工具内角色门禁**，`standard` 调用被拒且不落写）⇒ 风险同档 ⇒ 合。
两条配套纪律都落到了：`description` 逐动作一句；动作级文案与图标同批登记（§5.2）。
**旧名不保留别名** —— 注册表里只有 `skill`，模型侧看不到旧三兄弟
（判据：`tests/test_skill_tool.py::TestToolDefinition::test_registry_exposes_only_the_merged_name`）。

> 合并的边界提醒：`skill_manage` **不进这个工具** —— 它写的是 L3 私有层（各实例自主生长），
> 与 L2 共享层发布的**治理通道**不是一回事（判据 2：白名单 / 治理要求不同）。

---

## 四、执行管线与审计

```
模型请求调用
   ↓
① 分段调度（同一消息里的多个调用）—— 连续并发安全调用 = 并行组（滚动池）；独占调用 = 屏障
   ↓（组内仍在模型顺序上串行：pre hooks → 审批门 → 审计落痕 → post hooks）
② 执行 handler
   ↓
③ 记录调用轨迹（工具名 / 入参 / 成功与否 / 错误 / 结果）
   ↓
④ 结果按模型原顺序返回模型
```

并发分组的契约、顺序围栏与配置见 [工具调用并发调度](tool-call-scheduling.md)。

### 4.1 审计轨迹的作用

调用轨迹不只是日志，它还被**用于校验**：

- 流程的执行被声明了「必须完成的步骤」——轨迹用来交叉校验「声称已完成」是否**真的有对应调用**
- 没有对应调用痕迹的「完成」不被接受（见[流程引擎](flow-engine.md)与 ADR 中「流程推进硬校验」）

这是把「语义要求」变成「结构约束」的关键一环：**没有痕迹的完成不算完成**。

**判据口径（引用物核验）**：交叉校验不看回复的措辞，看回复里**提到的对象**。
抽出可验证引用物（仓库相对路径、表名、需求/任务标识、URL、commit SHA 等），逐个判定四态：

- `IN_TRAIL` —— 本轮调用轨迹里有对应调用（调用记录模型伪造不了）⇒ 通过
- `RESOLVABLE` —— 轨迹没有，但对象在系统里真实可解析（文件系统 / 版本控制 / 运行库）⇒ 通过
- `MISSING` —— 两处都不成立 ⇒ 判违规。**这才是可证伪的真编造**
- `NO_TRAIL` / `UNVERIFIABLE` —— 轨迹不可得，或本机无法离线判定 ⇒ **只记录，不下拦截结论**

**轨迹的三态**（GitHub #366）：「不可得」「空轨迹」「真实轨迹」口径不同，不得混用：

- **不可得**（本轮没有轨迹来源，如 run 抛异常 / 旧签名替身）——「本轮无对应调用」无法证伪 ⇒
  普通引用物只记录 `NO_TRAIL`；
- **空轨迹**（轨迹可得但**确实零工具调用**）——「无对应调用」**可证伪** ⇒ 未解析的引用物判 `MISSING`；
- **真实轨迹**（非空调用记录）—— 先看引用物是否被覆盖（`IN_TRAIL`），未覆盖再查系统。

标准执行（无 Flow Manifest 的普通回合）的循环同样把**本轮**调用轨迹带回
（`RunOutcome.tool_call_records`），所以普通回合拿到的是后两态而不是「不可得」。

**存在性-only 证伪**：`KIND_PATH`（**必须带目录分量**）与 `KIND_COMMIT` 的解析域在本机封闭 ——
0 命中即已证伪，**即便轨迹不可得**也判 `MISSING`（拦截级）。裸文件名、URL、命令行、表名
不在此列（同名对象可能来自别处 / 可能是别的部署的库）⇒ 仍按轨迹口径判，只记录不误杀。

**commit 引用**（`KIND_COMMIT`）：识别 7–40 位十六进制（须同时含数字与 a–f 字母，
反引号内或 commit/merge/rebase 语境里才算；UUID / 纯数字 / 普通 hex 不算），
用**当前项目仓库**的 `git cat-file -e <sha>^{commit}` 验证。仓库不明确（0 个或多个）或
命令不可用 ⇒ 不可验证，**不得伪造成 `MISSING`**。

位移原则：**只拦可证伪的**。轨迹不可得时「无对应调用」无法证伪，故宁漏不误；
纯形容词式的完成声明（只说「检查完了」而不给出对象）同样只记录。
（推导与事故见[复盘](../postmortem/2026-09-26-postloop-guard-false-positive.md)；
循环后校验侧的范围与出口纪律见[流程引擎](flow-engine.md) §4.3。）

### 4.2 审批采用观察者模式

审批引擎通过注入（`set_approval_engine`）挂接到注册表；**未注入时行为与无审批完全一致**。

好处：工具实现不需要知道审批存在；测试可只加载工具；部署可按需开启。

### 4.3 `success` 的语义：失败不许记成成功

`ToolCallRecord.success` 是**交叉校验的输入物**（§4.1），它一旦说谎，「没有痕迹的
完成不算完成」这道闸就整体失效。因此它的判据必须覆盖工具的**全部**失败出口：

- handler **抛异常** ⇒ 失败（原本就认）；
- handler **返回自述失败的字符串** ⇒ 失败（`Error: …` / `Error …` / `❌ …`，看**首行**）；
- `terminal` 的**非零退出** ⇒ 失败（它不返回 `Error:` 串，只把 `[exit code: N]`
  追加成最后一行，看**末行**）。

只认「首/末行」是为了不误伤正文：命令把 `Error:` 打进日志、`grep` 命中一行
`Error: …` 都属于合法输出。**已知取舍**：命令输出的**首行本身**就是 `Error: …` 时会被
记成失败 —— 过渡期取保守方向（宁可把成功标成失败：审计里看得见、不会产生假 ✅；
反方向正是要修的病）。

⚠️ 字符串嗅探是**过渡态**。它的漏项（例如 `terminal` 的超时既不算成功也不算失败）
不会靠再补前缀解决 —— 结构性解法是 handler 返回
`ToolResult(ok, content, error)`，注册表只认这个契约。在那之前，本节两条规则是
`success` 的全部语义。

---

## 五、权限与可见性

- **可见性三层**：默认由**工具自己的风险档**决定（含任一 `read_only` / `safe_write` /
  `risky_write` 动作 ⇒ 可见；全部动作 `dangerous` ⇒ 隐藏），Profile 再用
  `disabled_tools`（减法）/ `enabled_tools`（加法）微调 —— 见 §5.3
- **能力边界即安全边界**：不给某实例 `terminal`，它就无法执行命令——这是最外层、也是最有效的一道限制
- **可见 ≠ 可执行**：看得见不等于调得动；`risky_write` / `dangerous` 动作仍走动作级审批（§5.2）
- **技能不能自行扩权**：技能可以建议使用某工具，但不能绕过可见性名单，更不能绕过审批

### 5.1 边界必须可见（时间预算 / 输出上限）

工具的"边界"（**时间预算** / 输出上限 / 条数上限）必须**模型可见、环境可配、一处登记**。
只写在代码里的边界等于没有边界：模型没法按它规划动作，人也不知道它存在 —— 撞上才知道。
而**超时那一刻副作用已经发生**（改过的文件 / 发过的请求 / 重启过的服务都不回滚）；
看不见边界 ⇒ 只能重跑 ⇒ **副作用重放**。

登记处：`src/shepherd/tools/tool_limits.py`（**一处登记，别处引用**；对齐 Hermes 的
`tools/tool_output_limits.py`）。

| 工具 | 边界 | 默认 | 上限 | 可调出口 |
|---|---|---|---|---|
| `terminal` | 前台时间预算 | 180s | 600s | `SHEPHERD_TERMINAL_TIMEOUT` / `SHEPHERD_TERMINAL_MAX_TIMEOUT` |
| `search_files` | 子进程超时 | 30s | 300s | 工具参数 `timeout`（schema 已暴露） |
| `search_files` | 单条结果行 / 总输出 | — | 2000 字符 / 50 KB | 代码常量（只读） |
| `search_files` | 上下文行数 `context` | 0 | 5 | 工具参数 `context`（0–5；超上限**拒绝**，不静默截断） |
| `list_dir` | 返回条目数 `limit` | 200 | 500 | 工具参数 `limit`（超上限拒绝，不静默截断） |
| `list_dir` | 向下层数 `depth` | 1 | 3 | 工具参数 `depth`（0–3；超 3 拒绝） |
| `list_dir` | 输出字节 / 遍历访问数 | — | 50,000 字节 / 20,000 条 | 代码常量（只读；截断与上限都写进输出） |
| `list_dir` | 墙钟预算 | — | 5s | 代码常量（只读；超时写明结果不完整） |
| `git` | 子进程超时 `timeout` | 15s | 60s | 工具参数 `timeout`（超上限拒绝，不静默截断） |
| `git` | `log` 条数 `limit` | 20 | 200 | 工具参数 `limit`（超上限拒绝，不静默截断） |
| `git` | `diff` 上下文行数 `context` | 3 | 10 | 工具参数 `context`（0–10；超上限拒绝） |
| `git` | 输出字节 | — | 50,000 字节 | 代码常量（只读；截断保头 + 尾标） |

**五条规则**（`terminal` 是本轮落地样板）：

1. **默认值照 Hermes**：180s（3 分钟）—— 构建 / 安装 / 脚本 / git / 联网都够用
2. **超上限 = 明确拒绝**（**本条不执行**）+ 指路后台跑，**不截断**
   （截断会让调用方以为"我给了 900s"，而实际只有 600s，且毫无提示）
3. **超时不丢输出**：`TimeoutExpired` 之后照样把管道读空并返回，输出里明说
   「**超时 ≠ 没执行**，副作用可能已经发生」—— 让调用方**看输出判断做到哪**，而不是盲重跑
4. **超时杀整组**：`start_new_session=True` + `killpg`。`shell=True` 时脚本自己起的进程是
   **孙进程**，只杀直接子进程 = "脚本已死、副作用还在继续"的半执行残留
5. **未知参数在执行前说清楚**：列出「不支持的参数 / 可用参数 / 本条未执行」，
   不再把裸 `TypeError` 丢给模型（它只会猜第二遍）

> **事故背景**（本次落地的直接动因）：一条 46s 的重启脚本撞上写死的 30s 上限 ⇒
> 进程组被杀、输出全丢 ⇒ 调用方看不到跑到哪 ⇒ **整脚本重跑** ⇒ 生产服务被重启 6 次，
> 其中 2 次是"重跑"带来的。整条链上没有任何一处报错。

### 5.2 长任务的三个承诺（后台 · 句柄 · 完成可见）

**判据**：一次长任务（构建 / 测试 / 部署 / 巡检 / 批量重启）必须同时满足三条 ——
**不占前台预算**、**有可引用的句柄**、**完成/失败看得见**。缺任何一条，长任务就会退化成
"人肉轮询"：用 shell 手工把监督功能拼出来。

**实测动因**（某部署近 400 次 `terminal` 调用）：**24 次**用 `sleep` 撑时间，声明时长合计
**≈ 22 分钟**；其中 9 次 `sleep ≥ 60s`，且**绝大多数"等满了"**（不是在等条件，是在赌时间）。
典型形态就是手工拼装监督：

```bash
nohup .venv/bin/python -m pytest -q > /tmp/x.log 2>&1 &   # 自己起后台
sleep 240; tail -35 /tmp/x.log                            # 盲等 + 捞尾巴
pgrep -f "pytest" >/dev/null && echo running              # 探活当完成判据
```

代价：盲等赌时间（早完白等、晚完白轮）；吃掉前台预算；`pgrep` ≠ 完成（刚起 / 僵尸 / 命中自己）；
`tail` 丢掉头部（错误恰好在头部）；**没有句柄 ⇒ 无法可靠 wait / kill**；**失败静默**。

#### 动作面（对齐 Hermes 的 `process`，但只取需要的一半）

| 位置 | 能力 | 说明 |
|---|---|---|
| `terminal(background=True)` | 起后台 + 返回句柄 | 立即返回 `proc_<id>`；不占前台时间预算 |
| `process(action="list")` | 列出本会话的进程 | 运行中 / 已结束 + 退出码 |
| `process(action="poll")` | 活着没 + 尾部输出 | 轻量，用于"看一眼" |
| `process(action="log")` | **有界**读取输出 | `offset` + `limit`；长日志不炸上下文 |
| `process(action="wait")` | **等它真结束** | 带 `timeout`；返回退出码 + 尾部（不是等满 timeout） |
| `process(action="kill")` | 终止 | **杀进程组**（复用 §5.1 的 `killpg`）；免人类审批（范围已限定，见「定位」） |

**暂不做** `write` / `submit` / `close`（交互式 stdin）：当前长任务全是"跑完看结果"，
没有交互需求；先只做需要的一半，避免工具面变玩具。

#### 文案与图标（一处登记：locales ＋ TOOL_ICONS / TOOL_ACTION_ICONS）

🔴 **图标口径（唯一真源 · 动作图标是例外）**：

1. **默认显示工具图标** —— 多动作工具先取 `TOOL_ICONS[tool]`（或按工具名回落的通用图标）
2. **只有「查看类」动作做特殊替换**：查看 👀 / 列表 📋 —— 这两个图标属于
   **动作族**（与既有工具**复用**，不按工具新造），跨工具共享同一个语义
3. **写动作 / 其他动作一律不登记** ⇒ 自动回落工具图标，**不**按动作新造图标

为什么收窄到这个口径（旧口径是「意义不同就替换」）：**太宽的判据会让图标无限膨胀** ——
每个工具每个动作都要一个新图标；而且在只有 emoji 的符号空间里**必然撞车**，
⏱️ 就同时表示「等待」与「超时」，读的人反而更分不清。判据
`tests/test_status_reporter.py::TestProcessToolActionLabelsIcons`。

> 存量说明：`story_approval`（早期合并式审批工具）的逐动作图标属**早期存量，不再扩大**。
> 已并入 `skill` 的 `skill_publish` 那组（✨ / ⬆️ / 💾）随合并自然消失。

**工具级（已登记，无需新增）**：`tool.label.process` = 「进程」/`process`；
`TOOL_ICONS["process"]` = ⚙️。

**动作级（已登记）** —— 中英**同批**登记（`python -m shepherd.locales check` 校验
key 集合一致 + 禁止中英混排）；判据同上。

| action | 中文 | English | 图标 |
|---|---|---|---|
| `list` | 查看列表 | list processes | 📋 |
| `poll` | 查看状态 `{proc_id}` | check `{proc_id}` | 👀 |
| `log` | 查看日志 `{proc_id}` | log `{proc_id}` | 👀 |
| `wait` | 等待执行 `{proc_id}` | wait `{proc_id}` | ⚙️（不登记 ⇒ 回落工具图标） |
| `kill` | 强制关闭 `{proc_id}` | force-close `{proc_id}` | ⚙️（同上） |

三条约定：

1. **list 类统一「查看列表」**（既有裁定，**仅中文如此**；en 保留自己的动词宾语风格，
   如 `list processes`）
2. **动作词要带对象**：§2.8.3「工具行的可判别性」是硬规则 —— 同一动作不同参数必须渲染出
   **不同文本**，否则两行播报分不清是哪个进程。故除静态的 `list` 外都带 `{proc_id}`
3. **图标按「动作类型」复用，不按工具新造**：查看类 👀 / 列表类 📋 与既有工具一致；
   ``log`` 也是「看一眼输出」⇒ 同样用 👀；``wait`` / ``kill`` **不登记** ⇒ 回落 ⚙️

> 命名参数用 **`proc_id`**（值形如 `proc_<id>`）：**不要用 `session_id`** ——
> 那个词在本仓已经是"对话会话"，同名会让人误读成会话句柄。

#### 边界必须登记（同一处真相）

| 边界 | 默认 | 可调出口 |
|---|---|---|
| 并发后台进程数 | 少量（防泄漏） | 环境变量 |
| 单任务输出上限 | 截断**保尾** | 环境变量 |
| 句柄存活 | 有 TTL；**不跨进程重启** | 环境变量 |
| `wait` 单次上限 | 与前台上限同量级 | 环境变量 |
| 命中通知冷却 | 同一条 **15s** 只报一次 | 环境变量 |
| 命中降级阈值 | 累计 **3** 次 ⇒ 仅在结束时通知 | 环境变量 |
| 单任务监听关键字 | 上限 **5** 条；超限**拒绝**（不静默截断） | 环境变量 |

登记处仍是 `src/shepherd/tools/tool_limits.py`（§5.1 的**一处登记别处引用**）。

#### 定位：给智能体自己管自己的进程（**限定使用范围**）

这个工具**不是**给人类用的进程管理器，而是把「起长任务 / 杀进程」收口到一个**可审计、
范围受限**的入口 —— 目的是**限定使用范围**，而不是提供更强的能力：

1. **只管自己的进程**：句柄只能由自己的 `terminal(background=True)` 产生；登记与日志按实例隔离
   （`<SHEPHERD_HOME>/data/proc/`）。别的实例、上一次化身、任意 PID 都进不来
2. **看进程不需审批**：人类并不关心智能体调了哪个进程 ⇒ `list` / `poll` / `log` / `wait` 都是低风险动作
3. **处理自己的进程同样不需人类审批**（裁定 2026-09-29）：**范围已被限定**为「只能操作自己
   创建、自己登记的进程」⇒ 它动的是**自己控制的东西**，风险随之受限 ⇒ `process(action="kill")`
   直执（声明仍是 `risk=dangerous`，审计里看得见；免审批档 = P2 仅审计）。
   **审批只留在终端侧** —— 那条路**没有**范围限制（下一条）。
4. **终端里的 `kill` 类指令必须审批**：`kill <pid>` / `kill -9 <pid>` / `kill -s TERM <pid>` /
   `pkill` / `killall` 一律走 `self_guard` 的 `decision="approval"` 档（**不是** `deny`：
   审批通过即可执行）。理由：终端没有范围限制 —— 六个实例跑在**同一个 OS 用户**下，
   误杀别人的、框架的进程在系统层面是可能的。
   ⇒ 审批粒度因此必须是 **工具 × 动作**（`process.kill` 免审批、终端 `kill` 要审批），
   不是整个工具：否则「看进程」也会被拖进审批（与第 2 条直接冲突）。
   **两档次序**：命中**框架自身**进程的 `pkill|killall` / `kill %1` / `$(pgrep <框架进程>)`
   仍是 `deny`（自保护底线，一字不改）。
5. **既然不给人类过目，范围就必须硬 —— 三道防线**（全部在句柄层：
   `src/shepherd/tools/proc_registry.py`；任何一条不过 ⇒ **拒绝执行**，不静默降级）：
   - **句柄格式白名单**（`^proc_[0-9a-f]{6,}$`）+ `resolve()` 之后必须仍在 `proc_dir` 内 ——
     防**路径穿越**（实测缺口：`proc_id="../../<别的实例>/data/proc/proc_deadbeef"`
     能真的读到对方的句柄文件内容，此前只是被「不在本进程内存」挡下）
   - **归属校验**：只认**本化身**登记表里的句柄（别的化身留的 ⇒ `HandleExpired`）
   - **杀之前校验进程身份**（cmdline / 启动时刻与登记一致）—— 防 **PID 复用**误杀无关进程。
     只有「手上只剩裸 pid」时才查（持有活着的进程对象时内核已保证 pid 不会被复用）
6. **终端 kill 闸门的已知残留**（如实登记）：`xargs kill` / `bash -c 'kill …'` /
   命令替换里的 kill 不以**段首命令词**出现 ⇒ 不进审批（与 git 闸门同一类残留）。
   `kill -l`（只列信号）不算杀 ⇒ 放行。
   另一条**边界**（不是缺口，但要知道）：`deny` 档的靶子是**框架自身进程名**
   （`SelfIdentity.processes()`，自保护底线一字不改）；按**服务名**（`systemctl` 里的那个）
   `pkill -f <服务名>` **不命中** deny 档 ⇒ 落审批档。修前它落 `allow`（可静默杀掉自己的
   网关）⇒ 现在是**收紧**；真要彻底关掉这条路，需要把服务名也塞进 deny 靶子，
   属下一卡判据变更。

#### 六条纪律

1. **句柄不跨进程重启**：进程重启后旧句柄一律失效，读它要**明确报错**（"句柄已失效"），
   不许假装还在跑
2. **完成/失败必须可见**：进程结束时主动推一条（成功 / 失败 + 退出码 + 尾部截断），
   走**既有投递层**（不另立通道）。**失败不许静默** —— 静默失败正是"丢了没人知道"的温床
3. **输出落盘走路径出口**（`paths.py`）：按实例隔离，不得依赖 `~`
4. **僵尸必收 + 进程组必杀**（`start_new_session=True` + `killpg`）
5. **事件限速**：关键字监听的命中通知要冷却（同一条 15s 内只报一次；连续多次命中降级为
   仅在结束时通知），否则通知洪水比不通知更糟
6. **技能层同步改**：长任务技能里不得再用 `sleep N` 撑时间或拿 `pgrep`/PID 当完成判据 ——
   改成"**就绪判据 + 有界等待**"

#### 通知与限速的落地方式（纪律 2 · 纪律 5）

**完成通知**（纪律 2）不另立通道，也不设常驻回收线程：通知在「观察到状态迁移」的那一刻
生成，观察点有三处 —— 任何句柄交互（`start` / `get` / `list` / `kill` / `wait`）、
`wait` 的轮询循环、以及 Agent 循环每轮边界的 `sweep()`。**只发一条**
（`ProcRecord.notified` 挡重复 —— `refresh` 在 `wait` 里每 50ms 调一次，不挡就是通知洪水）。

- **成功** ⇒ **工具消息组**（灰字进度形态，轻量）；**失败（rc≠0）/ 失联（`lost`）** ⇒
  **必达通道**（`framework_event=True`：不受进度节流影响，也不受「工具消息开关」影响 ——
  「失败不许静默」不能被一个显示开关吃掉）
- **进程提前消失**（拿不到退出码）同样发一条 —— 不许悄悄从表里消失
- **投递走既有投递层**：`proc_notify` 不 import 投递层，只持有一个由网关注入的 sink
  `fn(kind, text, critical)`；未注入（CLI / 单实例 / 测试）⇒ 回落 `stderr` 一行
  `[proc-notify] …`（**留痕不依赖接线**）。sink 抛异常也只留痕 ——
  通知层绝不成为工具面上的新故障点
- **模型侧同时可见**：`sweep()` 的返回值由 Agent 循环注入下一轮上下文 ⇒ 模型不必
  「傻等」或「盲重跑」

**命中限速**（纪律 5）管的是会随输出量线性增长的那一类通知（关键字监听的逐条命中）：

- 同一「任务 × 关键字」**15s 内只报一次**（`SHEPHERD_PROC_HIT_COOLDOWN`）
- 累计到 **3** 次 ⇒ **降级为「仅在结束时通知」**（`SHEPHERD_PROC_HIT_DEGRADE_AFTER`）；
  降级通告**只发一次**（它是**状态变更**，不是命中通知），否则「怎么不报了」正好会被
  同一个冷却窗口吞掉
- **限速 ≠ 没发生**：被丢掉的条数进账本（`suppressed`），完成通知里**如实汇总**
- 冷却用**单调时钟**（`time.monotonic`）判定：墙上时钟被 NTP 校正过会出现
  「冷却窗口变成负的」这类脏数据，而冷却窗口不该受对时影响
- 关键字是**字面子串**（不是正则）：`a+b` / `total: 10` 这类内容按正则解释只会骗人
- 单任务关键字**条数上限 5**（`SHEPHERD_PROC_WATCH_MAX`）；超上限**明确拒绝**，
  不静默截断（截断会让调用方以为「我给了 8 条」）

#### 技能层的同步改动（纪律 6 落地）

**引擎内置技能层（随仓库分发）**：全目录扫描**零** `sleep N` 撑时间、**零** `pgrep` / PID
完成判据（唯一命中的是一条**反面**表述：「加个 sleep 就好了 —— 睡眠掩盖竞态，不是修复」）。
本次补上**正面判据**：

- 自认知元技能新增「长任务」一节：`terminal(background=True)` 拿句柄 ⇒
  `process(action="wait")` **等它真结束**；禁止 `sleep N` 撑时间、禁止拿 `pgrep` / PID
  变化当完成判据；要等就绪就等**日志里的就绪行**，且等待**有上限**
- 会跑长命令的流程技能在 `tools_required` 里补 `process`（不声明 ⇒ 流程只能退回 `sleep`
  兜底）：`test-flow` / `coding-flow` / `bug-fix-flow` / `code-review-flow` /
  `prototype-flow` / `migrate-agent-flow` / `create-agent-flow` 七条流程
  （`ops-flow` 的步骤走数据工具、不跑 shell 命令，故不加 —— 补齐不是普涨，是补真缺口）

**运行层技能（L2 公共 / 各实例私有，不随仓库分发）**：扫描发现 8 处 `sleep N` 盲等
（编排类 5 处、重启类 2 处、设计审查类 1 处），逐条「改前 → 改后」见看板卡评论。
**这里只登记、不落笔**：L2 公共技能的唯一合法写入通道是 `skill` 工具的
`create` / `patch` / `archive` 动作
（`standard` 角色不可发布 —— 见技能「公共技能发布规范」），裸写是纪律禁止项，
故按规范起草改动交 skill-admin 评估发布。

#### 验收判据（可执行）

- 起一个 5s 任务 ⇒ **前台 < 1s 返回**句柄；下一轮仍可用该句柄
- 任务 3s 完成时 `wait` **≈3s 返回**（不是等满 `timeout`）；未完成时返回"仍在跑 + 尾部"
- `kill` 之后**孙进程也不存在**（pidfile 判据 + `os.kill(pid, 0)` 实测）
- `log` 的 `limit` 生效：超长输出不把上下文打爆
- 进程异常退出 ⇒ 完成通知里**带退出码与尾部**（断言：不许静默）
- 完成通知**只发一条**（同一个任务 `wait` 两次 + `poll` 一次 ⇒ 断言仍只有 1 条）
- 失败（rc≠0）/ 失联（`lost`）⇒ 通知走**必达**（`critical=True`），不是灰字进度
- 命中通知**条数受控**：一条刷 50 次同样命中的任务 ⇒ 命中通知 ≤ 2 条
  （1 条命中 + 1 条降级通告；不降级就是 50 条），账本仍记 50 次并在完成通知里如实汇总
- **未接线**（无 sink）⇒ 回落 `stderr` 一行 `[proc-notify] …`：留痕不依赖接线
- 句柄失效路径有判据（模拟进程重启后读旧句柄 ⇒ 明确报错，而不是"看起来还在跑"）

#### 已知限制

- **不替代进程管理器**：服务类常驻进程仍归 systemd；本能力只覆盖"一次任务的完整生命周期"
- 句柄**不跨重启**（同上第 1 条）
- 不做交互式 stdin（见"暂不做"）

#### 代码位置

- `src/shepherd/tools/proc_registry.py` — **句柄登记表**（句柄 / 状态 / 退出码 /
  有界读取 / 杀进程组）。一个实例 = 一个进程化身：化身内登记过的句柄才有效，
  其余一律 `HandleExpired`（这就是纪律 3 的落地方式）
- `src/shepherd/tools/process_tool.py` — 工具面（`list` / `poll` / `log` / `wait` / `kill`）
- 改造：`src/shepherd/tools/terminal.py`（`background` 参数）、
  `src/shepherd/tools/tool_limits.py`（边界登记）
- 相关：投递层（完成通知出口）、`paths.py`（输出落盘出口 —— `<SHEPHERD_HOME>/data/proc/`）

**落地状态**：句柄层（起后台 / 登记 / 有界读 / 真等 / 杀进程组 / 失效报错）已落地；
**三道防线**（句柄格式白名单 + resolve 仍在 `proc_dir` 内 / 归属校验 / 杀前身份核对）
与**终端 kill 闸门**（`self_guard` 审批档）已落地 —— 见上「定位」第 3–6 条；
**完成通知**（纪律 2）与**事件限速**（纪律 5）已落地 —— `proc_notify` 生成与限速、
网关注入 sink 投递、Agent 循环每轮 `sweep` 主动推；**技能层同步改**（纪律 6）已落地于
引擎内置技能（见上文「技能层的同步改动」）。运行层技能（L2 / L3）的 8 处 `sleep N` 盲等
已扫描、逐条登记，按公共技能发布通道治理。

---

#### 策略粒度 = 工具 × 动作（判定入口 · 三态 · fail-closed）

> 本节是上一节（`process` 的「审批粒度因此必须是 **工具 × 动作**」）的**通用化**：
> 把那条结论从 `process` 一个工具推广成**全工具的统一判据**，并把四处各自为政的
> 判断收敛成**一个入口**。

**结论先行**：策略判定的输入是「**工具 + 动作（+ 参数）**」，不是「工具名」；
输出是**三态** —— `allow` / `deny` / `approval`。

```python
decide(tool, action, params) -> "allow" | "deny" | "approval"
```

**为什么必须到动作级（三处已实证的病灶）**：合并工具把**多种动作**收进一个名字，
于是「按工具名判定」的一切都**静默粗化**：

- `process` —— 想「看进程」不想被「杀进程」拖进审批 ⇒ 整工具审批（看进程也被拖进去）
  或整工具放行（`kill` 裸奔），只能二选一
- `story_flow` —— `advance` / `complete`（设计明文允许的**调度**）与 `progress`
  （改任务状态）同名 ⇒ 整条工具进"执行类" ⇒ 验收门实测 **31/35，第四节 4 项全挂**
  （`handler 收到: ∅`）
- `skill` —— `view` / `list`（读）与 `create` / `patch` / `archive`（发布）同名
  ⇒ 整条工具禁 ⇒ 连技能都读不了

**一处登记**：每个工具在自己的定义 dict 里带 `"policy"` 键（`declare()` 构造），
与 `input_schema` **同处** —— 新增一个动作（改 `enum`）与给这个动作声明策略，
在**同一个字面量**里改（**同增同减**，没有第二份手抄表）。声明内容：

- `risk` —— `read_only` / `safe_write` / `risky_write` / `dangerous`（与
  `security.approval.RiskLevel` **逐字一致**）
- `approval` —— `P0` / `P1` / `P2` / `None`（要不要人点头）
- `summary_turn` —— **必须显式写**（本轮给不给；不给默认值 —— 默认值是静默放行的来源）
- `class` —— `read` / `report` / `dispatch` / `execute`（本轮类别与文案归因）
- `hint` —— 拒绝文案的具体归因（如 `write-to-disk`，比笼统类名更能让模型改道）
- `turn_rules` —— 调用级规则**按名字**挂（`outbound_target` / `dispatch_binding`），
  规则本体住在收窄回合那一侧，工具层只用名字引用（懒解析 ⇒ 无导入环）

**二级动作**：外层动作里的内层动作**也要分开声明**（如
`story.owner.view`（读）vs `story.owner.transfer`（改归属，写））—— 只按外层
`owner` 判 ⇒ `transfer` 被**静默放行**，正是本节要治的同一个病。

**fail-closed 口径**（失败方向必须是「拦」而不是「放」）：

- 工具 / 动作**没有声明** ⇒ `deny` + **大声报错**（`stderr` + `logger.error`；
  静默拒绝与静默放行都是最坏方向）
- 汇总回合内动作判不出来（缺选动作的参数）⇒ `deny`
- 调用级规则取不到 / 抛异常 ⇒ `deny`
- 审批判不出来 ⇒ **要审批**（不敢替人类说"不用审批"）
- 声明写错（拼错的键 / 不认识的风险档 / 缺 `summary_turn`）⇒ **导入期就炸**
  （策略写错而静默生效 = 这里最坏的失败方向）

**四个消费者读这同一个入口**（原先各自为政 ⇒ 迟早打架）：

1. **审批引擎**（`security/approval.py`）—— 风险档读声明；只保留两条「同一工具、
   风险随参数走」的动态细化（`write_file` 是否在工作区内 / `terminal` 的命令文本）
2. **汇总回合白名单**（`flow/summary_mode.py`）—— 名字级只答「可不可见」，
   调用级按**动作**判（`EXECUTION_TOOLS` / `EXCLUDED_DESPITE_NAME` / `_CATEGORY_HINTS`
   三张手抄表**整体撤掉**，需要「名单」的地方现算）
3. **播报可见性**（`gateway/status.py` 的 `APPROVAL_TOOLS`）—— 派生自声明
   （成员 = "**每一个**动作都要人点头"；混合工具如 `cron` 因此不进集合）
4. **风险等级 / 审计**（`tools/registry.py`）—— 审计里看到的档位 = 审批据以决策的档位

**与「终端命令级闸门」的边界（别混淆）**：`self_guard` 的
`decision="approval"`（`kill` / `pkill` / `killall`）是**命令级**闸门 —— 它管
「任意一条命令文本」。终端**没有范围限制**，所以它的闸门必须更严（进审批）。
本节的判定管的是**工具 × 动作**，两者**不互相替代**：`process(kill)` 走本节
（范围已限定为"只能操作自己创建的进程"⇒ 不需要人点头），终端里的 `kill` 走 `self_guard`。

**防漂移守卫**：声明是**字面量**（人写），工具名与动作清单来自**代码注册**——
两边漂移的失败方向是**静默**的（真工具被 fail-closed 挡在门外，没人知道为什么；
拒绝文案还会把一个不存在的名字当"本轮可用"列给模型）。守卫两个方向都查：

- 声明里出现**未注册**的动作名 ⇒ 报错
- 注册表里某动作**没有声明** ⇒ 报错（新增动作必须当批声明）
- 声明里的工具**根本没注册** ⇒ 报错
- 二级动作的 `default` 与 schema 的 `default` 不一致 ⇒ 报错（判据与实现必须同源）

守卫在**装配处**也跑一遍（`core/loop._build_registry` ⇒
`tool_policy.report_drift(registry.tool_defs())`）：**大声报、但不抛** ——
一个漏声明的工具应当**被拒**，而不是让整个网关起不来。
（历史教训：白名单曾写着 `story_phase`（**文件名**），注册名是 `story_advance` /
`story_complete` ⇒ 静默失配。这次把它变成**通用守卫**，而不是再补一条注释。）

**声明表的登记时机与守卫的判据口径**（2026-10-08 修 · 实测踩出来的三条）：

1. **登记时机 = 工具模块被 import**。每个工具模块在自己的定义里 `declare()`，
   而 `declare()` 是**导入期**写进**进程级模块级全局表** ⇒「表里有什么」不取决于
   装配结果，取决于**这个进程 import 过谁**。声明表因此**不是**注册表的镜像：
   它只是「本进程见过的工具定义」的并集。
2. **未装配的工具不得进全局声明表**（⇒ 见下「纪律 3」）。声明只对**装配后真实存在
   且会被调用**的工具写；表里的幽灵名字（声明了却没有任何装配点注册它）会同时污染
   这份表的**全部消费者**：守卫报漂移、汇总回合白名单与播报可见性把它当真工具用。
3. **守卫的真注册表读数必须在干净进程里取**（判据必须**与生产同构**）。pytest 的
   **收集期**会 import 每个测试模块 —— `tests/test_remember_tool.py` 一旦被收进同一次
   收集，`remember`（**生产进程从不 import** 的模块：`src/` 内零调用点）就进了表，
   于是同一套守卫报「声明存在，但注册表里没有这个工具」，且红绿取决于**收集顺序**
   ⇒ 那是**测试口径**造的假红，还会把真漂移淹掉。
   口径实现：`tests/clean_registry_guard.py` —— 新进程里**只** import 装配路径上的
   模块（`core.loop` ＋ `tool_policy` ＋ `flow.summary_mode`），在**里面**装配真注册表
   再断言；子进程先自检「未接线的工具模块不在 `sys.modules` 里」（口径被污染 ⇒
   读数不作数，**失败**而不是给假绿灯）。三条判据读这**同一个**子进程读数：
   `validate`、`declared_not_registered`、`summary_mode.allowlist_not_registered`
   （同一张表的另一个消费者）。探针自带一条**植入幽灵声明**的自证用例 ——
   否则「读数全绿」既可能是真干净，也可能是判据空转。

**代码位置**

- `src/shepherd/tools/tool_policy.py` — 声明表 + 判定入口（`declare` / `resolve` /
  `judge` / `decide`）+ 消费者访问器（`approval_tools` / `summary_allowed_tools` /
  `dispatch_tools` / `execution_tools` / `audit_risk` / `approval_level`）+ 防漂移守卫
  （`validate` / `report_drift`）
- 各工具定义里的 `"policy"` 键（`process` / `story` / `story_flow` / `skill` / `cron` /
  `send_message` / …——共 21 个工具，全部已声明）
- `src/shepherd/tools/registry.py` 的 `tool_defs()`（含 `policy` 的**全量**定义，
  守卫吃它；与给模型看的 `get_schemas()` 区分开）

**三条实现纪律（改本模块前必读 · 都是实测踩出来的）**

1. **工具包之外，一律不许在模块级 `from ..tools import tool_policy`。**
   `shepherd.tools` 的包初始化会逐个 import 全部工具模块，其中 `tools.cron_tool`
   与 `tools.send_message` 在模块级反向依赖 `shepherd.cron.scheduler` /
   `shepherd._feishu_bridge` ⇒ 谁在**这些包的初始化链条里**拉 `tools` 包，环就闭合。
   实测踩到两条链条：`_feishu_bridge` → `security.roles` → `security.approval`；
   `cron.__init__` → `cron.scheduler` → `cron.delivery` → `gateway.delivery_channels`
   → `gateway/__init__` → `gateway.status`。症状是 `import shepherd.cron` 直接
   `ImportError`、`python -m shepherd.process.execution_body` 起不来。
   ⇒ `security/approval.py` 与 `gateway/status.py` 都改成**惰性 import**
   （前者函数内 import；后者的 `APPROVAL_TOOLS` 走 PEP 562 模块级 `__getattr__`
   ＋ 缓存，值一个字不变）。判据：`tests/test_import_smoke.py`。
2. **只在别的注册表里的工具不声明 `policy`。** 守卫的「声明里的工具根本没注册」
   那一条只看**装配时那一个**注册表（`_build_registry`）⇒ 全局声明表里多一条
   二级注册表的工具就会报假漂移。实例：`skill_manage` 只进 review agent 自己的
   注册表（`gateway/review_agent.py`），且那个注册表从不装策略 ⇒ 不声明。
   （多注册表仓库要把**全部**定义一起传给守卫，见 `validate()` 的 `tool_defs` 说明。）
3. **未接线不声明（声明与装配点同片落地）。** `declare()` 在**导入期**登记，没有
   「半声明」这种状态 —— 模块一旦被 import，名字就进全局表。所以**还没接线的工具
   不要先写声明**：它会以「声明了却没人注册」的形态留在表里（`remember` 的实测形态：
   S1 声明了、S2 装配从未落地 ⇒ `src/` 内零调用点），而这份表有多个消费者
   （守卫 / 汇总回合白名单 / 播报可见性），幽灵名字会被当成真工具用。
   分片开发时，声明随**装配点**一起落地，或者把定义与声明一起留在模块里、
   确保**没有任何装配路径 import 它**（`remember` 现在正是后者：不 import 就不登记）。

**验收判据（可执行）**

```bash
# 三态 + fail-closed + 动作级粒度 + 守卫咬人（含「人为造错必须被检出」）
python -m pytest tests/test_tool_policy.py -q

# 守卫口径（干净进程 · 与生产同构）+ 白名单 ↔ 注册表：三条判据读同一个子进程读数
python -m pytest tests/test_tool_policy.py tests/test_summary_turn.py \
  -k 'clean_registry or allowlist_only_names_real_tools or guard_is_clean or report_drift or planted_ghost or import_history' -q

# 汇总回合：动作级放行/收窄的端到端判据（35 项，含出站边界与调度绑定）
python scripts/verify-summary-turn-p25.py
```

关键判据：`process` 五动作**都不进审批**（`kill` 是 `dangerous` 但免审批）；
`story_flow.advance` / `complete` 在汇总回合**放行到 handler**、`progress` 拒绝；
`skill.create` / `patch` / `archive` 在汇总回合拒绝（`view` / `list` 按现状同样拒绝，
要放开另说）；三态 `allow` / `deny` / `approval` 都能被正确表达。

### 5.3 可见性 vs 授权（可见 ≠ 可执行）· Visibility vs authorization

两件必须分开回答的事，别混：

- **可见性**（本节）：*模型看不看得见这个工具*。决定 `get_schemas()` 里出不出它 ——
  看不见就无从诱导，硬调也只拿到 unknown tool guidance。
- **授权**（§5.2）：*这一条调用批不批*。`risky_write` / `dangerous` 动作仍走动作级
  审批；可见性放开的只是「能不能提出请求」，不是「能不能落地」。

**三层判据**（装配点唯一：`core/loop.py::_apply_tool_visibility`；判定逻辑是纯函数
`resolve_tool_visibility` / `visible_tool_names`，可脱开注册表单测）：

1. **默认：由风险档决定**（唯一真源 = 工具自己的 `policy` 声明）
   - 含**任一** `read_only` / `safe_write` / `risky_write` 动作 ⇒ **默认可见**
   - **全部动作都是 `dangerous`** ⇒ **默认隐藏**（当前只有 `issue_delete` / `story_delete`；
     `process` 有 `read_only` 动作所以仍可见，`process.kill` 由动作级审批兜底）
   - 读不出声明（没有 policy / 形状坏 / 零动作）⇒ 也判隐藏：注册入口已 fail-closed 拒掉
     这类工具（§5.2），真走到这里说明有人绕过了注册入口 —— 宁可少给，不替它说「没风险」
2. **减法：`capabilities.disabled_tools`** —— 粗粒度切掉（`restrict_to` 是**真删除**，
   连可执行体都没有，不是遮罩）
3. **加法：`capabilities.enabled_tools`** —— 只用于「显式点名才给」：打开默认隐藏的
   dangerous 工具、点名装上**条件工具**（`write_doc`，见 §3.2.1）

**两条纪律**：

- **fail-closed on 读不懂**：名单形状读不懂（既不是列表也不是逗号串）⇒ 本次装配
  **一个工具都不给**，并打一行 stderr。收窄状态下的 fail-open 才是真风险 ——
  一个写错形状的黑名单被当成「没配」，等于这道防线静默消失。
- **同名冲突不许猜**：同一个工具同时出现在两张表 ⇒ `validate` 报
  `TOOL_VISIBILITY_CONFLICT`（error）；装配期按**禁用**处理（宁可少给）。

### 可见面快照对拍（实例侧门禁）

改可见性判定这种「判定面」的改动，光跑单测不够 —— 单测证明规则对，不证明**七份
真实 Profile 的结果没变**。所以配一个对拍脚本：

```
python scripts/tool_visibility_snapshot.py --write    # 改之前记录基线
python scripts/tool_visibility_snapshot.py --check    # 改之后逐条比对
```

判据：**新增可见工具 = 硬失败**；减少必须 `--allow-loss profile:tool` 逐个认过；
快照缺失退出码 2（没有基线不算通过）。

快照**不进仓库**，落在 `$SHEPHERD_HOME/data/tool-visibility-snapshot.json`：里面是
实例 Profile 的名字，开源仓库不该出现内部实例名（`tests/test_tool_visibility.py`
里那条对拍用例也因此是 opt-in 的）。

#### 为什么从白名单改成黑名单（2026-12-05）

`capabilities.allowed_tools` 是**排除式快照**：写下的那天起就不再收录新工具。实测一份
15 条的白名单把后加的 `session_search` 永久挡在外面 —— 不是有人决定不给它，是清单写的
那天它还不存在。维护方向反了：工具的增删是常态，名单却只能「一次性枚举」。

⇒ 默认可见性交还给**工具自己的声明**（加一个工具只改工具模块，不改 7 份 Profile），
Profile 只在「有理由」时出手：要拿掉用 `disabled_tools`，要额外给用 `enabled_tools`。

`allowed_tools` **保留旧语义**（写了仍按白名单，未列名 = 不可见、只能收窄不能加装），
但标 DEPRECATED：`validate` 对「写了本键」出 info 并给换算式 ——
**被裁掉的名字搬进 `disabled_tools`、默认隐藏但要保留的（含条件工具）搬进
`enabled_tools`，然后删掉本键**。不得静默改语义。

#### 存量迁移的硬门禁：零变化

改的是**默认语义**，不是「顺便收紧」：迁移前后每份 Profile 的可见工具集必须**逐条相同**
（集合比对，不是数量比对）。判据在 `tests/test_tool_visibility.py`（opt-in：设
`SHEPHERD_VISIBILITY_SNAPSHOT=<迁移前快照.json>` 才跑实例对拍），口径是「只少不多」——
**任何新增可见工具都是硬失败**，减少必须逐个显式认过
（`SHEPHERD_VISIBILITY_KNOWN_DELTAS`）。

> 这条门禁抓到过一个真问题：某 Profile 的 `disabled_tools` 迁移前是**死键**，里面却写着
> 两个**真工具名**（`patch` / `process`）。接上消费者后它们会真的把工具切掉 ——
> 对拍显示 28 → 26。那不是等价迁移，是顺手改权限面 ⇒ 先把那两行移出，是否真要禁另开卡。

#### 注册期硬约束（安全的地基）

`ToolRegistry.register()` 校验：工具必须带 `policy` 声明，且每个动作（含二级动作）的
`risk` ∈ `RISK_VALUES`；缺失 / 非法 ⇒ **拒绝注册并抛错**（fail-closed）。不再默认当作
只读。理由：**名单可以腐坏，注册入口不能放水** —— 一个忘了写风险的写盘工具，如果被
默认当成只读，就是「静默扩权」，而且没有人说过它是只读的。

---

## 六、与技能体系的关系

### 6.1 位置分层（技能与工具的存放）

| 层 | 位置 | 含义 |
|---|---|---|
| L1 | 引擎内置目录 | 随框架分发，所有实例共有 |
| L2 | 共享实例目录 | 多实例共享的技能 |
| L3 | 各实例专属目录 | 某个实例私有，可自主生长 |

**变更通道**：L3 可自主生长；共享层（L2）的变更需治理——通过受控通道发布并留痕（见[自我防护与审批](../security/self-guard.md)第五节）。

### 6.2 元技能三角

框架自身的能力维护由一组「元技能」承担：

- **自认知** ——「我是谁」：实例配置、工具白名单、能力边界
- **技能创造** ——「从经验中长出技能」：从执行轨迹抽象可复用模式，生成技能
- **技能发现** ——「从生态中发现技能」：外部扫描与审查后导入或适配

第三个角色让能力来源不止于「自生长」，还包括**受控的外部引入**（导入的技能需标注来源与类型，便于审计与溯源）。

---

## 七、关键决策

| 决策 | 理由 |
|---|---|
| 工具与技能严格分工（手 / 脑子） | 工具保持纯粹「可靠执行」，方法论沉淀在技能层，二者可独立演进 |
| 工具声明四项（名/说明/参数/实现） | 说明与参数 Schema 是模型正确调用的前提，不是文档摆设 |
| 新增工具必须声明风险等级 | 未声明即保守处理，避免新工具成为审批体系的盲区 |
| 审批用观察者模式注入 | 工具实现与安全策略解耦，可按部署开启/关闭 |
| 记录每次调用轨迹并用于校验 | 「没有痕迹的完成不算完成」，把语义要求变成结构约束 |
| 工具按实例白名单开放 | 能力边界即安全边界，最外层且最有效 |
| `success` 覆盖三种失败出口（异常 / 自述失败串 / 非零退出） | 交叉校验的输入物说谎，整道闸就失效；字符串嗅探是过渡态，终局是结构化 `ToolResult` |

---

## 八、代码位置

- `src/shepherd/tools/registry.py` — 工具注册表、schema 导出、审批钩子、调用轨迹
- `src/shepherd/tools/tool_limits.py` — **工具边界登记表**（时间预算 / 输出上限 / 后台进程边界，§5.1、§5.2）
- `src/shepherd/tools/proc_registry.py` — **后台进程句柄登记表**（句柄 / 状态 / 退出码 / 有界读取 / 杀进程组，§5.2）
- `src/shepherd/tools/process_tool.py` — `process` 工具（`list` / `poll` / `log` / `wait` / `kill`，§5.2）
- `src/shepherd/tools/list_dir.py` — **`list_dir` 工具**（只读目录清单 · 单动作 · 替代 `ls` / `ls -la` / `find`；
  [terminal 的分类与替代工具](terminal-alternatives.md) §4.1 / §7 M2）
- `src/shepherd/tools/git_tool.py` — **`git` 工具**（只读 git 检查 · 六动作 `status` / `log` / `diff` /
  `show` / `branch_list` / `rev_parse` · 固定 argv 前缀 + ref/path 硬化 · 写动作一律不进；
  [terminal 的分类与替代工具](terminal-alternatives.md) §4.3 / §7 M4）
- `src/shepherd/tools/skill.py` — **`skill` 工具**（单工具五动作：`view` / `list` / `create` /
  `patch` / `archive`；§3.4 合并实例 —— 读无门禁，发布动作走工具内角色门禁 + 审计留痕）
- `src/shepherd/tools/cron_tool.py` — **`cron` 工具**（任务定义与操作；0.10.0 · #123 给 `create` / `update`
  追加调度策略参数 `misfire_policy` / `max_lateness_seconds` / `overlap_policy` / `max_jitter_seconds` /
  `resource_locks` —— **只加参数、不加动作**，动作级策略声明因此不变；校验与拒绝码在
  `src/shepherd/cron/policy.py`，`run_once` 撞命名资源锁映射 `rejected / lock_conflict`；
  [scheduling.md](scheduling.md) §10.7；0.10.0 · #124 的可移植 cron 模板（`export` / `preview` /
  `adopt` / `distribute`）**不进本工具**——接管即授予持续执行权，只能由人类在本机 CLI 显式执行，
  见 [scheduling.md](scheduling.md) §10.8 与 `src/shepherd/cron/templates.py`）
- `src/shepherd/tools/proc_notify.py` — **通知与事件限速**（完成通知的组装、命中冷却与降级、
  sink 注入；**不 import 投递层** —— 投递由网关注入，§5.2 纪律 2、5）
- `src/shepherd/tools/` — 具体工具实现（文件系统 / 执行 / 通信 / 框架内置 / 需求与看板操作）
- `src/shepherd/core/loop.py` — Agent 循环（工具调用与结果回灌）；每轮边界调
  `sweep_background_notifications()` **主动推**后台任务的完成 / 失败通知（纪律 2 的主动那一半）
- `src/shepherd/gateway/run_feishu.py` — 给 `proc_notify` **注入 sink**：通知走既有投递层，
  成功进工具消息组、失败 / 失联走必达通道（不另立通道）
- `src/shepherd/gateway/post_loop_guard.py` — 用调用轨迹做完成校验
- `src/shepherd/security/approval.py` — 风险等级判定

---

## 九、验证方式

```bash
# 注册表与工具调用
python3 -m pytest tests/test_registry.py -q

# 审计与调用轨迹
python3 -m pytest tests/test_audit.py -q

# success 语义（失败不许记成成功：异常 / Error 串 / 非零退出 / 未初始化）
python3 -m pytest tests/test_tool_result_success.py -q

# 完成校验（依赖调用轨迹）
python3 -m pytest tests/test_post_loop_guard_r4.py -q

# 工具边界（时间预算 / 超时留输出 / 杀进程组 / 未知参数）
python3 -m pytest tests/test_terminal_timeout.py -q

# 后台进程与监督（秒回句柄 / wait 真等 / 杀进程组 / 有界日志 / 句柄失效 / 边界登记）
python3 -m pytest tests/test_process_tool.py -q

# 完成通知与事件限速（只发一条 / 失败必达 / 失联留痕 / 命中限速 / 降级 / 未接线留痕）
python3 -m pytest tests/test_proc_notify.py -q

# 进程工具的动作级文案与图标（五动作各一行 · 图标 + 中英短语 · 同动作不同 proc_id 可判别）
python3 -m pytest tests/test_status_reporter.py::TestProcessToolActionLabelsIcons -q

# 技能工具（单工具五动作 · 读/写 · 角色门禁与审计留痕 · 旧名不再暴露）
python3 -m pytest tests/test_skill_tool.py tests/test_skill_layer_wiring.py -q

# 只读目录清单 list_dir（depth / sort / limit / show_hidden / 剪枝放宽 / 符号链接不跟随 /
#   三种 Error / 项目别名与越界标注 / 遍历上限与墙钟预算 / 输出字节上限 / 策略与并发分类器）
python3 -m pytest tests/test_list_dir.py -q

# 只读 git 工具 git（六动作只读 / 写动作拒绝 / argv 前缀与硬化 / 注入形态执行前拒 /
#   只读不变量 / 非仓库 / 输出上限 / 超时 / 项目别名与越界标注 / 策略与并发分类器）
python3 -m pytest tests/test_git_tool.py -q

# search_files 三参数（ignore_case / literal / context）：缺省 argv 与输出逐字节不变（golden）、
#   两引擎 argv 映射、grep -F 替换 -E、非法组合执行前拒绝、上下文块解析与有界输出、
#   并发分类器新键 + 边界登记同源
python3 -m pytest tests/test_search_files_params.py -q

# 动作级策略（工具 × 动作）：三态 / fail-closed / 动作级与二级动作粒度 / 防漂移守卫咬人
#   （含「人为造错必须被检出」：声明里有未注册动作、schema 里有未声明动作、
#     工具没有声明、声明无对应注册表项、二级动作 default 与 schema 不一致）
#   + 四个消费者读同一入口（审批引擎 / 汇总回合白名单 / 播报可见性 / 审计风险）
#   + 守卫的**口径**（干净进程 · 与生产同构）：tests/clean_registry_guard.py
#     （自证用例 = 植入幽灵声明必须被报出来；hermeticity 用例 = 先污染本进程再断言）
python3 -m pytest tests/test_tool_policy.py -q

# 汇总回合的动作级放行与收窄（端到端 · 真 registry + 真 owner 判据 · 35 项判据）
python3 scripts/verify-summary-turn-p25.py

# 旧的名字级名单已撤（summary_mode 不再有手抄表）
python3 -m pytest tests/test_summary_mode.py tests/test_summary_turn.py -q

# 全量
python3 -m pytest tests/ -q
```

---

## 十、已知限制

- **说明与 Schema 的质量决定调用正确率**：工具描述写得含糊，模型就会误用——这是提示工程的一部分，需要持续打磨
- **风险等级由声明与模式判定共同决定**：复杂命令组合可能被低估（与审批模块同源限制），工具层的真实目标解析是兜底
- **调用轨迹有内存开销**：长会话的记录累积需要控制（当前按循环生命周期持有）
