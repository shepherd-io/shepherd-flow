---
name: migrate-agent-flow
description: >-
  把已有智能体（Hermes/其他框架）完整迁移到 Shepherd 的流程：资产盘点 → profile 就绪 → 切换 → 收尾。
  Migrate an existing agent (Hermes/other framework) into Shepherd as a full migration: inventory → profile → cutover → wrap-up.
  当用户说「迁移/搬家/切换 agent 到牧羊人/Shepherd」或旧 agent 需迁入且 profile 已存在时触发。
shepherd_category: process
process_contract:
  generates_flow:
    template: migrate-agent-flow
    version: "1.0.0"
  auto_story: true
  triggers:
    - id: main
      patterns:
        - '迁移.*(?:到|至)?.*(?:牧羊人|shepherd|Shepherd)'
        - '搬家.*(?:到)?.*(?:牧羊人|shepherd|Shepherd)'
        - '切换.*(?:到)?.*(?:牧羊人|shepherd|Shepherd)'
        - '迁入.*(?:牧羊人|shepherd|Shepherd)'
        - '迁移.*(?:agent|智能体)'
      priority: 18
      domains: [agent]
  steps_embed_mode: html_comment
  estimated_duration: "1-4 hours (per agent)"
  tools_required:
    - terminal
    - process
    - write_file
    - read_file
    - lark-cli-guide
  min_steps: 5
  edit_permission: reviewed
compatibility: "Requires shepherd CLI + systemd user services + access to source framework data dirs"
---

# Migrate Agent Flow · 迁移智能体到 Shepherd

> 用户说「迁移/搬家/切换 XX 到牧羊人」时触发。前置：目标 agent 的 Shepherd profile **已创建**（若没有，先走 create-agent-flow 的 Step 2）。5 个阶段，每阶段有检查点，跳过 = 违规。

## 核心理念 · Core principle

> **调度者最后切、逐只验证、disable --now**——迁移不是复制文件，是安全交接：资产不丢、cron 不断、调度不断、用户实测才叫完成。

## 前置条件 · Prerequisites
- 新 agent 的 Shepherd profile 已建好（profile.yaml/profile.env/soul.md 就绪）——未建则先跑 create-agent-flow Step 1-3
- 已明确迁移类型：**完全迁移**（旧 gateway 关停，本文档）或**影子双跑**（跳过切换段）
- App 复用场景：新旧 gateway **绝不能同连**——先停旧再起新
- 原宿主若是调度者：必须确认 dispatcher/cron 已交接后才关停

<!-- PROCESS_STEPS_BEGIN -->
### Step 1: 资产盘点 · Inventory
- **动作**：清点源 agent 全部资产：① persona（SOUL.md/MEMORY.md——记忆是最高价值）② 自研技能（区分平台技能）③ 工作文档（.md 散件）④ cron jobs + scripts（注意脚本内绝对路径依赖）⑤ 凭据 .env ⑥ 配置（toolsets 禁用项/压缩参数）
- **输入**：源框架 profile 目录路径
- **输出**：资产清单（哪些迁/哪些停/哪些归档），备份目录已建（md5 验证）
- **检查点**：清单覆盖 persona/记忆/技能/文档/cron/凭据/配置 7 类。 ✅
- **异常**：
  - memories 目录看似空（只有 .lock）→ 身份可能在 SOUL.md，别漏
  - 平台技能（lark-* 等）→ 不复制，用 Shepherd 等价技能替代

### Step 2: 资产迁移 · 灌入新家
- **动作**：① persona/记忆 → soul.md + memory.db（curator 格式，逐段保留 MEMORY.md）② 自研技能 → profile skills/ ③ 工作文档 → Obsidian/知识库归档 ④ cron 逐个注册到接班人 profile（若原宿主是调度者）⑤ .env 凭据 → profile.env（权限 600）
- **输入**：Step 1 清单 + 目标 profile 目录
- **输出**：新 profile 资产齐全；`shepherd profile validate <id>` 通过
- **检查点**：记忆条数/技能数/文档数与清单一致；validate 0 error。 ✅
- **异常**：
  - cron 脚本含源框架 HOME 路径 → 改绝对路径
  - 过时 job（脚本已删/架构已换）→ 停用并写明理由，不盲迁

### Step 3: 调度交接 · 基础设施（调度者必做）
- **动作**：① 派单通道核对：接班人的牧笛（Flute）endpoint / 凭据就绪——任务派发走 **Story → Task → 牧笛**，框架无看板 dispatcher（**先不重启**，防双跑）② 原宿主同名 cron 全部 pause ③ watchdog SUB_AGENTS 更新：原宿主条目 → 新 Shepherd profile（engine=shepherd）
- **输入**：接班人 profile + 原宿主 cron/jobs + watchdog 脚本
- **输出**：接班人持有全部基础设施；原宿主 job 全 pause
- **检查点**：迁移 cron 已实测跑通；无同名双跑 job。 ✅
- **异常**：
  - 接班人=自己（无独立 gateway）→ 通知调度者改派，不硬接

### Step 4: 切换 · 逐只 Cutover
- **动作**：① **先重启接班人 gateway** → 确认日志 `WS connected` / 牧笛 stream 就绪（若刚做完 Step 3）② 起新服务 `systemctl --user start shepherd-<id>-gateway.service` ③ 停旧服务 `systemctl --user disable --now <old>-gateway.service`（防 Restart=always 复活）④ journal 验证：WS connected / flute stream / 无 error
- **输入**：systemd 服务模板（仓库内已有 shepherd gateway 服务模板）+ 新旧服务名
- **输出**：新 gateway active/enabled、旧 gateway disabled/dead
- **检查点**：新 WS connected、旧 is-enabled=disabled 且无残留进程。 ✅
- **异常**：
  - 旧服务停后 systemd 显示 `failed`（SIGTERM exit-code=1）→ 正常残留，disabled+无进程即可
  - 多只 agent → **从简到繁逐只做**，每只等用户实测 OK 才下一只

### Step 5: 用户验证 + 收尾 · Verify & Wrap
- **动作**：① 请用户在飞书原对话发消息，实测新身份能回复 ② 调度者场景：用牧笛向新身份发一条 task / query，确认派单与回执双向可通 ③ 更新通讯录/Wiki/取名日志（新身份大名）④ 更新 watchdog SUB_AGENTS 最后核对 ⑤ 记录切换时间线
- **输入**：Step 4 结果
- **输出**：验收确认（用户实测 OK）+ 收尾清单全勾
- **检查点**：用户确认可对话；无旧服务残留；文档/通讯录一致。 ✅
- **完成** ✅
<!-- PROCESS_STEPS_END -->

## 常见陷阱 · Common pitfalls
- 停旧必须 `disable --now`——只 `stop` 会被 Restart=always 拉回
- 调度者最后切；关停前必须确认 dispatcher 已交接生效
- App 复用 = 先停旧再起新；验证 App 唯一占用（journal 确认 WS connected）
- 低流量 agent 迁移期易触发「30min 无消息」误报——watchdog 判据应为 WS state 而非消息活动
- 记忆是最贵资产：先备份（md5）再动 MEMORY.md

## 改进历史 · Changelog
- v1.0.0: 由 agent-migration-to-shepherd 技能拆分重构为 flow 格式（2026-09-07）；删除「从零创建」部分（移至 create-agent-flow），保留迁移方法论并流程化
