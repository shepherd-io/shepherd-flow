---
name: ops-check-linux-checklist
description: >-
  Linux 环境运维检查清单。使用场景：系统巡检、服务/端口/磁盘/内存核查、
  日志异常定位。配合 ops-flow 骨架使用（同一骨架的 Windows 清单见
  ops-check-windows-checklist）。
  Use when running an ops check on a Linux host — services, ports, disk,
  memory, logs. Checklist for the ops-flow skeleton on Linux.
shepherd_category: capability
capability_contract:
  domain: ops
  injection_mode: on_demand
  requires_tools:
    - terminal
    - read_file
    - search_files
# 环境画像（可选字段）：声明本清单**只在**该环境下适用；未声明的清单 = 通用清单。
host_profile: linux
# 归属业务线：清单归属已升级为业务线（设计 §七）；companion_flow 保留为兼容读取。
owner_business_line: ops-check
companion_flow: ops-flow
compatibility: "Linux checklist of ops-check; requires terminal + read_file + search_files"
---

# Ops Check · Linux · 运维检查清单（Linux）

> **配合 ops-flow 使用**：骨架步骤（准备 → 执行 → 汇报）见 `ops-flow`，
> 本清单只提供 **Linux 专属要点**，每段与 ops-flow 对应 Step 对齐。
> 清单项格式与 ops-flow 检查点一致，未来可由 ProcessEngine 合并为强制校验。

## Linux 核心原则 · Core principles

- **只读先行**——采集现状一律先只读（`systemctl status` / `journalctl -n` / `ss -lntp`），
  任何写操作（重启、清理、删除）先列清单给用户确认
- **时间窗对齐**——看日志先定时间窗（`--since`），避免在大文件里盲翻
- **有数才有据**——每一项核查都要留下**命令 + 关键输出**，不凭印象汇报

## Step 1 · 准备要点（对应 ops-flow Step 1）

- [ ] 明确巡检对象与范围：主机 / 服务清单 / 时间窗，先列候选清单交用户确认
- [ ] 系统概览：`uname -a`、`uptime`、`cat /etc/os-release`
- [ ] 服务状态：`systemctl --failed`、`systemctl list-units --type=service --state=running`
- [ ] 端口监听：`ss -lntp`（或 `netstat -lntp`），对照预期端口清单找**多余/缺失**
- [ ] 磁盘：`df -h`、`df -i`（inode 也可能满）；大目录 `du -sh` 定位增长点
- [ ] 内存：`free -m`、`vmstat 1 5`；OOM 痕迹 `dmesg -T | grep -i oom`
- [ ] 负载：`uptime` 的 1/5/15 分钟负载与 CPU 核数对比（`nproc`）
- [ ] 时间同步：`timedatectl`（时间漂移会让日志与事件对不上）

## Step 2 · 执行要点（对应 ops-flow Step 2）

- [ ] 日志核查（按时间窗）：`journalctl --since "2 hours ago" -p warning`；
      业务日志用 `grep -nE "ERROR|CRITICAL|Traceback"` 定位异常段
- [ ] 单项处置：每个异常项**先记录再处置**（命令 + 处置前后输出），逐个验证
- [ ] 重启/清理类操作：先列清单请用户确认；删除前确认目标路径与备份
- [ ] 每项判定三态：正常 / 已处置 / 需用户决策（不得含糊带过）

## Step 3 · 汇报要点（对应 ops-flow Step 3）

- [ ] 汇总表：每项 = 检查项 + 命令 + 结论（正常/异常/已处置）
- [ ] 异常项给出：现象 + 证据（关键输出） + 建议动作 + 风险
- [ ] 遗留待办：需用户决策或后续观察的项单列

## 常见陷阱 · Common pitfalls

- **不看 inode 只看容量**——`df -h` 正常但 `df -i` 可能已满
- **只看当前状态不看历史**——服务现在是 active，不代表没重启过（`journalctl -u <svc>`）
- **`ss` 与 `netstat` 命令名混淆**——新版发行版多已无 `netstat`（net-tools 未装），用 `ss`
