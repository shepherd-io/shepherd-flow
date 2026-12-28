# ADR-A040: 门禁 fail-closed —— 判不了就不放行（`check_error`）

- **ID**：ADR-A040
- **Date**：2026-11-26
- **Status**：accepted
- **Context**：`release_gate` 用 `strict = not gated` 区分两条路径，于是 policy 模式
  （`gated=True`）下 `_collect` 捕获求值异常后只 `logger.warning` 并**跳过该项**。表结构
  漂移、半迁移、SQL 报错时那条检查静默通过 ⇒ Story 可能被放行。这是「完成门禁」唯一
  会静默放行的地方。备选：① 把求值失败也塞进 `BLOCKER_CODES` 枚举（**否决**：会改变默认
  `checks` 数量、返回顺序与 `snapshot.checked`，把「跑不了」伪装成「跑过了」）；
  ② 让失败直接抛异常到调用方（**否决**：policy 模式是智能体自动路径，抛异常会让归档入口
  500，而不是给出一份可读的 blocker 清单）。
- **Decision**：新增**非枚举**编码 `check_error`（与 `gate_unavailable` 同款取舍）：
  已开闸项目上任何一项求值失败 ⇒ 该 blocker 进结果、`ok=false`、不签 token；明细进
  `snapshot.errors = [{check, error_type}]`，日志升到 `logger.error`；证据面一次扫描失败
  时三条 check 都记，任务清单读不出时默认口径每一项都记。关闭态（policy 未启用）与显式
  `checks=`（`check_story_complete` 老硬门）**零行为改变**：前者不求值、后者照旧抛异常。
  人类仍是唯一出口：`can_override=true` + `override_gate(reason=...)` 留痕。新增
  `gate.policy_snapshot()` 作为 doctor 的只读判据（bash 不另抄 SQL），doctor 增加
  `F4 门禁策略` 一行。
- **Consequences**：门禁自身不可信时不再假绿，代价是**门禁故障会全线拦下**（有意为之，
  排障入口是 doctor 的 F3/F4 与 `snapshot.errors[].error_type`）；不提供任何自动降级
  （「连续失败 N 次就放行」这类自适应正是最容易被利用的缺口）。
- **Related**：[门禁 fail-closed 设计](../design/release-gate.md)、[门禁契约](../contracts/release-gate.md)、
  `src/shepherd/flow/gate.py`、`scripts/install.sh`（doctor F4）
