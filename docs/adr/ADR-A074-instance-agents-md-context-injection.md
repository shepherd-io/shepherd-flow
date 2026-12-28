# ADR-A074: 实例级 AGENTS.md 走上下文注入，不是 workspace 文件

- **ID**：ADR-A074
- **Date**：2026-12-12
- **Status**：accepted（落地 [团队规范 AGENTS.md](../design/agents-md.md) · `src/shepherd/context/agents_md.py`、`src/shepherd/paths.py`（`get_instance_agents_path` / `get_profile_agents_path` / `get_project_agents_path`）、`src/shepherd/context/builder.py::build(agents_md=...)`、`src/shepherd/gateway/core.py::ContextAssembler.assemble`）
- **Context**：一个实例里多个智能体必须遵守同一套团队规范，但这套规范既不是单个人格（写进每份 `SOUL.md` ⇒ N 份拷贝、改一次改 N 处、必然漂移），也不是单个项目的约定。备选方案有三个：(a) **放在实例的 workspace 目录**，让所有智能体从同一个工作区读 —— 但智能体的工作区是**各自**的执行环境（代码/产物/临时文件，生命周期跟任务），"实例工作区"在框架里并不存在，要造它就得先给实例一层"共享执行目录"，把身份层的东西塞进执行层；(b) **放进每个 profile 的 `SOUL.md`**（拷贝方案，漂移不可避免，且 SOUL 是人格不是团队规范）；(c) **放进项目目录**（项目是业务域，团队规范跨项目，作用域对不上）。
- **Decision**：文件放在实例数据目录（`$SHEPHERD_HOME/AGENTS.md`、`profiles/<id>/AGENTS.md`、`projects/<id>/AGENTS.md`），由**上下文构建器**在每次 `build()` 时现读并注入到身份层：
  1. **顺序 = 优先级**：instance → profile → project（由宽到窄），注入文案明写「越靠后越具体，冲突时以靠后者为准」，不另设权重表。
  2. **注入位置是身份层**（边界规则之后、Zone 1→2 分隔之前），与 `SOUL.md` 同级；不覆盖 SOUL、不改 `output_rules`，空串时**一个字节都不加**。
  3. **不缓存**：每轮现读，文件改动下一轮生效（用户明确要求"规范改了立刻生效"），代价是几次 `open()`。
  4. **失败跳过、绝不降级**：缺失 / 非普通文件 / 读失败 ⇒ 跳过该份并继续；加载异常在加载器内吞掉，`assemble` 再兜一层，绝不因此走 fallback 上下文。
  5. **不创建任何目录或文件**，也**不引入实例 workspace 概念**：`paths` 只返回路径，有没有这份文件由管理员决定。只认大写 `AGENTS.md`，不做小写兜底（小写同名文件常是私有笔记）。
  6. **大小受控**：单文件 64 KiB、总量 128 KiB，超出截断并写明原文字节数；一份都没进来的在末尾列名。
- **Consequences**：改团队规范不再需要改 N 份 SOUL，也不再需要重启网关；没有文件时上下文与引入前**逐字一致**（零迁移）。代价与限制：每轮多几次文件读（页缓存命中，可忽略）；`AGENTS.md` 与 `SOUL.md` 同级可信，写它等于改所有智能体的行为基线 ⇒ 需要管理员级权限；项目级注入要等 `project.yaml` 一起接线（加载器已支持 `project_id` 参数，网关侧本卡只传 profile）；不做 diff/版本化，历史交给实例目录自身的 git/备份策略。
- **Related**：[design/agents-md.md](../design/agents-md.md)、[design/configuration.md](../design/configuration.md)（路径解析）、`src/shepherd/context/agents_md.py`、`src/shepherd/paths.py`、`src/shepherd/context/builder.py`、`src/shepherd/gateway/core.py`、`tests/test_context_agents_md.py`、`tests/test_context_intelligence.py`、`tests/test_gateway_core.py`
