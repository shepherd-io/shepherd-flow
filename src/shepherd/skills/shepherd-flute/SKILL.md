---
name: shepherd-flute
description: 牧笛跨智能体通信 — 向其他智能体发送消息、上报问题、分配任务（统一使用 send_message 工具）
shepherd_category: knowledge
knowledge_contract:
  edit_permission: reviewed
injection_zone: reference
---

# 牧笛 · Flute — 跨智能体通信

牧笛是牧羊人框架内置的智能体通信工具。通过 `send_message` 统一工具（`flute:` 前缀）向其他智能体发送消息。

## 统一工具

所有消息发送统一使用 `send_message`：

- 发给 Flute Agent：`send_message(target="flute:agent-b", message="...", flute_type="task")`
- 发给飞书群：`send_message(target="feishu:oc_xxx", message="...")`
- 查在线状态：`list_flute_agents()` / `list_flute_agents(name="agent-b")`

## 消息类型（A2A v4.1 状态机，7 种）

- `chat` — 闲聊/FYI，不参与状态机（默认）
- `task` — 分配任务，开启协作（需要 story_id）
- `feedback` — 有疑问，请求对方回复（上限 3 次）
- `reply` — 明确回答 feedback
- `done` — 任务完成交付，对话关闭
- `query` — 一次性咨询（无 story_id）
- `answer` — 回答 query，回复后关闭

**状态机约束**：

- 新对话 + story_id → task ｜ 新对话 − story_id → query/chat
- task → feedback/done ｜ feedback → reply ｜ reply → done/feedback(≤3)
- query → answer ｜ answer/done → 不可回复 ｜ chat → 不触发校验

**必须指定 `flute_type`。不填默认 `chat`，对方不会回复。**

## 查找 Agent

```
list_flute_agents()                    → 列出所有人（含在线状态）
list_flute_agents(name="agent-b")       → 查找特定 Agent
```

## 发送示例

```
send_message(target="flute:agent-b", message="发现 story_view bug", flute_type="task", story_id="story-xxx")
send_message(target="flute:agent-a", message="请帮忙加 search_files 工具", flute_type="task", story_id="story-xxx")
send_message(target="flute:agent-b", message="已修，commit abc", flute_type="done", story_id="story-xxx")
send_message(target="flute:agent-b", message="这个字段的语义是什么？", flute_type="feedback")
send_message(target="flute:agent-a", message="这个接口怎么用？", flute_type="query")
```

## 注意

- 频道（general/bug-reports/task-queue）已关闭，只用点对点
- 其他框架的 Agent 可通过 `flute:` 前缀通信
- `send_message` 是统一工具，不用记 `send_flute` 等专用工具名
