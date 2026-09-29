---
name: create-agent-flow
description: >-
  从零创建 Shepherd 智能体（新 agent）的流程：Profile 骨架 → soul 人格 → 飞书 Bot → 团队注册 → 启动验证。
  Create a new Shepherd agent profile from scratch: skeleton → soul → Feishu bot → team registration → launch.
  当用户说「创建/新建一个智能体/agent/羊/子代理」或需要 Shepherd 新 profile 时触发。
shepherd_category: process
process_contract:
  generates_flow:
    template: create-agent-flow
    version: "1.0.0"
  auto_story: true
  triggers:
    - id: main
      patterns:
        # ⚠️ 短语边界（R1）：`[^，。！？、；：,.!?;:（）\n]{0,16}` = **不跨分句/标点**。
        # 原先是无界 `.*` ⇒ 只要同一句里「新建/创建」与「智能体」共存就命中（不论相隔多远、
        # 不论是否同一宾语）——「牧羊人智能体框架」是本团队高频专名，与「新建」同句几乎必然 ⇒
        # 结构性误伤。另配 sibling 白名单文件 `proper-nouns.txt`（专名整体遮蔽，见同目录）。
        - '创建[^，。！？、；：,.!?;:（）\n]{0,16}(?:智能体|agent|羊|子代理)'
        - '新建[^，。！？、；：,.!?;:（）\n]{0,16}(?:智能体|agent|羊|子代理)'
        - '创建[^，。！？、；：,.!?;:（）\n]{0,16}新[^，。！？、；：,.!?;:（）\n]{0,16}(?:智能体|agent|羊)'
        - '需要[^，。！？、；：,.!?;:（）\n]{0,16}新[^，。！？、；：,.!?;:（）\n]{0,16}profile'
        - 'create[^，。！？、；：,.!?;:（）\n]{0,16}new[^，。！？、；：,.!?;:（）\n]{0,16}(?:agent|profile|bot)'
        - 'create[^，。！？、；：,.!?;:（）\n]{0,16}(?:agent|sub-?agent|sheep)'
        - 'new[^，。！？、；：,.!?;:（）\n]{0,16}agent'
      priority: 17
      domains: [agent]
  steps_embed_mode: html_comment
  estimated_duration: "30-90 min"
  tools_required:
    - terminal
    - process
    - write_file
    - read_file
    - lark-cli-guide
    - kanban-protocol
  min_steps: 6
  edit_permission: reviewed
compatibility: "Requires shepherd CLI (profile create/validate/list) + lark-cli + kanban; assumes ~/.shepherd base"
---

# Create Agent Flow · 从零创建 Shepherd 智能体

> 用户说「创建/新建一个智能体 / 新羊 / agent / 子代理」时触发。6 个阶段，每阶段有检查点，跳过 = 违规。

## 核心理念 · Core principle

> **先骨架、后人魂、再上线**——Profile 是壳，soul 是魂，飞书 Bot 是嘴，注册是身份证。任何一步缺失都是半成品 agent。

## 前置条件 · Prerequisites
- 已确认新 agent 的：职责领域、中文名/Emoji（大名按 agent-naming 规范）、是否需要飞书对话
- 拥有 Shepherd CLI 访问权（`~/.local/bin/shepherd`）
- 若是给已有「职位」取名或改名 → 先走 agent-naming 再回来
- 若是迁移已有 agent（Hermes 等）→ 不要用本 flow，用 **migrate-agent-flow**

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 需求对齐 · 定身份
- **动作**：向用户/调度者确认新 agent 的三要素：① 领域与职责边界（一句话能说清）② 中文名 + Emoji（参考 agent-naming 四把尺子）③ Profile ID（小写字母/数字/连字符，如 `agent-a`）
- **输入**：用户的一句话需求
- **输出**：`{id, name, icon, description}` 四元组 + 领域关键词列表
- **检查点**：ID 通过 `^[a-z][a-z0-9-]*$` 校验、领域描述具体到可判断「找我/不找我」边界。 ✅
- **异常**：
  - 领域模糊 → 回到用户澄清，不猜
  - ID 冲突（`shepherd profile list` 已存在）→ 换名或确认是迁移场景

