# ADR-A071: 归属 gate 的 legacy 过渡与 revision 语义

- **ID**：ADR-A071
- **Date**：2026-12-12
- **Status**：accepted（落地 [智能体归属绑定](../design/agent-ownership.md) §八 · `src/shepherd/flow/subjects.py::_check_ownership`、`src/shepherd/flow/credentials.py::mint_key`、`src/shepherd/identity_ownership.py`、`src/shepherd/cli.py::_handle_ownership`）
- **Context**：#28 把「这个智能体归谁」从凭据属性（`agent_keys.owner_uid`，谁铸的钥匙）搬成独立关系表（`agent_ownership` + revision 版本线）。上线即撞上存量数据：`agent_keys.authz_revision` 是本轮新加的列，此前签发的凭据全是 `0`，而一旦主体有了 active 绑定（revision ≥ 1），它们与绑定「版本不相等」⇒ 按新 gate 一律 `authz_stale`。同一时刻还有第二个问题：撤销绑定时要不要顺手把该 agent 的过期凭据批量吊销。两条都有看起来更「干净」的备选：(a) 迁移时按现有 owner 回填 revision=1；(b) 撤销时 `UPDATE agent_keys SET status='revoked'` 批量吊销。
- **Decision**：
  1. **`authz_revision == 0` 且凭据 `owner_uid` 非空 = legacy 放行**（标记 `legacy_unbound`，每 uid 每小时一条 warning），**不回填、不猜测**旧值；主体一旦建立绑定，同一把凭据立刻判 `authz_stale`。理由：回填等于替历史签发行为「背书」——那把 key 到底是谁同意的，库里没有答案，猜一个 revision 就是把自述又写回数据层。legacy 放行是**升级当天的缓冲垫**，不是可复用的长期豁免。
  2. **撤销只 `revision += 1`，不批量吊销 key**。理由：凭据的作用是「证明主体是谁」，绑定的作用才是「它归谁」；把两者混在撤销里会让「换绑后重新铸造」变成隐式行为，也销毁了「旧 key 在哪台机器上、什么时候被拒」的审计线索。`revision` 只增不减，旧 key 下一次请求自然 `authz_stale` —— 判定留在请求时，可解释。
- **Consequences**：升级当天不会整片 403，但**存量集群会在主体建立绑定后陆续看到 `authz_stale`**（一次性的、可预期的迁移噪声）；`shepherd ownership reconcile` 因此是**只读**盘点（按 uid 聚合 `authz_revision=0` / `owner_uid=''` 的 active 凭据，只给建议命令），绝不自动 reconcile 写库 —— 建立绑定是人的动作。代价还有两条已知限制：legacy 放行的 warning 是按 uid 限流的，多实例部署下每小时最多 N 条（不做跨进程去重）；撤销后的在途调用不中断，下一次调用才按新 revision 判定。
- **Related**：[design/agent-ownership.md](../design/agent-ownership.md) §六（运维 CLI 与 bootstrap）/ §八（运行时判定与存量 reconcile）、`src/shepherd/flow/subjects.py`、`src/shepherd/flow/credentials.py`、`src/shepherd/identity_ownership.py`、`src/shepherd/cli.py`、`tests/test_subjects_ownership_gate.py`、`tests/test_cli_ownership.py`
- **补记（0.9.1 · [ADR-A112](ADR-A112-provisioning-agent-identity-http.md)，两轴拆分；本文件的 legacy 结论不变）**：0.9.1 起 `agent_ownership` 多一列 `credential_revision`（凭据纪元），`revision` 只表达归属 / 授权 CAS。本文件「`authz_revision == 0` 且 `owner_uid` 非空 ⇒ legacy 放行」与「撤销不批量吊销 key」逐字保留；差别只在比较口径 —— 凭据侧的 `authz_revision` 现在与 `effective_credential_revision`（`credential_revision` 缺列 / 0 时按 `revision` 兜底）比较，撤销 / 换绑同时抬两轴，旧的 `authz_revision == revision` 存量 key 在回填后仍然相等 ⇒ 升级当天不被误判 stale。
