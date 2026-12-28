# ADR-A069: 循环出口带上类型 —— 只有 `completed` 才是完成，预算与中断走信封

- **ID**：ADR-A069
- **Date**：2026-12-10
- **Status**：accepted
- **Context**：轮次预算耗尽或用户 `/stop` 时，主循环把「最后一轮的中间叙述」当字符串交回，投递层无从判断这是结论还是残句，于是既把它当最终回复、又补了一个 ✅——用户看到「✅ 正在继续处理…」，活没干完却以为干完了（GitHub #17：一次 run 烧掉 160 次工具调用后撞墙）。同一处还有归因错误：预算耗尽被说成「模型返回空内容」，用户据此做的下一步（重发同一条消息）也是错的。另有一个并发陷阱：网页通道同进程跑多个 run，模块级 `last_exit_reason()` 会被后完成的那次覆盖，信封可能盖到别人的回复上。
- **Decision**：主循环返回结构化 `RunOutcome`（正文 + `exit_reason` + `tool_counts` + `remaining`），投递层按 `exit_reason` 分流：只有 `completed` 加 ✅，`max_turns_exhausted` / `interrupted` / `empty_content` / `tool_loop_repeated` 走 ⏸/⏹ 或病因文案。配套三件事：轮次默认抬到 **120**（校验硬上限 200）、新增 `runtime.closeout_turns`（默认 1，最后 N 轮**省略 `tools` 字段**逼模型说话）、空回复收敛到单一真源 `empty_reply_text()`（删除重复的 `commands.empty_response`）。真实路径只读返回值或 `ContextVar`，模块级全局量仅作旧签名兼容通道。
- **Consequences**：假回执消失；异常出口交回的是**可解释的进度**（含工具事实与续跑提示）。代价：出口枚举成为契约，新增收手方式必须同时在投递层定义行为（否则会退化成「未知出口」）；`closeout_turns` 与 `max_turns` 的关系需要校验（`reserve >= max_turns` 等于整轮不给工具，属配置错误）；预算抬高后单 run 成本上限相应变大，靠 70% 可观测提示 + audit 兜住。
- **Related**：[核心循环](../design/core-loop.md) §十一、`src/shepherd/core/loop.py`、`src/shepherd/gateway/core.py`
