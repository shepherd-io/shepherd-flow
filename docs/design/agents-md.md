# 团队规范 AGENTS.md · Team conventions（instance / profile / repo / nested / project）

**一句话**：团队规范有五个发现域，由宽到窄注入系统提示的身份层；**管理员层**（instance / profile / project）
高于**仓库层**（repo / nested），同层内越靠后越具体；预算按优先级分配，先保最具体的那份。

> 面向读者：改上下文装配 / 网关接线 / 项目路径解析的贡献者
> 对应代码：`src/shepherd/context/agents_md.py`（加载器：发现 · 排序 · 预算）、
> `src/shepherd/paths.py`（`get_instance_agents_path` / `get_profile_agents_path` /
> `get_project_agents_path`）、`src/shepherd/flow/projects.py`（`resolve_story_project` /
> `list_paths` —— 项目与仓库路径的唯一来源）、`src/shepherd/context/builder.py`
> （`build(agents_md=...)` 注入点）、`src/shepherd/gateway/core.py`（`ContextAssembler.assemble`
> 接线 + 回合项目域）、`src/shepherd/gateway/tool_use_enforcer.py`（冲突顺序句）
> 对应验收：`tests/test_context_agents_md.py`、`tests/test_context_intelligence.py`
> （`TestContextBuilderIntelligence::test_agents_md_injected_between_boundaries_and_zone2`）、
> `tests/test_gateway_core.py`（`TestContextAssembler`）
> 上位决策：[ADR](../ADR.md)「实例级 AGENTS.md 走上下文注入，不是 workspace 文件」、
> 「#296 D0 —— 项目级 / 仓库级 AGENTS.md 走同一套上下文注入」
> 相关：[项目家](project-home.md)、[群 → 项目绑定](project-binding.md)、
> [配置与实例](configuration.md)、[工具系统](tool-system.md)

> 状态：**0.8.0 已落地（M1–M4）** —— 落地 `context/agents_md.py::load_agents_md` 五层发现域（instance / profile / repo / nested / project）、`paths.py` 固定路径 + `flow/projects.py` 工程路径来源、`gateway/core.py::_turn_project_scope` 接线、`gateway/tool_use_enforcer.py` 冲突顺序句；验收见 §十三。

## 一、要解决的问题

一个实例里跑着若干智能体，它们必须遵守**同一套**团队规范（提交纪律、文档规范、
语言与格式要求、边界约定）。这些规范有五个不同粒度，每个粒度对应一个**发现域**：

- **实例级**——本实例**所有**智能体都要遵守（团队规范）
- **profile 级**——某一个智能体的专属规范（例如"你只负责审核，不要自己改代码"）
- **仓库级**——某个工程仓库的约定（例如"这个仓库禁止 `git checkout`"）；随仓库走，
  任何拿到这个仓库的人都会看到
- **目录级**——仓库里某个子树 / 子项目的约定（monorepo：`services/api/` 有自己的规矩）
- **项目级**——**本实例管理员**对这个项目的裁定（同一个仓库在别的实例里未必同一条规矩）

没有这套机制时，规范只能写进每个 profile 的 `SOUL.md`（**N 份拷贝**，改一次要改 N 处，
漂移是必然的），或者写进项目 workspace 的 `AGENTS.md`（要求每个智能体的工作区都
对齐到同一个目录 —— 但智能体的工作区是**各自**的，工程里根本不存在"实例工作区"）。
所以规范走**上下文注入**：文件按发现域放在对应位置，由上下文构建器每次装配时读进来。

**0.7.x 的落地只通了两层**（加载器里写了三层参数，但网关只传 `profile_id`）：

1. `projects/<project_id>/AGENTS.md` **不可达** —— 加载器支持 `project_id` 参数，
   网关侧只传 profile，这份文件从来没有被注入过；
2. **仓库自己的 `AGENTS.md` 不认识** —— 加载器只看 `$SHEPHERD_HOME` 下的固定路径，
   而真正写仓库约定的文件躺在 `project_paths` 指向的工程目录里；
3. **没有嵌套 / 最近目录发现** —— `src/.../AGENTS.md`、`services/foo/AGENTS.md` 这类
   子树规范不可见；
