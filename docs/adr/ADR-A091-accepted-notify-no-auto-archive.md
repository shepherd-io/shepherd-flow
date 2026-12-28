# ADR-A091: 验收通过只发完成提示，不自动归档（`done ≠ archived`）（#310）

- **ID**：ADR-A091
- **Date**：2026-12-23
- **Status**：accepted（落地 [工作项状态与角色](../design/work-item-status-and-roles.md) §3.1 / §3.4、`src/shepherd/gateway/story_card.py`、`src/shepherd/tools/issue_flow.py`、`src/shepherd/gateway/run_feishu.py`、`tests/test_story_completion_notice.py`）
- **Context**：0.5.0 第 1 步（#310）。当时两处口径相反：`story_card.completed_form()` 写好了却没有生产调用者（`_send_story_advance_notify()` 对 `kind="completed"` 直接 return，2026-12-02 裁定验收授权卡是唯一弹卡入口）；而 `work-item-status-and-roles.md` §3.1 仍写 `done` / `closed` 进入终态自动归档与 `archive_on_enter`。备选：(1) `confirm_done()` 直接自动归档并解绑 —— 否决：刚完成的事项从默认视图消失、焦点被解除，用户没有明确同意，出错成本是「找不到 / 误以为已关闭」；(2) 再弹一张审批 / 验收授权卡 —— 否决：同一决策两张卡，且验收授权卡已是唯一弹卡入口；(3) `done` 保持独立（不写 `archived_at`），验收通过后发一条**非审批**的完成提示，归档仍由人类显式 `story_archive`。
- **Decision**：`done ≠ archived`。`issues.archived_at` 只有显式归档（`story_archive` / 人类提前收口）才写；`AUTO_ARCHIVE_STATUSES` 只表示「对该状态显式归档时免人类二次授权」（当前仅 `done`），**不表示进入状态即归档**；`lifecycle_states.archive_on_enter` 不引入代码。验收通过真正把 Issue 推进到 `done` 时，Gateway 在验收卡所在会话发一条一次的完成提示（`story_card.completed_form`：验收通过 + 下一步归档，去重键 `done`）；卡片发送失败回落框架事件文本（`story.completed_notice`）。该通知不打开 approval、不要求归档授权、不改 2026-12-02 的「验收授权卡是唯一弹卡入口」（那是授权动作，这是结果通知）；`kind="completed"` 的旧语义（`resolved` 交付完成）保持不变。
- **Consequences**：Issue 进入 `done` 后仍是可见的活跃工作项，需要人类显式归档才从默认列表消失；重复确认（幂等重放，`changed=false`）与打回（`reopen`）不发完成提示；solo/team 归档、解绑与 `archive_issue()` 门禁行为不变；文档 §3.1 的 `archive_on_enter` 描述随本卡纠偏。
- **Related**：[工作项状态与角色](../design/work-item-status-and-roles.md)、ADR 2026-12-01「完成确认只有一个写入者；归档只收纳、提前归档要人类授权」、`src/shepherd/gateway/story_card.py`、`src/shepherd/tools/issue_flow.py`、`src/shepherd/gateway/run_feishu.py`
