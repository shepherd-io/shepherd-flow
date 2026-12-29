-- 074: 0.8.3 / #510 M1 · gate decider modes（workflow_policies 2 列 + issue_gate_results 3 列）
-- Gate decider modes: per-policy decider mode columns plus gate-result audit columns
--
-- 对应设计：docs/design/work-item-status-and-roles.md §8.17（0.8.3 · #510 · M1 配置面）
--           docs/design/workflow-policy-clone-rebind.md §七（克隆口径更新）
-- 对应代码：src/shepherd/flow/db.py（_RUNTIME_COLUMN_DDL 同列同序）
--           src/shepherd/flow/status_policy.py（Policy.decider_modes / load_policy 读列与校验）
--           src/shepherd/flow/workflow_config.py（validate_gate_deciders / policy_view / issue_workflow_view）
--           src/shepherd/flow/commands.py（create / update / clone 读写 gate_deciders）
--
-- requires-table: workflow_policies, issue_gate_results
--
-- 为什么需要：
--   * 门禁判定人的不变式（必须显式槽位、必须与经办人不同责任主体）目前是代码常量。
--     #510 让「判定人模式」成为策略的一部分：review_decider_mode / qa_decider_mode ∈
--     {independent, self_ok}，默认 independent = 今天的行为。
--   * 门禁结论是 append-only 的历史真源：判定当时的模式 / 来源 / 是否同一责任主体
--     必须随结论一起落库（decider_source / decider_mode / self_decided），事后改策略
--     不影响历史解释。
--
-- 幂等 / 升级窗口安全：
--   * 只 ADD COLUMN，全部 NOT NULL + DEFAULT（存量行天然等于今天行为，零回填、零新表、
--     零 seed）；与 append-only 触发器不冲突（触发器只拒 UPDATE / DELETE）。
--   * DEFAULT：review_decider_mode / qa_decider_mode = 'independent'；
--     decider_source = 'slot'；decider_mode = 'independent'；self_decided = 0。
--   * 🔴 生产 flow.db 不跑 MigrationRunner：运行时由 flow/db.py::ensure_schema() 自愈
--     （_RUNTIME_COLUMN_DDL），本文件与它逐列同序 —— **改一处要改两处**。
--   * 无 CHECK：枚举合法性由写侧校验、读侧 fail closed（缺列 / 缺值 ⇒ independent）；
--     与既有 ALTER 只补列的纪律一致。

ALTER TABLE workflow_policies ADD COLUMN review_decider_mode TEXT NOT NULL DEFAULT 'independent';
ALTER TABLE workflow_policies ADD COLUMN qa_decider_mode     TEXT NOT NULL DEFAULT 'independent';

ALTER TABLE issue_gate_results ADD COLUMN decider_source TEXT NOT NULL DEFAULT 'slot';
ALTER TABLE issue_gate_results ADD COLUMN decider_mode   TEXT NOT NULL DEFAULT 'independent';
ALTER TABLE issue_gate_results ADD COLUMN self_decided   INTEGER NOT NULL DEFAULT 0;