4. **单一 128 KiB 钱包按读序吃满** —— 实例文件先吃，最具体的项目层最先被挤掉；
5. `gateway/tool_use_enforcer.py` 的冲突顺序句写着「项目 AGENTS.md」，但那一层进不了提示。

## 二、五个发现域

```text
$SHEPHERD_HOME/                                    # 实例数据目录
├── AGENTS.md                                      # ① instance：本实例所有智能体
├── profiles/<profile_id>/
│   └── AGENTS.md                                  # ② profile：这个智能体
└── projects/<project_id>/
    └── AGENTS.md                                  # ⑤ project：本实例对这个项目的裁定

<project_path>/                                    # 项目绑定的工程路径（project_paths.path）
├── AGENTS.md                                      # ③ repo：这个仓库的约定
└── <子目录>/…/AGENTS.md                           # ④ nested：子树 / 子项目的约定（≤3 层）
```

| # | 域 | 标签（注入标题里） | 位置来源 | 谁在写 | 读序 | 优先级 |
|---|---|---|---|---|---|---|
| ① | instance | `instance` | `paths.get_instance_agents_path()` | 本实例管理员 | 1 | 管理员层 · 低 |
| ② | profile | `profile:<profile_id>` | `paths.get_profile_agents_path()` | 本实例管理员 / 该智能体 | 2 | 管理员层 · 中 |
| ③ | repo | `repo:<AGENTS.md 绝对路径>` | `project_paths`（primary 在前） | 仓库作者 / 贡献者 / 工具 | 3 | 仓库层 · 最低 |
| ④ | nested | `nested:<AGENTS.md 绝对路径>` | `project_paths` 之下的有界扫描 | 同上 | 4（浅→深） | 仓库层 · 越深越高 |
| ⑤ | project | `project:<project_id>` | `paths.get_project_agents_path()` | 本实例管理员 | 5 | 管理员层 · 最高 |

三条布局规矩：

1. ①②⑤ 是**固定路径**，全部经 `paths.py` 出口解析（改 `SHEPHERD_HOME` 整组跟着走）；
   ③④ 的根来自 `project_paths`（经 `flow/projects.py::list_paths` / `resolve_story_project`），
   **不得**写进 `paths.py` —— 工程路径不是实例数据目录的一部分，它的真源是 flow.db。
2. 加载器**不创建**任何目录或文件；没有文件时上下文与引入本机制之前逐字一致（空串不注入）。
3. 只认**大写 `AGENTS.md`**，不做 `agents.md` 小写兜底 —— 小写同名文件很可能是个人的
   私笔记（很多工具的约定就是小写），静默把它当团队规范注入会给所有智能体灌进一堆
   无关内容。也不认 `AGENTS.override.md` / `AGENTS.local.md` / `CLAUDE.md` 等别名
   （标准只要求 `AGENTS.md`，别名与 local overlay 留作后续独立议题）。

每份存在的文件在 system prompt 里带二级标题，正文**原样保留**（不改写、不折叠）：

```text
## 团队规范 · AGENTS.md（instance）
## 团队规范 · AGENTS.md（profile:<profile_id>）
## 团队规范 · AGENTS.md（repo:<AGENTS.md 绝对路径>）
## 团队规范 · AGENTS.md（nested:<AGENTS.md 绝对路径>）
## 团队规范 · AGENTS.md（project:<project_id>）
```

## 三、发现规则

每份候选是 `(label, path)`；label 只用于注入标题、日志与「未注入」清单，形状见上表。
**发现是只读的**：只 `lstat` / `read`，不建目录、不写文件、不改 mtime。

### 3.1 固定路径（① ② ⑤）

