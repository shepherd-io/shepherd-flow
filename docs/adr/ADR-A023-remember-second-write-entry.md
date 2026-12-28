# ADR-A023: 给「Agent 自我记忆」开第二条写入入口 —— 新增 `remember`，闸门仍是唯一提取入口

- **ID**：ADR-A023
- **Date**：2026-10-06
- **Status**：accepted
- **Context**：框架有一条明文不变量 —— 记忆的写入入口只有一个（闸门）。但闸门是**被动提取器**：它从会话里抽事实，产出默认落在**短期记忆**，要靠反复被验证才晋升；单实例凭自己判断得出的结论，既不能即时落库，也不保证能晋升。另外两条现成路径都不是给主 Agent 用的：审查用的 `memory` 工具按审查场景写死归属与来源；`write_signal` 的语义是**广播**（写给别的 Agent 感知，进共享可见范围），不是「记给自己」。后果是：Agent 的私有经验要么混进共享层污染可见范围，要么下一轮就丢。备选方案：(a) 扩 `write_signal`，加一个「写给自己」的模式 —— 已否决：一个工具的语义同时承担「广播」与「私有」两种可见范围，调用方读描述分不出来，且共享层的容量与去重规则会被顺手继承；(b) 参数化审查用的 `memory` 工具、推到主 Agent —— 已否决：把审查场景的硬编码（`scope` / `category` / `source` / 置信度）逐个变成参数，等于让一个审查工具长成通用写入器，且它仍缺「归属不可指定」这条约束；(c) 新增独立工具 `remember`，把归属锁在运行时、把可见范围钉死在自有层（本次采用）。
- **Decision**：新增 `remember(action, predicate, content, confidence)`，落库契约固定为 `scope='agent'` / `user_id=NULL` / `agent_profile=<调用者>` / `source='agent'` / `tier='long_term'` / 锁衰减 / `is_shared=0`。**归属由网关装配时注入，不存在于模型的输入 schema** —— 越权成为「无法表达」而非「运行时拒绝」。同一 `predicate` 二次写入按「归档旧条 + 写新条」处理（保留历史，且失败时旧条仍在），`predicate` 因此是接口契约的一部分。写入通道自带**按 Agent 计数的硬容量闸**：触顶**拒写**并把现有条目交回调用方，另配 `forget` 动作 —— 不做「按置信度替它挤掉一条」。后端注入统一采用**回调范式**（构造时传 `backend_getter`），并据此把 `write_signal` 从模块级全局迁到同一范式。新来源取值 `agent`（3）/ `inbound`（2）同步登记进 `SOURCE_RANK`。
- **Consequences**：闸门「唯一提取入口」的表述需要精确化 —— 它仍是**从会话提取**的唯一入口；本决策新增的是**显式声明**这条入口，且只通向自有层（`is_shared=0`），不触及共享层与跨 Agent 去重。代价有三处必须同步，否则新通道会静默失效：容量口径（按 Agent 计数，不复用按用户计数的软保护）、冲突仲裁（新来源未登记会取默认 0，被当作最不可靠且不报错）、注入可见性（上限与截断信号 —— 静默截断会让模型以为「没记住」而重复写入）。**已知限制**：注入上限与容量上限是经验值，需依实际数据校准；自有记忆块按实例过滤、不区分对话用户（用户级经验仍走闸门）。
- **Related**：[记忆写入通道](../design/memory-write-channel.md)、[会话、上下文与记忆](../design/session-and-memory.md)、[工具系统](../design/tool-system.md)、`src/shepherd/tools/remember.py`、`src/shepherd/context/injector.py`、`src/shepherd/learning/conflict_detector.py`
