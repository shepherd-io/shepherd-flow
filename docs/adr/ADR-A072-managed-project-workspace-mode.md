# ADR-A072: 管理型项目允许没有工作区 —— 用显式 `workspace_mode`，不从「缺 path」推断

- **ID**：ADR-A072
- **Date**：2026-12-12
- **Status**：accepted（落地 [术语表](../design/glossary.md)「项目与工作区（workspace_mode）」· `src/shepherd/flow/projects.py`、`src/shepherd/flow/db.py::_migrate_project_workspace_mode`、`src/shepherd/migrations/041_project_workspace_mode.sql`、`src/shepherd/cli.py::_handle_project`、`src/shepherd/tools/project_tool.py`、`src/shepherd/api/reads.py::_project_row`）
- **Context**：建项目此前**必须**给绝对路径（「不建空项目」），于是「计划 / 文档 / 讨论」这类没有代码仓库的项目只有两条烂路：编一个假路径（把假事实写进 `project_paths`，搜索类工具随后在不存在/错的目录上工作），或者根本建不出来（业务范围无法声明、Story 无处可绑）。要让它们合法，看起来最省事的是**把「有没有路径」当判据**：`paths=[]` 就当管理型项目（建项目不必给路径、读面看到空路径就当没有工程）。备选还有两个：(a) 建一张独立的 `management_projects` 表（两个项目概念、两套读口，绑定/权限/编号全要分叉）；(b) 保留必填路径、允许 `/dev/null` 之类占位（假事实入库，且删路径时会静默改变语义）。
- **Decision**：加一列 `projects.workspace_mode`（`integrated` 默认 / `none`），**语义只由这一列表达**：
  1. **不靠「缺 path」推断**。读面只如实返回 `workspace_mode`，`paths=[]` 不是异常也不是推导输入；一条 `integrated` 项目把路径删光之后**仍是** `integrated`（它在等新路径）。这样「一次误删路径」不会静默把项目改造成另一类。
  2. **两个方向都不自动，只有一个例外**：`none` 项目**第一次** `add_path()` 在同一事务里把 mode 翻成 `integrated`（并让该路径成为 `primary`）—— 这是「先有 primary 才能加 secondary」的机械结论，不猜意图；对 `none` 项目显式要 `secondary` 直接报错。反向（删路径 ⇒ 转回 `none`）不做，那是显式动作。
  3. **入口按 mode 分流、两个方向都硬报错**：`integrated` 无路径 ⇒ 原错误 + 提示可用 `--workspace-mode none`；`none` 给路径 ⇒ `workspace_mode_conflict`（工具）/ 参数非法（CLI），**不**静默忽略、**不**自动转模式。工具的 `paths` 因此从 schema 级 `required` 里拿掉（必填判据改在 handler 里按 mode 分流）。
  4. **老库按事实回填一次**：补列默认 `integrated` 只保证「列在」，事实由 `migrations/041` 与运行时 `_migrate_project_workspace_mode` 写入（有 `project_paths` 行 = `integrated`，一条都没有 = `none`），用 `schema_flags` 标记**只跑一次** —— 不在每次读写时按「今天有没有路径」重算，否则删光路径会被静默改写。
- **Consequences**：CLI / 工具的**文案与退出码**变了（`integrated` 缺路径的报错多了「可用 none」的出路；`--path` 从必填变成按 mode 必填），依赖旧文案的脚本/提示词需要同步；`project list` / `show` / `GET /v1/projects` / `project_list` 都多了 `workspace_mode`，旧客户端忽略新键即可（向后兼容）。已知限制：`none` 只是**数据层语义**，哪些工具在管理型项目上该怎么退化（例如搜索类工具没有路径可搜时是提示还是空结果）由各自的 P-Tools 行为决定，本列不替它们下判断；`none` 与 `solo`/`team`（`operating_mode`）是两个正交维度，不互相推导。
- **Related**：[design/glossary.md](../design/glossary.md)、[contracts/api-v1.yaml](../contracts/api-v1.yaml)（`Project.workspace_mode`）、`src/shepherd/flow/projects.py`、`src/shepherd/flow/db.py`、`src/shepherd/migrations/041_project_workspace_mode.sql`、`src/shepherd/cli.py`、`src/shepherd/tools/project_tool.py`、`src/shepherd/api/reads.py`、`tests/test_project_workspace_mode.py`