- 路径由 `paths.py` 三个函数给出；`profile_id` / `project_id` 先过**非法 id 校验**：
  空串、`.`、`..`、含 `/` `\` 或 NUL ⇒ **该层跳过** + `logger.warning`
  （与 `flow/projects.get_project_home` 同一套判据；防 `..` 拼出目录之外的路径）。
- `project_id` 为空 ⇒ ⑤ 不读（沿用既有语义：没有项目上下文就不注入项目规范）；
  ③④ 同样不读（仓库层只在项目上下文里成立，见「项目上下文从哪来」）。

### 3.2 仓库根（③ repo）

- 对项目的**每条工程路径** `<path>`（`project_paths`，primary 在前、其余按 `id` 升序），
  候选是 `<path>/AGENTS.md`。
- **只读路径本身那一层**：不向上找 `.git`、不读 `<path>` 的父目录（越出管理员登记的边界），
  也不在构建期向下扫（向下属于 ④，有独立上限）。
- 路径必须是**存在的目录**且为绝对路径（`project_paths` 落库即规范化过的绝对路径）；
  否则跳过并 `logger.debug`。
- 每个项目最多发现 **`REPO_MAX_ROOTS = 8`** 条工程路径，超出部分记入「未注入」清单
  （`repo:<path>`），不静默丢弃。

### 3.3 嵌套（④ nested）

- **范围**：只在 `<path>` 之下；**永不**越过 `<path>` 向上，也不扫项目之外的任何目录。
- **深度**：相对 `<path>` 最多下探 **`NESTED_MAX_DEPTH = 3`** 层目录
  （`<path>/services/AGENTS.md` = 1 层；`<path>/services/api/AGENTS.md` = 2 层；
  `<path>/a/b/c/AGENTS.md` = 3 层）。根自身那一层是 ③，不重复算。
- **遍历**：BFS（每层目录按名字排序），每个工程路径最多检查 **`NESTED_MAX_DIRS = 200`**
  个目录；到顶即停。**不进入符号链接目录**（`is_dir(follow_symlinks=False)`）。
- **跳过目录**：任何以 `.` 开头的目录（含 `.git` / `.venv` / `.github`），以及
  `node_modules`、`__pycache__`、`dist`、`build`、`target`、`coverage`。
- **文件判定**：`os.lstat` 为**普通文件**才读（符号链接 / 目录 / FIFO 一律跳过并
  `logger.debug`）；`os.path.realpath` 必须仍落在该工程路径的 `realpath` 之内（见「信任边界与安全」）。
- **读序（= 注入序）**：工程路径按 `project_paths` 顺序（primary 在前）；同一路径内
  `(相对深度 升序, 相对路径字典序)` —— 浅的在前、深的在后，**越靠后越具体**。
- 同目录只有一个 `AGENTS.md`，不做「每目录只取一个」的覆盖规则（别名提案见「已知边界」）。

### 3.4 发现上限（硬上限，不是配置项）

数字先**冻结为模块常量**（`context/agents_md.py`），不开配置键：

| 常量 | 值 | 语义 |
|---|---|---|
| `MAX_FILE_BYTES` | 64 KiB | 单份文件正文上限（沿用） |
| `MAX_TOTAL_BYTES` | 128 KiB | 一次注入的总上限（沿用） |
| `REPO_MAX_ROOTS` | 8 | 每项目发现的工程路径上限（③） |
| `NESTED_MAX_DEPTH` | 3 | 嵌套下探深度上限（④） |
| `NESTED_MAX_DIRS` | 200 | 每个工程路径检查的目录数上限（④） |

发现阶段撞到上限时**要在注入文本里说出来**（静默的「只看到一部分」比截断更糟）：

```text
> ⚠️ 团队规范发现上限（每项目 ≤8 个仓库路径 / 嵌套深度 ≤3 层 / ≤200 目录）：以下文件未注入：repo:/srv/lib
```

## 四、不建实例 workspace（这条是设计，不是省略）

需要强调的不是"做了什么"，而是**没有做什么**：

- 本机制**不创建**任何目录或文件（`paths.get_*_agents_path()` 只返回路径，加载器只读；
  仓库层的目录扫描也不建任何东西）
- **不引入"实例 workspace"概念**：智能体的工作区仍是各自独立的目录；
  团队规范不需要它们共享一个物理目录
- 没有文件时**上下文与引入本机制之前逐字一致**（空串不注入），所以是零迁移的行为变更

为什么不用 workspace 文件：workspace 是**执行环境**（代码、构建产物、临时文件），
它的生命周期跟随任务；团队规范是**身份**的一部分，生命周期跟随实例。把规范放进
工作区等于把"团队的规矩"降级成"某个目录里的一个文件"——换个工作区就丢失，
多智能体之间还要靠人肉同步。仓库层的规范**仍然**读的是仓库根与子树里的文件（它们本来就
属于仓库），但注入走的是上下文，不依赖任何智能体"在某个工作区里"。

## 五、顺序与优先级

**读序（= 注入序，由宽到窄）**：

```text
instance → profile → repo（primary 在前） → nested（浅→深） → project
```

**冲突时谁赢 —— 两档，不是单一序**：

1. **管理员层**（`instance` / `profile` / `project`）**高于仓库层**（`repo` / `nested`）。
   仓库文件随仓库走，可能由贡献者、上游同步或工具写入（见「信任边界与安全」）；
   它不能压过本实例管理员的政策。
2. **同层内越靠后越具体，冲突时以靠后者为准**：
   - 管理员层：`project` > `profile` > `instance`
   - 仓库层：目录越深越具体（`nested` 的深层 > 浅层 > `repo` 根）

注入文案第一段明写这两条（`_ORDER_NOTE`）：

> 以下是本实例加载的团队规范（`AGENTS.md`）。顺序由宽到窄：instance → profile → repo → nested → project。
> **管理员层**（instance / profile / project）由本实例管理员撰写，优先级高于**仓库层**（repo / nested，内容随仓库走）。
> 同层内越靠后越具体，冲突时以靠后者为准：管理员层 project > profile > instance；仓库层目录越深越具体（nested > repo）。

为什么不是「单一序即优先级」：0.7.x 的三层都在管理员层里，靠后 = 更具体 = 更优先，
一条规则够用；加入仓库层后，「仓库根（一个仓库都适用）」排在「实例（所有仓库都适用）」
之后 —— 若仍按单一序，仓库文件就能推翻实例级安全规定。所以拆成两档，**顺序仍由宽到窄**，
冲突判定看档位。

**另外两处同口径**：

- `gateway/tool_use_enforcer.py` 的冲突句（给模型的执行纪律）改成
  「用户指令 > 管理员规范（项目 / Profile / 实例 `AGENTS.md`）> 仓库规范（`repo` / `nested`
  `AGENTS.md`）> 技能」；
- **nested 的「最近」语义**：某个文件落在多份 nested 范围内时，以**目录最深**的那份为准
  （浅的仍然有效，只是被深的在同一范围内覆盖）。注入一次性带上所有已发现的文件，
  每条带绝对路径标签，模型据此对号入座 —— 构建期没有「当前目标文件」这个概念（见「已知边界」）。

## 六、项目上下文从哪来（`project_id` 与仓库路径）

**与路径工具同源**（唯一解析入口，不做第二套）：

| 来源 | 解析 | 开关 |
|---|---|---|
| ① **会话焦点 Story** | `SessionManager.session_story_id(session_id)` → `flow.projects.resolve_story_project(story_id)` → `(project.id, all_paths)` | 无（P-Tools 也是这条路） |
| ② 群话题 → 项目绑定 | `SessionManager.resolve_project(chat_id)` → `flow.projects.list_paths(project_id)` | 受 `projects.enabled`（`rollout_flags.project_domain`）门禁 |

- ①优先：有焦点 Story 就用**它的项目**（与 `read_file` / `patch` / `search_files` /
  `terminal` 经 `flow/project_context` 解析出的项目是同一个）。两者都命中且不同时以 ① 为准并
  `logger.debug` —— 「工具在哪个项目里干活」与「注入哪个项目的规范」不允许分叉。
- ②是回落：群绑定了项目但还没有焦点 Story 时，群里的规范仍然是那个项目的。
  这条来源**沿用既有灰度**（`projects.enabled` 关 ⇒ `project_domain()` 返回 `''` ⇒ 不取），
  0.7.x 关着开关时的行为逐字不变。
- 解析失败 / 库打不开 / 表不存在 ⇒ 按「没有项目上下文」处理（`('', [])`），
  **绝不**让一条坏库把上下文拖进 fallback。
- 没有 Story 也没有群绑定 ⇒ ③④⑤ 都不注入（只剩 ①②）—— 这是常态，不是故障。

**传递路径**（`gateway/core.py`）：

```text
_process_for_profile(msg, user, session_id, profile_id, …)
   └─ _turn_project_scope(msg, session_id)  →  (project_id, repo_paths)
        └─ ContextAssembler.assemble(…, project_id=…, repo_paths=…)
             └─ load_agents_md(profile_id, project_id, repo_paths=repo_paths)
