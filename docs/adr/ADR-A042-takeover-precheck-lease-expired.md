# ADR-A042: 接管前置检查 —— 租约过期 ≠ 旧进程已停

- **ID**：ADR-A042
- **Date**：2026-11-26
- **Status**：accepted
- **Context**：改派（`reassign`）此前的做法是「过期 ⇒ 直接换人 + 新 fence」。fence
  只保护**权威状态**，保护不了**工作区**：旧进程可能仍在同一份代码目录里改文件，
  于是冲突以「莫名其妙的冲突文件 / 半截提交」出现在下一个人手里。需求原话是
  「契约过期不代表进程或代码工作区已停止」。备选：① 服务端杀进程 / 删工作区
  （**否决**：跨机、跨运行时，能力上不成立，写进代码就是假承诺）；② 只认
  `stop-confirm`（**否决**：执行者崩溃时永远不会回报，任务永久卡死 —— 这正是接管要
  解决的场景）；③ 把「旧 run 还活着」并进 `already_claimed`（**否决**：客户端的下一步
  动作不同 —— release vs stop-confirm/等待，合并会教错客户端）。
- **Decision**：`reassign` 增加一道**接管前置检查**：旧 run 未进终止态
  （`stopped`/`orphaned`/`expired`）且最近心跳距服务端 `now` 不到静默窗口 ⇒ `409
  takeover_unconfirmed`（新错误码，`details` 带 `run_id`/`silent_for_ms`/
  `silence_window_ms`/`hint`）；静默超窗 ⇒ 放行并在 `task.reassigned` 的 payload
  记 `takeover_silent_for_ms`（弱证据的唯一留痕）；已 `stop-confirm` ⇒ 直接放行。
  窗口默认 300000ms，env `SHEPHERD_TAKEOVER_SILENCE_MS` 可覆盖（0 合法：紧急接管）。
  同批给 `runs` 加 `workspace_id`（执行侧自报，迁移 032 + `ensure_schema`），改派
  响应回 `previous_workspace_id` —— 平台只传坐标，不分配、不清理工作区。
- **Consequences**：接管多了一次「等到有证据」的延迟，崩溃场景下最长 5 分钟；换来的是
  「不会在有人还在干活时把任务交给另一个人」。`takeover_unconfirmed` 与
  `already_claimed` 是两个码、两个动作 —— 客户端必须按 code 分支。弱证据下的接管
  仍可能撞车（静默不等于死亡），所以下游必须显式标记，不能当成干净交接。没有 run、
  run 已结束、run 已 stop-confirm 的路径行为**一字不变**。
- **Related**：[design/takeover.md](../design/takeover.md)、
  [design/api-and-state-integrity.md](../design/api-and-state-integrity.md) §7.3、
  [接入指南 · 改派与接管](../api/接入指南.md)、[API 契约](../contracts/api-v1.yaml)、
  `src/shepherd/flow/commands.py`、`src/shepherd/flow/db.py`、
  `src/shepherd/migrations/032_run_workspace_id.sql`
