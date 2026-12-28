# ADR-A054: 生产库迁移先副本演练再上线；完成确认（`resolved -> done`）明确延后

- **ID**：ADR-A054
- **Date**：2026-11-29
- **Status**：accepted
- **Context**：`flow.db` 的表由 `ensure_schema()` 幂等自愈（`RUNTIME_REQUIRED_TABLES` / `RUNTIME_COLUMN_DDL`），**没有**「启动时跑迁移文件」这一步 ⇒ 036 一旦以新代码被首个读写路径调用，就会在生产库上一次性执行加列 / 回填 / 建表，且没有自动回滚。备选：① 写一次性迁移脚本，由部署脚本显式执行；② 直接在唯一的生产库上跑，靠跑前手工备份；③ 只读复制出副本，在副本上连跑两次 `ensure_schema()` 并对账（四组行数、`issues.status` 分布、绑定行原有列内容摘要、逐表行摘要幂等、源库 size/mtime/sha256 未变），上线前另做一份库备份。
- **Decision**：取 ③。副本演练是「这次上线会改生产库什么」的准入证据：四个数（Issue / Task / 绑定 / 无绑定 Issue）必须前后一致，只允许**声明过**的机械改写（`done -> legacy_done`、`open+assignee -> assigned`、legacy 绑定四列回填）；生产库保持未迁移，等新代码首次调用 `ensure_schema()` 时自动迁移，迁移前先备份。
- **Consequences**：上线动作被拆成「演练证据 + 备份 + 首次调用自动迁移」三段，不能再靠「跑一下试试」。演练里暴露了三类**已知延后**：没有 `lifecycle_*` 表族 ⇒ `resolved -> done` 完成确认不存在（`verifier_required` / `self_acceptance` / `human_confirmation_required` 等错误码不可达，`resolved` 当前是终点）；老的 `complete` 命令仍直写 Issue `done` —— 即「最终完成」这条老路**没有**经过新的联调守卫，两条路并存期间不能假设 `done` 都经过 Gate；`legacy_archived` 标记未落地（历史 `archived` 原值保留）。文档按「已落地 / 未落地」逐条标注，避免把设计当现状。
- **Related**：[生命周期与执行 Flow](../design/lifecycle-and-execution-flow.md) §3.5 / §7 / §7.1、[工作项状态与角色](../design/work-item-status-and-roles.md) §8.6、[术语表](../design/glossary.md)、`src/shepherd/flow/db.py::ensure_schema`
