---
name: ops-check-windows-checklist
description: >-
  Windows 环境运维检查清单。使用场景：系统巡检、服务/端口/磁盘/内存核查、
  事件日志异常定位。配合 ops-flow 骨架使用（同一骨架的 Linux 清单见
  ops-check-linux-checklist）。
  Use when running an ops check on a Windows host — services, ports, disk,
  memory, event log. Checklist for the ops-flow skeleton on Windows.
shepherd_category: capability
capability_contract:
  domain: ops
  injection_mode: on_demand
  requires_tools:
    - terminal
    - read_file
    - search_files
# 环境画像（可选字段）：声明本清单**只在**该环境下适用；未声明的清单 = 通用清单。
host_profile: windows
# 归属业务线：清单归属已升级为业务线（设计 §七）；companion_flow 保留为兼容读取。
owner_business_line: ops-check
companion_flow: ops-flow
compatibility: "Windows checklist of ops-check; requires terminal + read_file + search_files"
---

# Ops Check · Windows · 运维检查清单（Windows）

> **配合 ops-flow 使用**：骨架步骤（准备 → 执行 → 汇报）见 `ops-flow`，
> 本清单只提供 **Windows 专属要点**，每段与 ops-flow 对应 Step 对齐。
> 清单项格式与 ops-flow 检查点一致，未来可由 ProcessEngine 合并为强制校验。

## Windows 核心原则 · Core principles

- **图形界面结论要留命令证据**——服务管理器 / 事件查看器给出结论时，补一条
  PowerShell 命令与其输出（下次可复现、可自动化）
- **时间窗对齐**——事件查看器按「自定义范围」筛，或 `Get-WinEvent -MaxEvents` 配合时间过滤
- **有数才有据**——每项核查留「命令 + 关键输出」，不凭印象汇报

## Step 1 · 准备要点（对应 ops-flow Step 1）

- [ ] 明确巡检对象与范围：主机 / 服务清单 / 时间窗，先列候选清单交用户确认
- [ ] 系统概览：`Get-ComputerInfo`（或 `systeminfo`）、启动时间 `(Get-CimInstance Win32_OperatingSystem).LastBootUpTime`
- [ ] 服务状态：`Get-Service | Where-Object Status -ne 'Running'`；
      自动启动但已停止的：`Get-Service | Where-Object { $_.StartType -eq 'Automatic' -and $_.Status -ne 'Running' }`
- [ ] 端口监听：`netstat -ano`（配 `Get-Process -Id <pid>` 反查进程）；或 `Get-NetTCPConnection -State Listen`
- [ ] 磁盘：`Get-PSDrive -PSProvider FileSystem`（或 `Get-Volume`）
- [ ] 内存：`Get-CimInstance Win32_OperatingSystem | Select FreePhysicalMemory,TotalVisibleMemorySize`
- [ ] 计划任务：`Get-ScheduledTask | Where-Object State -ne 'Ready'`
- [ ] 时间同步：`w32tm /query /status`

## Step 2 · 执行要点（对应 ops-flow Step 2）

- [ ] 事件日志核查（按时间窗）：`Get-WinEvent -LogName System -MaxEvents 200`，
      按 `LevelDisplayName` 过滤 Error/Critical；应用日志同法查 `Application`
- [ ] 单项处置：每个异常项**先记录再处置**（命令 + 处置前后输出），逐个验证
- [ ] 重启/停止服务类操作：先列清单请用户确认；停止前确认影响面
- [ ] 每项判定三态：正常 / 已处置 / 需用户决策（不得含糊带过）

## Step 3 · 汇报要点（对应 ops-flow Step 3）

- [ ] 汇总表：每项 = 检查项 + 命令 + 结论（正常/异常/已处置）
- [ ] 异常项给出：现象 + 证据（关键输出） + 建议动作 + 风险
- [ ] 遗留待办：需用户决策或后续观察的项单列

## 常见陷阱 · Common pitfalls

- **只看服务管理器界面**——界面不显示「自动启动却已停止」的服务，要用 `StartType` 过滤
- **只看事件查看器前几页**——默认视图可能已过滤，需显式指定日志名与时间范围
- **`netstat -ano` 无进程名**——要配 `Get-Process -Id <pid>` 才知道是谁在监听