### Step 2: 建 Profile 骨架 · CLI 脚手架
- **动作**：执行 `shepherd profile create <id> --name "<显示名>" --icon "<emoji>" --description "<一句话>" --model <model> --gateway-mode standalone`；确认 `~/.shepherd/profiles/<id>/` 生成 `profile.yaml`
- **输入**：Step 1 四元组
- **输出**：profile 骨架目录（profile.yaml 基于 defaults.yaml 合并）
- **检查点**：`shepherd profile list` 能看到新 profile、目录已存在、profile.yaml 可读。 ✅
- **异常**：
  - 「Profile directory already exists」→ 是迁移/重建场景，转 migrate-agent-flow
  - defaults 缺失 → 检查 `~/.shepherd/defaults.yaml` 存在性

### Step 3: 写灵魂 · soul.md 人格
- **动作**：按 agent 职责写 `soul.md`（纯 Markdown，无 YAML frontmatter）。必备节：身份（中文名+Emoji+一句话定位）、职责领域、工作流（如果参与团队）、性格、输出格式铁律、团队协作规则（引用团队通讯录技能，如 `team-directory`）
- **输入**：Step 1 领域关键词 + 团队协作约定（看板规则、汇报对象）
- **输出**：`soul.md`（参考既有成熟 agent 的 88-100 行完整版结构：身份/职责/协作/边界齐全）
- **检查点**：soul.md 含身份/职责/协作三要素、无内部凭据、可被人格化阅读。 ✅
- **异常**：
  - 是纯工具型无 persona → 简版 soul（≥20 行说明边界即可）
  - 不确定协作规则 → 查 team-directory / team-operating-model

### Step 4: 配嘴 · 飞书 Bot 接入
- **动作**：① 新建飞书自建应用并拿 `cli_xxx` App ID/Secret，或复用既有 App（**仅切换窗口可用，勿双连**）② 写 `profile.env`（`<ID>_FEISHU_APP_ID` / `<ID>_FEISHU_APP_SECRET`）③ profile.yaml 的 `deployment.feishu.app_id_env/app_secret_env` 指向 env 变量名 ④ 确认 home_channel（群/用户 open_id）
- **输入**：飞书开发者后台的应用凭据 + 目标会话 ID
- **输出**：profile.env（权限 600）+ profile.yaml deployment 段完整 + `feishu-creds-<id>.json`
- **检查点**：`grep FEISHU_APP_ID profile.env` 有值、app_id_env 与变量名一致、与任何运行中 gateway 不冲突。 ✅
- **异常**：
  - 无飞书 Bot → 可先用无平台模式起步（deployment.platforms 留空），后续补
  - App 复用冲突 → 等旧 gateway 停后再起新

### Step 5: 团队注册 · 入伙
- **动作**：① 更新通讯录 `team-directory`（新羊条目：Profile/App/领域/找我时机/通信方式）② 通知调度者（看板或消息）③ 按需更新 Wiki 成员档案/协作网络
- **输入**：Step 1 四元组 + Step 4 App ID
- **输出**：通讯录含新羊条目；调度者知晓
- **检查点**：`skill(action="view", name="team-directory")` 能看到新条目。 ✅
- **异常**：
  - 通讯录维护者另有其人 → 提交注册请求而非直接改

### Step 6: 启动验证 · 上线
- **动作**：① 建 systemd user service（参照仓库内已有 shepherd gateway 服务模板：SHEPHERD_PROFILE + profile.env + startup_notify）② `systemctl --user start shepherd-<id>-gateway.service` + enable ③ journal 验证 Feishu WS connected、startup_notify exit 0、无 error ④ 请用户在飞书对话实测回复
- **输入**：profile 目录 + systemd 模板路径
- **输出**：运行中的 gateway（active/enabled）+ 用户实测通过
- **检查点**：服务 active、WS connected、用户确认可对话。 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls
- ID 规则：必须小写字母开头，仅小写/数字/连字符——`shepherd profile create` 会拒绝大写/下划线
- soul.md 无 frontmatter——与技能 SKILL.md 不同，别套错
- profile.env 权限必须 600（含密钥），勿提交进 git
- 复用 App 时新旧 gateway 不能同连——先停旧再起新
- 起服务前先 `shepherd profile validate <id>` 确认配置合法

## 改进历史 · Changelog
- v1.0.0: 初始版本（2026-09-07，拆分自 agent-migration-to-shepherd；参考 Hermes profile-agent v1.12 方法论 + 真实迁移经验）
