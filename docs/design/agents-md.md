# 团队规范 AGENTS.md · Instance / Profile / Project team conventions

> 对应代码：`src/shepherd/context/agents_md.py`（加载器）、`src/shepherd/paths.py`
> （`get_instance_agents_path` / `get_profile_agents_path` / `get_project_agents_path`）、
> `src/shepherd/context/builder.py`（`build(agents_md=...)` 注入点）、
> `src/shepherd/gateway/core.py`（`ContextAssembler.assemble` 接线）
> 对应验收：`tests/test_context_agents_md.py`、`tests/test_context_intelligence.py`
> （`TestContextBuilderIntelligence::test_agents_md_injected_between_boundaries_and_zone2`）、
> `tests/test_gateway_core.py`（`TestContextAssembler` 两条）
> 上位决策：[ADR](../ADR.md)「实例级 AGENTS.md 走上下文注入，不是 workspace 文件」

## 一、要解决的问题

一个实例里跑着若干智能体，它们必须遵守**同一套**团队规范（提交纪律、文档规范、
语言与格式要求、边界约定）。这些规范有三个不同粒度：

- **实例级**——本实例**所有**智能体都要遵守（团队规范）
- **profile 级**——某一个智能体的专属规范（例如"你只负责审核，不要自己改代码"）
- **项目级**——某一个项目的专属规范（例如"这个仓库禁止 `git checkout`"）

没有这套机制时，规范只能写进每个 profile 的 `SOUL.md`（**N 份拷贝**，改一次要改 N 处，
漂移是必然的），或者写进项目 workspace 的 `AGENTS.md`（要求每个智能体的工作区都
对齐到同一个目录 —— 但智能体的工作区是**各自**的，工程里根本不存在"实例工作区"）。
所以规范走**上下文注入**：文件放在实例数据目录里，由上下文构建器每次装配时读进来。

## 二、三份文件与顺序

```text
$SHEPHERD_HOME/
├── AGENTS.md                      # ① instance：本实例所有智能体
└── profiles/<profile_id>/
    └── AGENTS.md                  # ② profile：这个智能体
$SHEPHERD_HOME/projects/<project_id>/
    └── AGENTS.md                  # ③ project：这个项目
```

读取顺序固定为 **instance → profile → project**（由宽到窄）。注入文案的第一行明写：

> 顺序由宽到窄：instance → profile → project；**越靠后越具体，冲突时以靠后者为准**。

**顺序本身就是优先级**，不另设权重表：越具体的规定越靠后，冲突时以靠后者为准 ——
这样"项目规定优先于团队规定"不需要任何额外配置，也不会出现两份规则互相覆盖却没人
说得清哪份有效的情况。

每份存在的文件在 system prompt 里带一级标题，正文**原样保留**（不改写、不折叠）：

```text
## 团队规范 · AGENTS.md（instance）
## 团队规范 · AGENTS.md（profile:<profile_id>）
## 团队规范 · AGENTS.md（project:<project_id>）
```

## 三、注入位置（身份层，不是环境层）

`ContextBuilder.build(agents_md=...)` 把装配好的文本单独作为一段插入，位置在
**边界规则之后、Zone 1→2 分隔之前**：

```text
Zone 1 · Identity: soul → tool_use_enforcement → output_rules → 语言 → 边界 → agents_md
Zone 2 · Environment: skill_index → tool_defs → db_map → memories → user_profile → shared_memory
Zone 3 · Task: date_anchor → perceived_signals → flow_instructions
```

理由：团队规范管的是"你是谁、你要遵守什么"，与 `SOUL.md` 同一层（稳定度最高），
不是"你现在在什么环境里"。放在环境区会被环境信息稀释，且位置会随技能索引长度
来回漂移。

三条硬规矩：

- 空串 ⇒ **一个字节都不加**（不留空标题、不留空段）
- **不覆盖** `SOUL.md`，**不改** `output_rules` —— 三者是并列的三段
- 加载器的任何失败都被它自己吞掉；`ContextAssembler.assemble` 也再兜一层，
  **绝不**因为 `AGENTS.md` 出问题就把上下文降级成 fallback

## 四、更新语义：下一轮生效（不缓存）

