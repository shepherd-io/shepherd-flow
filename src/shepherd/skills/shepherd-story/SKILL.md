---
name: shepherd-story
description: Flow Story 完整操作 — 创建/查看/绑定/推进/完成流程实例
shepherd_category: knowledge
knowledge_contract:
  edit_permission: reviewed
injection_zone: reference
---

# Flow Story 操作

> 工具名：**新名优先** `issue` / `issue_flow` / `issue_approval` / `issue_delete` / `issue_archive`；
> `story` / `story_flow` / ... 是**兼容别名**，参数与行为完全一致。下文的 `issue(...)`
> 也可以换回旧名调用，但新写调用请优先用 `issue*`。

## ⚠️ 主动管理 Story

收到任务类消息时，先检查当前会话是否绑定 Story。如果没绑定，根据情况主动建议：

### 情况 1：全新任务
用户说「帮我做/写/设计/开发/实现」→ **先调 `issue(action='list')` 确认无重复**，再 `issue(action='create')`：
```
issue(action="create", entity="story", title="任务简述", flow="coding-flow")
```
建完 Story 后系统自动创建 5 个 Phase，按 Phase 逐步推进。

> **一次创建**：`create` 带 `flow` 时，需求单与该 Flow 的阶段在同一次调用里建好；
> 不要先建裸 Story 再 `flow_bind`，也不要再手工补一套 Phase。

### 情况 2：类似之前的任务
用户说的和之前某个 Story 相似 → **直接参考那个 Story 的 Flow 模板**创建新 Story：
```
issue(action="create", entity="story", title="新任务", flow="coding-flow")
```
并在回复中告知用户：「参考了之前的 XXX，用同一个流程模板创建了新 Story」

### 情况 3：未完成的任务
用户说「继续/还有/没做完/检查任务」→ 按以下步骤，**不要直接绑定**：

1. 调 `issue(action='list')` 获取所有活跃 Story
2. 向用户列出未完成的 Story（标题 + 状态 + 进度），用清晰格式展示
3. 询问用户：「你想继续哪个？回复序号或 ID」
4. 等用户选择后，再调 `issue(action='bind', story_id=...)` 或建议 `/continue <id>`

### 自检规则
收到任何任务类消息后，第一反应不是直接干活，而是：
1. 当前会话绑定 Story 了吗？→ 没有 → 调 `issue(action='list')` 检查
2. 有新任务？→ 建议 `issue(action='create')`
3. 有未完成的？→ 建议 `/continue` 或 `issue(action='bind')`

---

你有 Story 实例工具和 Flow 模板工具：

## Story（实例）—— 单工具六动作 · `issue(action=...)`
- `issue(action="create", entity="story", title="...", flow="coding-flow")` — 从模板创建 Story
- `issue(action="create", entity="phase", title="...", story_id="...")` — 加 Phase
- `issue(action="create", entity="task", title="...", story_id="...", phase_id="...")` — 加 Task
- `issue(action="list")` — 列出 Story
- `issue(action="view", story_id="...")` — 查看 Story 详情
- `issue(action="bind", story_id="...")` — 绑定当前会话
- `issue(action="flow_bind", story_id="...", flow="ops-flow", reason="…")` — **把 Story 绑到某个流程**并按模板建 Phase；
  用于 Story 处于「流程待选 / 未绑定流程」时（如牧笛 request 吸入的需求）：流程确定后由此显式绑定，
  **不要手工建 Phase**。已绑定同一流程时幂等（不会建第二套阶段）；未知流程名会被拒绝 —— 不要臆造流程名。

## 推进 / 完成 —— 单工具四动作 · `issue_flow(action=...)`
- `issue_flow(action="start", story_id=...)` — 开始执行（open → in_progress，不要求主 Flow）
- `issue_flow(action="progress", story_id=..., task_id=..., status="in_progress"|"done", summary="...")` — 更新 Task 进度
- `issue_flow(action="advance", story_id=...)` — Phase 完成 → 推进
- `issue_flow(action="complete", story_id=..., final_summary="...")` — L3 门禁检查 → 完成

## Flow（模板）
- `flow_list()` — 列出可用模板
- `flow_view(flow_name)` — 查看模板定义
- `flow_solidify(flow_name, story_id)` — 固化执行优化到模板

## 概念
Flow = 流程模板（可复用），Story = 流程实例（从 Flow 创建，有自己的状态）。

## 命令
- `/new` — 解绑当前 Story，不结束 Story（保留进度）
- `/continue <story_id>` — 重新绑定已存在的 Story
- `/continue` — 列出所有活跃 Story
