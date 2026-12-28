# ADR-A106: #296 D0 —— 项目级 / 仓库级 AGENTS.md 走同一套上下文注入：五层发现域、管理员层高于仓库层、预算按优先级倒着发

- **ID**：ADR-A106
- **Date**：2026-12-28
- **Status**：accepted（**0.8.0 设计定稿（docs-only）**；规格 [团队规范 AGENTS.md](../design/agents-md.md)，M1–M4 待实施。0.7.x 的 instance / profile / project 三层与「顺序即优先级」保留，新增 `repo` / `nested` 两个**仓库层**并把 `project` 层接上线）
- **Context**：#40 的加载器写了三层（instance → profile → project），但 `gateway/core.py` 只传 `profile_id` ⇒ `projects/<id>/AGENTS.md` **不可达**；`project_paths` 指向的工程目录里那些真正写仓库约定的 `AGENTS.md` 从来没读过；没有嵌套 / 最近目录发现；`docs/design/agents-md.md` §9 的 gating（「等 `project.yaml`」）已过期；单一 128 KiB 钱包按读序吃满 ⇒ 最具体的 `project` 层最先被挤掉；`gateway/tool_use_enforcer.py` 的冲突句还声明着一个载不进来的层。备选：(a) 只接 `project` 层（最小修复）—— 不够：仓库自己的规范仍然读不到；(b) 让管理员把仓库约定抄一份进 `projects/<id>/AGENTS.md` —— 否决：两份拷贝必然漂移，且抄的是别人的仓库；(c) 把仓库 `AGENTS.md` 当管理员级可信、按单一顺序「最后者赢」—— 否决：仓库文件可能由贡献者、上游同步或工具写入，不能让它压过实例级安全规定；(d) 工具调用时按目标路径注入（lazy on touch）—— 否决：`assemble()` 在循环之前拿不到目标路径，注入进工具结果会随历史压缩丢失、要靠会话级去重状态决定是否重发，还会重复喂大 context；(e) 向上找 `.git` 再读祖先目录 —— 否决：越出管理员登记的工程路径边界；(f) 读 `AGENTS.override.md` / `AGENTS.local.md` / `CLAUDE.md` 等别名与 local overlay —— 否决：标准只要求 `AGENTS.md`，别名另立议题；(g) 新配置键 / 灰度开关 —— 否决：没有要灰度的新入口（文件不存在 = 旧行为），配置面留给真需要时；(h) 本决定。
- **Decision**：
  1. **五个发现域**：读序（= 注入序，由宽到窄）`instance → profile → repo → nested → project`。`repo` = 每个项目工程路径 `<path>/AGENTS.md`（`project_paths`，primary 在前，≤8 个路径）；`nested` = 该路径之下有界扫描（深度 ≤3 层、每个路径 ≤200 个目录、BFS 按名排序、跳过隐藏目录与 `node_modules`/`__pycache__`/`dist`/`build`/`target`/`coverage`），同路径内按（深度升序、相对路径字典序）。标签 `repo:<绝对路径>` / `nested:<绝对路径>`；固定路径三层标签不变。
  2. **优先级两档**：**管理员层**（instance / profile / project）**高于仓库层**（repo / nested）；同层内靠后越具体（管理员层 `project > profile > instance`；仓库层目录越深越具体）。注入文案第一段（`_ORDER_NOTE`）与 `tool_use_enforcer` 冲突句同口径改写（「用户指令 > 管理员规范 > 仓库规范 > 技能」）。
  3. **项目上下文与 P-Tools 同源**：回合 scope = ① 会话焦点 Story → `flow.projects.resolve_story_project`（与路径工具同一解析入口）→ `(project_id, all_paths)`；无 Story 时回落 ② 群话题项目绑定（`SessionManager.resolve_project` → `list_paths`，受既有 `projects.enabled` 门禁）。`ContextAssembler.assemble()` 新增两个 keyword-only 参数（`project_id`、`repo_paths`，默认空）透传 `load_agents_md(profile_id, project_id, repo_paths=…)`；解析失败 / 库坏 ⇒ 当「没有项目上下文」，**不** fallback。
  4. **安全**：仓库层只读普通文件（`lstat` 是符号链接即跳过）、不进入符号链接目录、候选与工程路径取 `realpath` 且候选必须落在该路径内；`project_id` / `profile_id` 走与 `flow.projects.get_project_home` 同一套非法 id 校验；所有层继续**不解析 / 不执行 / 不当工具指令**；仓库层**不能授予权限**（SelfGuard / 审批 / 工具注册表的真源仍是代码与配置）。
  5. **预算仍 64 KiB/份、128 KiB/总量，但分配顺序倒置**：`project → profile → instance → nested（深层先）→ repo 根`，输出仍按读序；截断标记与「未注入」清单沿用，发现上限另给一条声明；这是对「总量 128 KiB」既有用例的**契约变更**（被挤掉的不再是最具体的层）。
  6. **不缓存**：每轮现读文件 + 现做有界目录扫描，增删改下一轮生效；前缀随之变化 ⇒ 该会话前缀缓存失效一次（与「改了就下一轮生效」同一取舍）；注入文案不含时间戳 / 文件大小，同内容逐字节稳定。
  7. **注入位置不变**：仍是 Zone 1 `[3.7]`（边界规则之后、Zone1→2 分隔之前），`build(agents_md=…)` 签名不变；空串 ⇒ 一个字节都不加。
  8. **零配置面**：不新增配置键 / 环境变量 / 迁移 / API / 灰度开关；无任何 `AGENTS.md` 时逐字不变；`cli.py` 交互式 CLI 不接（已知边界）。
- **Consequences**：`projects/<id>/AGENTS.md` 与仓库根 / 子树的 `AGENTS.md` 下一轮即生效；管理员层永远压得住仓库层（仓库内容不能靠文本越权）；被挤掉的一定是最宽的那层且页脚明说；升级无迁移，回退 = 删掉文件。代价：每轮多一次有界目录遍历（毫秒级）；仓库文件变更或换 Story 会让本会话前缀缓存失效一次；深于 3 层、超 200 目录、超 8 个路径的规范不发现（文本明说「不发现」）；仓库 `AGENTS.md` 尚未纳入 `protected_files`（工具可写，属后续 SelfGuard 议题）；不读 `project.yaml`、不注入知识库入口文件。
- **Related**：[团队规范 AGENTS.md](../design/agents-md.md) · [项目家](../design/project-home.md) · [群 → 项目绑定](../design/project-binding.md) · [配置与实例](../design/configuration.md) · [工具系统](../design/tool-system.md)
