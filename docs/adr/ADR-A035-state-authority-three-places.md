# ADR-A035: 状态权威落在三处 —— 唯一写入口、数据库级唯一性、触发器门禁

- **ID**：ADR-A035
- **Date**：2026-11-25
- **Status**：accepted（设计已定，尚未实现）
- **Context**：Story / Flow 通过接口对外开放时，出现三个新前提：执行体可能不在本机（不可观察、不可终止）、操作者不是本实例进程（需要可验证身份）、交付物不只是代码。现有实现在三处撑不住：任务没有领取记录（`update_task_status()` 是无条件 UPDATE）、完成判定只看阶段与任务状态、归档有四条口径不同的路径（其中待收口超时会归档未完成的 Story）。再叠加一层对外接口，就是第五条口径。
- **Decision**：
  1. **写路径收敛**：所有状态变更走单一命令服务，接口层只做认证、校验、转发，禁止出现写 SQL 字面量。原子性只能在进程内的单一事务边界里做。
  2. **唯一性落库**：任务唯一有效领取用部分唯一索引（`WHERE state='active'`）、Story 唯一有效项目绑定、验收结论不可覆盖用触发器。不靠调用方自觉。
  3. **门禁收敛**：`release_gate()` 唯一判定，通过后签发一次性、5 分钟有效的 `gate_token`；`BEFORE UPDATE` 触发器校验 token，使手工改库与未来新增路径同样被拦。
  4. **身份与授权分离**：认证（凭据）、账号状态、项目角色、任务职责四级各自判定；「在线」不参与任何一级；验收独立性比到 owner 级，而非 uid 级。
- **Consequences**：
  - 触发器一旦对某项目生效，该项目存量「已完成但未验收」的 Story 会立刻无法归档 ⇒ 必须按「装 schema 不启用 → 改调用方只记录 → 置 `enforce=1` → 收口」四步灰度
  - 存量测试会红（归档与完成相关断言），这是门禁真的生效的证据，不是回归
  - **装 ≠ 启用**：门禁表与触发器单独成一层，开关是 `gate_policy` 数据行；空表时触发器条件恒假，单独使用内核的实例行为不变
  - SQLite 单写者成为并发上限；内部平台量级够用，多租户化前需把方言隔离在一层
  - 跨机场景下平台只能保证权威状态不被旧执行者污染，不能保证它没有产生副作用；该限制须写入产品语义
- **Related**：[design/api-and-state-integrity.md](../design/api-and-state-integrity.md)、[contracts/release-gate.md](../contracts/release-gate.md)、[contracts/state-integrity-schema.sql](../contracts/state-integrity-schema.sql)
