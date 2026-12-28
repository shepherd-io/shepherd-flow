# ADR-A075: 项目清单是生成物，落盘在首次使用（惰性）

- **ID**：ADR-A075
- **Date**：2026-12-12
- **Status**：accepted（落地 [项目家](../design/project-home.md) · `src/shepherd/flow/projects.py`（`get_project_home` / `ensure_project_home` / `sync_project_home`）、`src/shepherd/flow/commands.py::create_issue` 与 `::set_project_display_name` 的提交后触发、`src/shepherd/paths.py::get_projects_dir`）
- **Context**：项目在库里是完整实体，但磁盘上没有它自己的位置 —— 项目级 `AGENTS.md` 与 `knowledge/` 已经假设 `$SHEPHERD_HOME/projects/<id>/` 存在，中间那层却没人负责创建；而人/脚本要「按项目找东西」只能翻数据库。要补这份元数据（`project.yaml`）就得回答两个问题：(a) **它是真源还是生成物** —— 若双向同步，`name` / `display_name` / `workspace_mode` 每个字段都会出现两个写入口与两种失败语义；(b) **什么时候写** —— 建项目时写（eager）还是首次使用时写（lazy）？
- **Decision**：清单是**生成物**，且**惰性落盘**：
  1. **DB 唯一真源**：`project.yaml` 只由 DB 事实渲染（`schema` / `id` / `name` / `display_name` / `workspace_mode` / `created_at`，字段固定），**不反向读回数据库、不做迁移、不做 watcher**。渲染确定性保证「内容一致 ⇒ 一个字节都不写」，不一致才 `tmp + os.replace` 原子重写 —— 手改清单一律在下次访问时被打回。
  2. **惰性**：`create_project` 不碰文件系统；触发点只有两处 —— 第一次 `add_path`、第一次 `create_issue`，都在**事务提交之后**执行（文件 IO 绝不进 `BEGIN IMMEDIATE` 事务）。读路径（`list` / `get` / `show` / `GET /v1/projects`）**永不**创建目录；`set_project_display_name` 只在目录已存在时刷新清单，不存在则不创建。
  3. **失败不反噬业务**：建目录 / 写文件失败只 `logger.warning`，不改库、不让 `add_path` / `create_issue` / 改名失败，下次访问自动重试；非法 `project_id`（空 / `.` / `..` / 含分隔符）直接返回空串，**不拼路径**。
  4. **范围只到「项目在盘上有个身份」**：不建 `knowledge/`（归 `knowledge/scaffold.py`，它要初始化独立 git 仓库并改父仓库 `.gitignore`，有副作用须人确认）、不建任何 workspace 子目录（`workspace_mode='none'` 同样只有元数据目录）。
- **Consequences**：建项目仍是纯库操作（零文件副作用），从没用过的项目不会在盘上留空壳；清单字段永远与现实一致，不存在「盘上说的和库里不一样」的第三种状态；外面有了一个可 `diff`、可 `git` 跟踪的确定性文件。**测试隔离的连带改动**：CLI 端到端用例用子进程，只能继承环境变量，所以 `get_projects_dir()` 补了 `SHEPHERD_PROJECTS_DIR` 覆盖（与 `SHEPHERD_PROFILES_DIR` 同款，只挪项目树、不搬 profile），测试会话级 + 用例级都钉到临时目录。代价与限制：项目家可能**长期不存在**（外部工具须容忍缺文件，用 `get_project_home` 判断而不是假定目录在）；清单不含路径列表（路径真源是 `project_paths` 表，抄一份就是第二个真源）；项目删除时**不删目录**（删盘不可逆，交给管理员/后续归档策略）；落盘失败只在日志里可见（业务侧感知不到，靠下次访问自愈）。
- **Related**：[design/project-home.md](../design/project-home.md)、[design/project-kb-scaffold.md](../design/project-kb-scaffold.md)（`knowledge/` 边界）、[design/configuration.md](../design/configuration.md)（路径解析）、`src/shepherd/flow/projects.py`、`src/shepherd/flow/commands.py`、`src/shepherd/paths.py`、`tests/test_project_home.py`、`tests/conftest.py`
