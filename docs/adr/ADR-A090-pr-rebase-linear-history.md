# ADR-A090: PR 统一 rebase 合入，main 历史保持线性

- **ID**：ADR-A090
- **Date**：2026-12-22
- **Status**：accepted（落地 `docs/maintenance/history-policy.md`、`CONTRIBUTING.md`、`docs/design/lifecycle-and-execution-flow.md` §3.6；历史清理已保留备份分支与备份 tag）
- **Context**：0.4.1 发布期间，多个 PR 通过 GitHub API 以 `merge_method=merge` 合入，产生了 merge commit，违反项目既定的 rebase / 线性历史约定，也触发 Identity Audit 把 `GitHub <noreply@github.com>` 的 merge commit 判为未知身份。第一反应是放宽审计（PR #344），随后确认方向错误：默认合入方式必须恢复 rebase，审计只接受 rebase / squash 的线性平台提交。仓库已开源，但已确认无外部下游依赖，允许对已推送 `main` 做一次性线性化重写。备选：(1) 保留 merge commit 并永久放宽审计 —— 否决：把偏差固化进规则，后续历史继续分叉；(2) 前向追加 revert / reapply —— 否决：能恢复内容，但已有 merge commit 仍无法线性化；(3) 直接 force push 不备份 —— 否决：丢失回滚路径。
- **Decision**：
  1. **PR 合入默认一律使用 rebase**（线性历史，不生成 merge commit）；GitHub API 自动化使用 `merge_method=rebase`；PR 分支提交标题以 `(#N)` 收尾，满足 Identity Audit 的平台提交识别。**确实需要 merge 方式时，必须获得人类维护者的显式授权**，否则（包括所有自动化路径）不得使用 merge。
  2. **Identity Audit 维持严格规则**：只接受 `author == committer`，或 `committer=GitHub <noreply@github.com>` 且 subject 以 `(#N)` 结尾（squash / rebase 平台提交）；不接受 `Merge pull request #...` merge commit。
  3. **已推送历史重写需显式授权 + 备份**：先推送备份分支与备份 tag（保留旧 `main` 和旧 `v0.4.1` 目标）；重写后必须保持最终 tree 不变；同步移动 `v0.4.1` tag 与 GitHub Release target，并验证 Identity Audit。
  4. 本次将 `v0.4.0` 之后 19 个 merge commit 对应历史重写为 24 个线性提交（无 merge commit）；`main` 最终 tree 与重写前一致；`v0.4.1` tag 指向重写后的对应提交。
- **Consequences**：`main` 历史线性，Identity Audit 无需放宽即可通过；未来 PR 需保证提交标题带 `(#N)` 并走 rebase。旧的 0.4.1 提交哈希全部变化，已有 clone 需要重新同步；依赖旧提交哈希的外部引用会失效（已确认没有外部跟随者）。`docs/maintenance/history-policy.md` 的「只进不退」新增例外：在明确授权、备份和保持 tree 不变的前提下可重写；本文档不将重写作为常规操作。
- **Related**：[提交历史策略](../maintenance/history-policy.md)、[贡献流程](../../CONTRIBUTING.md)、[生命周期与执行 Flow](../design/lifecycle-and-execution-flow.md) §3.6、[agent branches](../design/agent-branches.md) §16.4