```

- `assemble()` 新增两个 keyword-only 参数（默认 `""` / `()`）—— 旧调用方（测试里的
  `RecordingBuilder`、`_process_for_profile` 的既有位置参数）逐字兼容；
  `load_agents_md(profile_id, project_id="", *, repo_paths=())` 同样保持旧位置参数可用。
- `repo_paths` 只在 `project_id` 非空时被读取（没有项目上下文就没有仓库层）；空串 / 空序列
  ⇒ 与 0.7.x 同一份输出。
- 现有 `assemble()` 的 try/except 兜底不变：加载器抛什么都只让 `agents_md` 为空串，
  **绝不**因为 `AGENTS.md` 出问题就把上下文降级成 fallback。

**别的构建入口**：`cli.py` 的交互式 CLI 构建本来就没有接 `agents_md`，本设计**不改**它
（已知边界）；web / 飞书 / 牧笛都走 `GatewayCore` ⇒ 同一条路。

## 七、信任边界与安全

**两档可信度**：

| 档 | 来自 | 可信度 | 在冲突里的位置 |
|---|---|---|---|
| 管理员层（① ② ⑤） | 本实例管理员手写 | 与 `SOUL.md` 同级（本地管理员内容） | 行为基线；优先 |
| 仓库层（③ ④） | 仓库里的文件（作者 / 贡献者 / 上游 / 工具都可能写过） | **仓库数据，不是管理员政策** | 约定与参考；让位管理员层 |

对**所有**层（沿用）：

- 本模块**不解析**内容（不认任何指令语法、不建 AST、不做模板替换）
- **不执行**内容（不当脚本、不展开命令）
- **不把内容当成工具指令**（它只是被注入的文本，工具仍只由框架注册表定义）

推论：写管理员层需要和改 `SOUL.md` 同级的权限（管理员 / 有实例写权限的人）；
它不是"用户可以随手投喂的数据"—— 往这里写东西等于改所有智能体的行为基线。

对**仓库层**另有四条：

1. **不能授予权限**：它不改变 SelfGuard 的保护目录 / 保护文件、审批策略、工具注册表、
   沙箱范围 —— 这些判定的真源是代码与配置。`AGENTS.md` 的文本只能"说服"模型，
   真正的门禁照旧（`security/self_guard.py`、`approval/`）。
2. **只读普通文件**：`os.lstat` 判定为普通文件才读；`AGENTS.md` 是符号链接 ⇒ 跳过
   （防「仓库里一个软链指向仓库外的凭据文件，读进来进提示」）。读失败只 `logger.warning`
   且**不打内容**。
3. **不越出仓库边界**：不进入符号链接目录；候选文件与工程路径都取 `realpath`，
   候选必须落在该工程路径的 `realpath` 之内（纵深防御；同名前缀的兄弟目录不算在内）。
4. **不向上、不出项目**：不读 `<path>` 之外的任何目录（父目录、相邻仓库、`$HOME` 都不读），
   扫描范围只由管理员登记的 `project_paths` 决定。

`project_id` / `profile_id` 的非法 id 校验见 §3.1 —— 这条对 `get_project_agents_path`
尤其重要：它此前直接把 `project_id` 拼进路径（`../` 可越界）。

## 八、预算：64 KiB / 128 KiB 的分配

两个数字不变（`MAX_FILE_BYTES = 64 KiB`、`MAX_TOTAL_BYTES = 128 KiB`），但
**分配顺序 ≠ 读序**：

1. **读**：所有候选各读一次（单份 ≤64 KiB；超了截断并附
   `…（已截断，原文 N 字节）`，N = 原文 UTF-8 字节数）；空白文件 / 读不到 / 非普通文件 ⇒
   候选作废，不占配额。
2. **分配（先给最有优先级的，预算从高到低发）**：

   ```text
   project → profile → instance → nested（深层先）→ repo 根（primary 在前）
   ```

   每份按「标题 + 正文 + 分隔」的**实际 UTF-8 字节**扣配额（前言先扣）。
   剩余不够整份时：把这份**截断**到剩余额度并附 `…（已截断：总注入上限 128 KiB）`，
   配额随之耗尽；它之后（优先级更低）的候选**整份跳过**，进「未注入」清单。
3. **输出（读序）**：`instance → profile → repo → nested → project` —— 文本里看到的仍是由宽到窄。
4. **页脚**（有未注入时）：

   ```text
   > ⚠️ 团队规范总注入已达 128 KiB 上限，以下文件未注入：project:prj-x、nested:/srv/app/services
   ```

   清单最多列 8 条标签，超出写 `…等 N 份`。页脚不计入 128 KiB 配额（自身 ≤ ~300 字节，
   测试给 `+1024` 容差，与既有实现同口径）。

**为什么要倒着发**：0.7.x 按读序吃满 ⇒ 大实例文件一上来就把 128 KiB 吃掉，最具体的
`project` / `nested` 一份都进不来（最该生效的规范最先被饿死）。倒着发之后被挤掉的
一定是**最宽**的那层（极端的实例文件被截断 / 未注入），且页脚明说 —— 静默丢失比截断更糟。

避免的失败模式不变：把一份 5 MB 的规范文档误当 `AGENTS.md`，直接把上下文窗口吃光，
而且症状是"模型开始胡言乱语"而不是"文件太大"。

**契约变更（1 条）**：`tests/test_context_agents_md.py` 现有的「总量 128 KiB」用例
（三份各 64 KiB−100 字节 ⇒ instance 进、profile 被截、project 未注入）语义翻转：
改为 project 进、profile 被截、instance 未注入。用例名与 docstring 要写明这是 0.8.0
的契约变更（分配顺序倒置），不是放宽或收紧。

## 九、更新语义与缓存

**不缓存**（沿用 0.7.x 的语义，用户明确要求「规范改了就立刻生效」）：

- 每轮 `build()` **现读**所有候选文件 + **现扫** ③④ 的目录（有界遍历：深度 3、目录 200、
  跳过隐藏 / 噪音目录；`os.scandir` 级开销，毫秒量级，页缓存命中）。
- 文件增 / 删 / 改、仓库新增一份子目录 `AGENTS.md` ⇒ **下一轮**就生效，不需要重启网关。
- 代价：每轮多几次 `open()` 加一次有界目录遍历；**不做** mtime 缓存 / inotify / 失效通知
  （「改文件的人知道去通知谁」这个假设在运维手改场景一定不成立）。
- 若将来 profiling 证明扫描是大头：再单独立项做「按 (路径, mtime_ns, size) 的进程内有界缓存」，
  本期不加（缓存要回答失效、软链、并发删除三个问题，不值当）。

这是用户明确要求的语义：**规范改了就立刻生效**。

## 十、注入位置与 prompt-cache

**位置不变**：`ContextBuilder.build(agents_md=...)` 仍是 Zone 1 `[3.7]`，
在边界规则之后、Zone 1→2 分隔之前（身份层，与 `SOUL.md` 同级）：

```text
Zone 1 · Identity: soul → tool_use_enforcement → output_rules → 语言 → 边界 → agents_md
Zone 2 · Environment: skill_index → tool_defs → db_map → memories → user_profile → shared_memory
Zone 3 · Task: date_anchor → perceived_signals → flow_instructions
```

理由：团队规范管的是"你是谁、你要遵守什么"，与 `SOUL.md` 同一层（稳定度最高），
不是"你现在在什么环境里"。放在环境区会被环境信息稀释，且位置会随技能索引长度来回漂移。

三条硬规矩（沿用）：空串 ⇒ **一个字节都不加**（不留空标题、不留空段）；**不覆盖** `SOUL.md`、
**不改** `output_rules`；加载器的任何失败都被它自己吞掉 + `assemble()` 再兜一层（不 fallback）。

**prompt-cache 影响**（DeepSeek / OpenAI 是字节级前缀缓存，`AppendOnlyPrefix` 的设计前提）：

- **同内容 ⇒ 逐字节稳定**：注入文本只由文件内容与路径决定 —— 排序规则确定（§3.3）、
  **不写时间戳 / 不写文件大小**（大小只出现在截断标记里，而截断与否只由字节数决定）。
  同一棵树连读两轮得到同一串字节。
- **文件一变 ⇒ 本会话前缀缓存失效一次**：这是「改了就下一轮生效」的价格（§九）。
  规范类文件的改动频率低（周 / 月级），可接受。
- **换 Story / 换项目 ⇒ 前缀变化**：项目上下文变了（§六），前缀自然不同 —— 等价于换了
  一套上下文，属于预期；同一会话内 Story 焦点切换本来就要确认、就算断会话（`story_switch`）。
- **不逐轮追加到对话**：仓库层与嵌套层都进系统提示，不塞进工具结果 / 用户消息 ——
  不喂大 history，也不随压缩丢失（这正是否决「工具调用时按目标路径注入」的理由，见「已知边界」）。

## 十一、升级兼容与默认行为

- **没有新增配置面**：无配置键、无环境变量、无数据库迁移、无 API / 契约变更、无新灰度开关。
- **零文件 ⇒ 逐字不变**：实例没有 `AGENTS.md`、profile 没有、项目没有、仓库没有 ⇒
  加载器仍返回空串（一个字节都不加）。
- **唯一与非零文件场景的差异**：前言（`_ORDER_NOTE`）文案更新为两档优先级（§五）——
  已有规范文件的部署在升级后第一次装配时前缀会变一次（一次性缓存失效），语义不变。
- **新增可达的层是修复本身**：管理员此前写了 `projects/<id>/AGENTS.md` 却不生效，
  升级后生效 —— 这是 issue 要的行为，不是回归。**回退**：删掉那份文件（或 `mv` 走），
  下一轮回到旧输出；不需要开关。
- **仓库层是自动的**：仓库里本来就有 `AGENTS.md` 的项目，升级后多注入一份仓库约定；
  不想要 ⇒ 在管理员层写相反规则（管理员层优先）或删掉仓库文件。没有另一套开关。
- **预算语义变更**见 §八（契约变更 1 条，随实现卡更新既有用例）。
- **`tool_use_enforcer` 文案变更**：冲突句更新（§五）；没有测试按字面钉住它。

## 十二、实施范围

四步，可以分成 1–2 个 PR；**不改数据库、不改 API、不改配置 schema**。

**M1 · 项目层接上线（最小可交付）**
- `gateway/core.py`：新增 `_turn_project_scope(msg, session_id) -> (project_id, repo_paths)`
  （§六：story 优先、群绑定回落并尊重 `projects.enabled`），在 `_process_for_profile` 里
  调一次，传进 `assemble()`；`assemble()` 新增 `project_id` / `repo_paths` 两个 keyword-only
  参数并透传 `load_agents_md(...)`。
- `context/agents_md.py`：`profile_id` / `project_id` 非法 id 校验（§3.1）。
- `gateway/tool_use_enforcer.py`：冲突顺序句（§五）。

**M2 · 仓库根层**
- `context/agents_md.py`：`repo_paths` 入参 → `<path>/AGENTS.md` 候选（`REPO_MAX_ROOTS`、
  绝对路径 + 存在目录判定、普通文件判定）；标签 `repo:<绝对路径>`。

**M3 · 嵌套层**
- `context/agents_md.py`：`_discover_nested(root)`（BFS、深度 3、目录 200、跳过集合、
  不跟符号链接、`realpath` 包含检查）；标签 `nested:<绝对路径>`；发现上限声明页脚。

**M4 · 预算与文案**
- `context/agents_md.py`：分配顺序倒置（§八）、前言两档文案、未注入清单（≤8 条 + `…等 N 份`）。

**明确不做（本设计范围外）**：
- 不做 `AGENTS.override.md` / `AGENTS.local.md` / `CLAUDE.md` 别名与 local overlay；
- 不做「工具调用时按目标路径注入」（lazy on touch）；
- 不向上找 `.git` / 不读工程路径之外的目录；
- 不做实例 / 仓库 / 嵌套的 workspace 目录、不自动创建任何文件；
- 不做文件监听 / 缓存 / diff / 版本化（`AGENTS.md` 的历史交给所在仓库或实例目录自己的 git）；
- 不读 `project.yaml`（生成物，不是规范来源 —— 0.7.x「等项目清单」的 gating 作废）；
- 不新增「项目段落」/ 不注入 `PROJECT.md` / `facts.yaml`（知识库入口仍走 `knowledge` 工具，另议）；
- 不接 `cli.py` 的交互式 CLI（它本来就不注入 `agents_md`）。

## 十三、验证

```bash
.venv/bin/python -m pytest -o pythonpath=src tests/test_context_agents_md.py \
  tests/test_context_intelligence.py tests/test_gateway_core.py -q
