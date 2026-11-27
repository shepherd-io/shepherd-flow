# 术语表（唯一真源）

本文件定义对外/对内统一使用的名词。**代码、契约、文档、CLI 输出必须以此为准**；
同义词只允许出现在「旧名 → 新名」映射里。

## 一句话模型

> **Issue（工作项）** 是容器，`type` 决定它是需求还是缺陷；**Task（任务）** 是执行单元，
> 承载领取、交付、验收；**Phase（阶段）** 只是任务的排序分组。

## 层级

```text
Project（项目）
└── Issue（工作项，type = story | bug）
    ├── Phase（阶段，可 0..n；bug 默认 1 个）
    │   └── Task（任务，至少 1 个）
    │       ├── Claim（领取 / 租约）
    │       ├── Delivery（交付）
    │       └── Acceptance（验收）
    └── parent_issue_id（可选，bug → 所属需求）
```

## 核心名词

- **Issue（工作项）** —— 泛称容器。不暗示是需求还是缺陷。
  - 对外路径：`/v1/issues`；字段：`issue_id`、`issue_key`
  - 禁止把它叫 Ticket / Card / Case
- **Issue type（工作项类型）** —— `story` | `bug`
  - `story`（需求）：新增或变更的能力
  - `bug`（缺陷）：已有需求没做好的部分
  - 预留但不实现：`chore`（杂务）、`spike`（调研）
- **Task（任务）** —— 执行单元，**不是 Issue 类型**
  - 有独立的领取、交付、验收；一个 Issue 至少一个 Task
  - 不等同于 Jira 的 Task 类型（那是 backlog 项）
- **Phase（阶段）** —— 任务的排序与分组，**不是状态**
- **Project（项目）** —— 授权与可见性边界；Issue 必须属于一个项目
- **Owner（所有者）** —— 派发权与验收独立性判据；**不等于 Assignee**
- **Delivery（交付）** —— 一次不可变的交付快照（artifacts / env / commands + 摘要）
- **Acceptance（验收）** —— 对某一个 Delivery 的一次判定（pass / reject / undecidable）
- **Claim / Lease / Fence（领取 / 租约 / 栅栏）** —— 执行权与防并发
- **Gate（门禁）** —— 发布前的阻断检查

## 编号

- 内部主键：`issue-xxxxxxxx`（稳定，永不变）
- 对外编号：`<项目 KEY>-<序号>`，如 `PAY-12`
  - KEY 由项目名机械派生（冲突加数字后缀），可由项目显式指定
  - 序号**按项目递增、永不复用**
  - 未绑定项目的历史行：`issue_key` 为空，读面回落到内部 id

## 旧名 → 新名

- Story（作为容器）→ **Issue**
- `story_id` → `issue_id`（响应里保留 `story_id` 一版，deprecated）
- `kind` → `type`
- `requirement`（type 值）→ `story`
- `/v1/stories` → `/v1/issues`（旧路径保留一版，deprecated）

## 禁用词

- **Ticket** —— 客服工单语义，研发流程不用
- **Card** —— 看板工具语义
- **Case** —— CRM 语义
- **Requirement（作为容器）** —— 瀑布语义，且与 Story 重叠
- **Story（作为容器）** —— 只保留为 type 值

## 行业对标

- **Jira**：泛称 Issue；类型 Epic / Story / Task / Sub-task / Bug；Story 下挂 Sub-task
- **GitHub**：泛称 Issue；Issue Types + sub-issues
- **GitLab**：泛称 Issue；另有 Epic / Task / Incident
- **Azure DevOps**：泛称 Work Item；类型 Epic / Feature / User Story / Bug / Task
- **Linear**：泛称 Issue；支持 parent / sub-issue，项目为 Project

共同点：**泛称与类型分离**；层级不超过三层。我们取 Issue 作为泛称：
路径短、生态一致；`Work Item` 只作为文档解释性同义词，不进标识符。