每次 `build()` **现读**文件，**不做任何缓存**：

- 管理员改完文件 ⇒ 该智能体的下一条消息就用新内容，不需要重启网关
- 代价是每轮多几次 `open()`（文件小、页缓存命中，可忽略）
- 反过来的设计（缓存 + 失效通知）要求"改文件的人知道去通知谁"，而改文件的人
  往往是运维手改 —— 一定会漏

这是用户明确要求的语义：**规范改了就立刻生效**。

## 五、大小上限

- **单文件 64 KiB**：超出截断，追加 `…（已截断，原文 N 字节）`（N = 原始字节数）
- **一次注入总量 128 KiB**：按 instance → profile → project 顺序吃满配额；
  被截断的那份带 `…（已截断：总注入上限 128 KiB）`，**一份都没进来的**在末尾
  明确列出（`以下文件未注入：project:<id>`）—— 静默丢失比截断更糟

避免的失败模式：把一份 5 MB 的规范文档误当 `AGENTS.md`，直接把上下文窗口吃光，
而且症状是"模型开始胡言乱语"而不是"文件太大"。

## 六、信任边界

`AGENTS.md` 与 `SOUL.md` 同级：**本地管理员写的内容，视为可信**。因此：

- 本模块**不解析**内容（不认任何指令语法、不建 AST、不做模板替换）
- **不执行**内容（不当脚本、不展开命令）
- **不把内容当成工具指令**（它只是被注入的文本，工具仍然只由框架注册表定义）

推论：写 `AGENTS.md` 需要和改 `SOUL.md` 同级的权限（管理员 / 有实例写权限的人）。
它不是"用户可以随手投喂的数据"—— 往这里写东西等于改所有智能体的行为基线。

**只认大写 `AGENTS.md`**：不做 `agents.md` 小写兜底。小写同名文件很可能是个人的
私笔记（很多工具的约定就是小写），静默把它当团队规范注入会给所有智能体灌进一堆
无关内容，而且没人会想到去查"为什么模型开始谈论某个人的私人项目"。

## 七、不建实例 workspace（这条是设计，不是省略）

需要强调的不是"做了什么"，而是**没有做什么**：

- 本机制**不创建**任何目录或文件（`paths.get_*_agents_path()` 只返回路径）
- **不引入"实例 workspace"概念**：智能体的工作区仍是 `$SHEPHERD_HOME/workspaces/<profile>`
  这类各自独立的目录；团队规范不需要它们共享一个物理目录
- 没有文件时**上下文与引入本机制之前逐字一致**（空串不注入），所以是零迁移的行为变更

为什么不用 workspace 文件：workspace 是**执行环境**（代码、构建产物、临时文件），
它的生命周期跟随任务；团队规范是**身份**的一部分，生命周期跟随实例。把规范放进
工作区等于把"团队的规矩"降级成"某个目录里的一个文件"——换个工作区就丢失，
多智能体之间还要靠人肉同步。

## 八、验证

- `tests/test_context_agents_md.py`：单份 / 两份 / 三份顺序、全缺失返回空串、
  空白文件跳过、改文件立即可见（证明不缓存）、`SHEPHERD_HOME` 跟随、64 KiB 截断、
  非普通文件与断链跳过、只认大写、总量 128 KiB 配额与"未注入"提示
- `tests/test_context_intelligence.py`：`agents_md` 落在边界规则之后、Zone 2 之前；
  不传 / 传空白 ⇒ 不出现该段
- `tests/test_gateway_core.py`：实例 `AGENTS.md` 存在 ⇒ `build` 收到 `agents_md`；
  加载抛异常 ⇒ 注入空串且仍走 `build`（不 fallback）

## 九、已知边界

- 项目级文件目前**只有加载器支持**（`load_agents_md(profile_id, project_id=...)`），
  网关侧接线等 `project.yaml` 一起做 —— 在此之前 `assemble` 只传 profile，
  项目级 `AGENTS.md` 不会被注入
- 不做热重载通知、不做 diff/版本化：`AGENTS.md` 的版本管理交给实例目录自己的
  git/备份策略，框架只负责读
- 中文标点/emoji 计字节按 UTF-8 实算 —— 上限是**字节**不是字符，避免与文件大小
  直觉不符