```

- `tests/test_context_agents_md.py`（扩）：
  - 既有 12 条保留，其中「总量 128 KiB」按 §八 改成新分配顺序（契约变更）；
  - repo 根注入与标签；多路径顺序（primary 在前）；路径不存在 / 不是目录跳过；
  - 嵌套：深度与相对路径排序（浅→深）、标签、1–3 层可发现、第 4 层不可发现；
  - 跳过集合：隐藏目录 / `node_modules` 等不进；符号链接文件不读；符号链接目录不进入；
    `realpath` 越界跳过；`AGENTS.md` 是同名目录跳过；
  - 上限：`NESTED_MAX_DIRS`、`REPO_MAX_ROOTS` 触发时页脚有上限声明与未注入清单；
  - 非法 `project_id` / `profile_id` 跳过该层 + warning（不打正文）；
  - 前言含两档优先级文案；无任何文件 ⇒ 返回空串（逐字不变）；
  - 同一棵树连读两轮 ⇒ 输出逐字节相同（前缀稳定性）。
- `tests/test_gateway_core.py`（扩）：
  - 焦点 Story 有项目 ⇒ `build` 收到的 `agents_md` 含 `project:<id>` 段与 `repo:` 段；
  - Story 无绑定 / 解析抛异常 ⇒ `project_id=''`，`agents_md` 只剩 ①②，**不** fallback；
  - 群绑定回落：`projects.enabled` 开 ⇒ 取到项目；关 ⇒ 不取（与 0.7.x 一致）；
  - `_process_for_profile` 把 scope 传进 `assemble`（假 `session_manager` + 临时 flow 库）。
- `tests/test_context_intelligence.py`：位置断言不变（边界之后、Zone 2 之前）—— 无需改。

## 十四、已知边界

- **构建期没有「当前目标文件」**：nested 是**一次装配时全量带上**（深度 ≤3），不是
  「工具碰哪个路径才注入哪个目录的 `AGENTS.md`」。否决 lazy-on-touch 的三条理由：
  ① `assemble()` 在循环之前，拿不到目标路径；② 注入进工具结果会随历史压缩丢失，之后要靠
  会话级去重状态决定是否重发 —— 丢一次就永远丢；③ 同一份文件在会话里重复出现会喂大
  context。代价：深于 3 层的目录没有嵌套规范（文本里说「不发现」，不等于「不存在」）。
- **仓库层是低可信来源**：模型仍可能被仓库文件的内容影响（它就是干这个的）；
  真正的门禁是 SelfGuard / 审批 / 工具注册表，不随文本变化。本期**不**给仓库 `AGENTS.md`
  加写保护（属 `protected_files` 的议题：管理员层文件也还没进清单，另议）。
- **单一实例口径**：实例 / profile / 项目三层都由本实例管理员维护，不做多租户权限；
  仓库层跨实例共享（同一仓库被多个实例绑定就各读各的，内容天然一致）。
- **不做**热重载通知、diff、版本化：`AGENTS.md` 的版本管理交给实例目录 / 仓库自己的 git，
  框架只负责读。
- **中文标点 / emoji 计字节按 UTF-8 实算** —— 上限是**字节**不是字符，避免与文件大小直觉不符。
- **`cli.py` 交互式 CLI 不注入** `AGENTS.md`（历史如此，本设计未接线）；
  web / 飞书 / 牧笛走 `GatewayCore`，都在覆盖范围内。
