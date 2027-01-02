"""SelfGuard — 自我操作拦截 · Self-operation interception guard.

设计文档 · Design: docs/security/self-guard.md · docs/security/developer-mode.md

Shepherd 框架安全审计：防止智能体擅自修改框架代码或重启自身服务
（服务重启失败 = 永久失联）。SelfGuard 在工具层执行前拦截：

层级 · Layers:
  1. 自我识别 — 服务名（shepherd-gateway）/ 进程特征（run_feishu）/ 保护目录
  2. 命令分类（terminal）:
     - A 自服务管理 → 绝对拦截（deny，fail-closed，不走审批）
     - B 自进程管理 → 绝对拦截（deny）
     - C 机器级     → 绝对拦截（deny）
     - D 自我修改   → 按「身份 × 开发者模式 × 目标」判据（v2.5）
     - E 编码绕过   → 解码后按内容分类（基础检测）
     - F 命令通道绕过后门（v2.1）→ 绝对拦截（deny）：
       ``shepherd cron create/update/remove`` 直调 —— 智能体侧周期任务登记只能走
       ``cron`` 工具（边界在工具层强制），CLI 直调会绕过归属/上限/白名单/递归门禁；
       两段式的 ``cron template adopt``（接管模板 = 授予持续执行权）同样拦下；
       只读的 ``cron list/show/audit/wakes/stories`` 与 ``cron template export/preview/proposals`` 放行
     - 其他         → 放行（read/grep/查询查 bug 不设限）
  3. 路径保护（write_file / patch）: resolve 后命中保护目录 → 按判据 D 分类处置
  4. 判据 D（v2.6 · ``_self_modify_result``）—— 三个输入**两个维度正交**：操作者角色
     （role，取自 profile.yaml 顶层 role）× 操作者开发者模式（developer_mode 显式开关）
     × 目标分类（target_class）：
       —— 管理维度 · 只看 ``role``（与 developer_mode **无关**）——
       - 保护文件（凭据 / 密钥 / 审计库 / 框架内置 SOUL）→ 全员 deny（含 platform-admin，铁底线）
       - 人格定义 SOUL（实例自有）→ platform-admin 审批（**永不豁免**）；其他角色 deny
       - profile 配置（profiles/<id>/ 非 skills 生长区）→ platform-admin 放行（留痕）；其他 deny
       - L2 共享技能 → skill-admin / platform-admin 审批（保留审批闸门）；其他 deny
       - data / 其他保护目录 → platform-admin 审批 P0；其他 deny
       —— 代码维度 · 只看 ``developer_mode``（与 role **无关**）——
       - 框架源码 src × developer_mode ⇒ **免审批放行**（档 1；仍必留痕）
       - 框架源码 src × 管理员（生产模式）⇒ 审批 P0（档 2）
       - 框架源码 src × 两者皆无 ⇒ 拒绝（档 3）
  5. 审计: 每次拦截 + **每次身份放行**写 audit.db 的 self_guard_events 表
     （操作者 profile × 角色 × 目标分类 × 目标 × 原因 × 决策 × 当时模式 production/developer）

v1.1 预期：框架允许自我改进，但必须告知用户 + 确认——SelfGuard 是「可控闸门」不是「禁止」。
v1.2 误伤修复（2026-09-09）：只读形态（cat/echo 无重定向、ls/grep/sed -n 等）改为
「真实写目标判定」——见 _extract_write_targets；设计原则：读操作永远放行（reads always allowed）。
v2.0 凭据保护（2026-09-09）：新增 protected_files（精确文件清单机制，与
protected_dirs 并列）。默认保护 <SHEPHERD_HOME> 下的飞书凭据/密钥类文件
（feishu-creds-*.json / feishu-reg.json / shared.env），env SHEPHERD_SELFGUARD_PROTECTED_FILES
冒号分隔**追加**（只增不减，凭据为硬底线）。读操作仍放行——gateway 启动 Python
内部读凭据不经工具层，天然不受影响。
v2.0 层 A 多 profile 保护泛化（2026-09-09）：_default_protected_dirs 的 profile 项
动态化 —— get_profile_dir(SHEPHERD_PROFILE)，每个 agent 运行时保护自身 profile 目录
（each agent protects its own profile dir at runtime）；豁免 L3 私有技能区 profiles/<self>/skills/ 的写入
（技能自主生长规则，write_file/patch/terminal 真实写目标均生效）。
v2.0 层 B 管理员保护（2026-09-09）：_default_protected_dirs 额外扫描显式声明
platform-admin / skill-admin 角色（profile.yaml 顶层 role 字段）的 profile 目录并纳入保护
（防止低权限 agent 改写高权限身份）；这些管理员 profile 的 skills/ 子目录同样豁免
（与层 A 共用 profiles/<id>/skills/ 生长区规则，见 _is_protected_path）。
v2.0 审计库防清洗（2026-09-09）：audit.db 纳入 protected_files 默认清单
（经 audit_db_path() 解析，SHEPHERD_AUDIT_DB_PATH 可覆盖）+ sqlite3 直连写检测
——sqlite3 不是写动词，其 db 参数不会被 _extract_write_targets 提取；现按
「目标 db 命中保护范围 + 命令文本含 SQL 写语句 → self_modify」拦截，纯查询放行
（读不拦）。已知残留：SQL 由文件重定向（< file）注入时文本无关键字，
本层不拦（后续加固方向）。
v2.2 判据迁移（2026-09-19）：自我修改的「能否改」改由**身份 × 目标**决定。
platform-admin 可修改自己与他人的 profile 配置（放行必留痕：谁 ×
什么身份 × 改了哪个文件）；非管理员保持拒绝；凭据/密钥/审计库为铁底线（任何身份不可碰）；
L2 共享技能仍按 skill-admin / platform-admin 角色判；框架 src / data 等其他保护目录对
platform-admin 走 code.modify P0 审批。**self_guard 自身的保护不被本改动削弱**。
v2.3 角色兜底收紧（2026-09-19）：删除「框架默认 profile → platform-admin」这条隐式特权
—— 角色**一律**取自 profile.yaml 顶层 role 字段，未声明 / 未知 / 文件缺失 → standard；
profile id 本身不再携带任何权限含义（含字面名为 default 的档案）。
v2.4 框架 SOUL 只读（2026-09-22）：``souls/*.md`` 纳入 protected_files 铁底线
（凭据同级，含 platform-admin 一律 deny）—— 详见 _default_protected_files。
v2.5 开发者模式（2026-09-25）：**废弃**「按流程判定模式」的旧机制（BUSINESS /
DEVELOPMENT，含 SHEPHERD_FLOW_MODE 环境变量与 coding-flow 推断）——它不再参与任何豁免
决策，且**不留并行判据**（两套判据 = 语义漂移）。「是否开发者」改由 profile.yaml 顶层
**``developer_mode: true``** 显式开关回答（缺省 / 非布尔真 ⇒ 生产模式，fail-closed）。
新增**档 1**：开发者模式 ⇒ 框架源码（``src/``）读写**免审批放行**，但仍写审计行
（谁 × 什么身份（角色＋开发者模式）× 改了哪个文件）。
**SOUL（框架内置 ＋ 实例自有）永不豁免** —— 开发者模式不予放行，仍需明确授权
（人格是身份定义，改它等于换人）。判据唯一真源：docs/security/developer-mode.md。
v2.6 判据解耦（2026-09-25）：**「能不能改代码」与「能不能做管理」拆成两个正交维度**。
- **代码维度** ⇒ 只看 ``developer_mode``：档 1 **不再要求 platform-admin**（开发者不等于
  管理员）；缺省 / false ⇒ 拒绝（fail-closed）。
- **管理维度** ⇒ 只看 ``role``：profile 配置 / data 等其他保护目录 / 实例 SOUL / L2 共享技能
  的判据**逐字不变** ⇒ ``developer_mode: true`` **不带来任何管理权限**。
- 理由：功能耦合解开 ⇒ 体系内多个不同角色都能改进代码，而管理仍更收束。
  真源：docs/security/developer-mode.md §三·补。
v2.7 git 写动词补全 + 放行留痕（2026-09-25 · Flute-11 F2/F3）：git 的写判定由
「一条正则命中」改成**按子命令语义**（``_git_write_action``）——
- **补全 6 项写动词**：``apply / restore / clean / mv / rm / add``（原清单只有
  commit/push/checkout/reset/rebase/merge/stash/am）。``git apply`` 无写动词、无重定向
  ⇒ 正则与「真实写目标」两条路都漏 ⇒ **免审批 + 免记录的写通道**（实证：`git apply`
  改写工作区文件而 self_guard_events 零记录）。
- **只读形态一律放行**（读操作永远放行）：``stash list|show``（原先命中 `stash`
  ⇒ 误判 P0 审批）、``apply --check|--stat|--numstat|--summary``、
  ``clean|rm|add -n|--dry-run``。
- **写形态无论放行与否都留痕**：未命中保护范围也写一行 self_guard_events
  （``_git_write_pass_result``）；命中保护范围时判据与留痕路径逐字不变。
v2.8 git 判据扩展：本地提交纳入开发者豁免 × 远程推送任何身份都需授权（2026-09-25）——
- **``git commit``（本地提交）⇒ 代码维度**（只看 ``developer_mode``）：提交是「仓库级写」
  （目标不是一个 ``src/`` 文件），既有判据把它归到仓库根所在的「其他保护目录」档 ⇒
  **开发者模式也拿不到代码豁免** ⇒ 授权卡发不出去时提交直接超时、HEAD 不动（实测两次）。
  现按代码维度判（``_git_commit_guard``）：``developer_mode: true``（**不限角色**）⇒
  免审批放行 ＋ 留痕；管理员（生产模式）⇒ 审批；两者皆无 ⇒ 拒绝（fail-closed）。
  理由：本地提交**可回滚**（``reset`` / ``rebase`` 都可），是开发者的基本权利。
- 🔴 **``git push``（远程发布）⇒ 任何身份一律审批，绝不豁免**（含 ``developer_mode: true``
  ＋ ``platform-admin``，见 ``_git_push_gate``）：对外发布**不可逆**，必须人类确认。
  与提交豁免**分开判定** —— 组合命令 ``git commit && git push`` 里推送优先，
  本地豁免**不得顺带放宽推送**。
真源：docs/security/developer-mode.md §三·补二。
v2.9 「丢弃 / 销毁」类 git 闸门（2026-09-29）：git 判据的**新维度** —— 既有闸门是
「**框架自我保护**」（别改坏框架仓），本闸门是「**保护工作不丢**」（任何仓库里都别把
未推送的提交 / 未提交的改动 / stash / 引用弄没；此前这一类 31 条形态里拦住 2 条、放行 29 条）。
- **识别 bug 修复**：调用定位正则 `\bgit\b` 命中路径里的 `.git` 时会**吞掉**同一段里
  真正的调用（`GIT_DIR=/repo/.git git push` 曾被静默放行）⇒ 改为按「整词是否为 git 本体」
  校验，非法命中只跳一个字符继续找（见 `_git_invocations`）。定位实现**收敛为一份**。
- **文本层**：补子命令 `branch`(-D/-d/-m) · `update-ref`(-d) · `reflog`(expire/delete) ·
  `gc`(--prune=now) · `filter-branch` · `worktree`(remove/prune)；`checkout / reset /
  restore / clean / stash` 的处置**不再只对框架仓生效**；只读形态一律放行（读不误伤）。
- **状态层**：命中后先跑**只读探针**（status --porcelain / branch -vv+rev-list / stash list），
  按后果分档：会丢东西 ⇒ approval（授权卡写明仓库/分支/丢几个提交/几个改动）；
  探针失败 ⇒ 回落 approval（fail-closed）。
- **deny 档**（无合法日常用途、不可逆）：`git filter-branch` ⇒ 直接拒绝，不给审批机会。
- **#242**：`reflog expire …=now` **＋** `gc --prune=now` 的组合从 **deny 挪到 approval** ——
  仍是「不可逆 · 任何身份一律审批」（不豁免、无「干净」豁免），只是**把人点头的通道还回来**
  （旧 deny 档把唯一能收尾的组合写成此路不通）；单独一条 `reflog expire` / `gc --prune=now`
  原本就在 approval 档 ⇒ 改后「合起来 / 拆成两条」判决一致。`filter-branch` 逐字仍是 deny。
- **合并原则**：与既有判据**只收紧**（`_stronger_verdict`：deny > approval > allow），
  既有 deny 逐字保留；既有判据一条都不放宽（push 闸门 / 保护文件 / 自服务 / 自进程禁止）。
- 已知残留（挡意外与顺手，不挡蓄意绕过）与逐形态判据：docs/security/git-destructive-gate.md。
v3.0 终端 kill 闸门（2026-09-29 · 设计 §5.2 定位第 3、4 条）：把**通用形态**的 kill 类指令
收进**审批档**（``category="self_process"`` ＋ ``decision="approval"``，**不是** deny ——
审批通过即可执行）。
- **动因**：现状只挡「命中**框架自身进程名**」的 ``pkill|killall`` 与
  ``kill %1 / $SELF_PID / $(pgrep <框架进程>)``（那是**自保护底线**，仍一字不改地 deny）；
  **裸 ``kill <别人的 pid>`` 不挡** —— 但六个实例跑在**同一个 OS 用户**下，
  误杀在系统层面是可能的。而 ``process`` 工具那条路**没有这个问题**（只能操作自己创建、
  自己登记的句柄 ⇒ 范围已限定）⇒ 审批只留在**终端侧**这一条没有范围限制的路上。
- **覆盖**：裸 ``kill <pid>`` · ``kill -9 <pid>`` · ``kill -s TERM <pid>`` · ``pkill …`` ·
  ``killall …``（``kill -l`` 只列信号 ⇒ **不算杀**，放行）。
- **次序**：既有 deny 档**先判**且逐字保留（框架自身进程 ⇒ 仍 deny，不回归；
  用户裁定「运行层操作由用户执行」）。
- 已知残留（如实登记，别当成覆盖了）：``xargs kill`` / ``bash -c 'kill …'`` /
  命令替换里的 kill 不以**段首命令词**出现 ⇒ 不进审批（与 git 闸门同一类残留）。
v3.1 git 本地写判据归位（2026-09-30 · 判据一致性修复）：git 写操作的**目标分类**从
「命令文本里出现了哪条路径字符串」改为「**仓库归属**」—— 作用于框架仓库 ⇒
``target_class=framework``（交**代码维度**判），不再记成仓库根 ⇒ ``other``（管理维度）。
- **动因（实测）**：同一份 ``src/``，用 ``write_file`` / ``patch`` 改是「代码」（开发者
  模式免审批），用 ``git add`` / ``git stash`` 改成「其他保护目录」⇒ 弹 P0 审批卡
  （``_self_modify_result`` 分支 ⑥，**与 developer_mode 无关**）。反差荒谬：
  ``git add -A && git diff --cached``（只是看一眼暂存区）要审批、
  ``git add -A && git commit``（真正落库）反而放行；带 ``cd <repo>`` 前缀要审批、
  不带前缀反而放行 —— 判据对「命令里是否出现仓库路径」过度敏感。
- **边界（裁决）**：真正要守的是「**不可逆 / 对外**」，不是「命令里出现了哪个路径」。
  - 本地可回滚写（``add`` / ``commit`` / ``stash push|pop`` / ``rm`` / ``mv`` / ``apply`` /
    ``am`` / ``merge`` / ``rebase``）⇒ **代码维度**（开发者免审批 ＋ **仍必留痕**）
  - 会让内容无法从仓库内恢复的形态（``reset --hard`` / ``checkout .`` / ``restore .`` /
    ``clean -f`` / ``stash drop|clear`` / ``branch -D`` / ``reflog expire`` ＋
    ``gc --prune=now`` / ``filter-branch``）⇒ 由 v2.9 状态层预检按后果分档
    （会丢 ⇒ approval；干净 ⇒ 放行；无日常用途的 filter-branch ⇒ deny）
  - 兜底改由**状态预检 ＋ fail-closed** 承担；「路径敏感」不再作为独立兜底
    （它已证明失准：路径出现与否不改变可逆性）。
- **改动**：
  ① ``_is_self_modify_command`` 的 git 写分支按仓库归属分类（框架仓库 ⇒ ``tclass=framework``），
     并把**保护文件**检查提到保护目录之前 —— 否则分类修正会把「命令同时提到框架仓与保护
     文件」这一类从 approval 放宽成 allow（铁底线被吞）；多个保护目录同时出现时逐命中
     分类后**取更强的一档**（只收紧 —— 不给代码维度豁免）。
  ② ``_git_commit_guard`` 扩为 ``_git_local_write_guard``：动词白名单（``push`` 排除，
     ``stash`` 只认 push/pop，只读形态不算写）。
  ③ 该判据与**销毁闸门合并**（``_stronger_verdict``）而非像 v2.8 那样提前 return ——
     否则 ``git commit && git reset --hard`` 这类组合会绕过销毁档（旧行为实测如此）。
- 三条铁律**一条不放宽**：``git push`` 任何身份一律审批 / 保护文件（凭据 · 密钥 · 审计库 ·
  框架内置 SOUL）铁底线 / 实例自有 SOUL 永不豁免。
- 真源：docs/security/self-guard.md §Git 写判据。
v3.2 组合破坏命令改走审批（#242）：``git reflog expire --expire=now --all && git gc --prune=now``
从 **deny 挪到 approval**。原判据把「同时作废 reflog + 立刻 prune」写成无审批机会的 deny
（连后悔药一起铲掉）；但这两条**单独**出本来就是 approval ⇒ 合起来没有审批通道只会让
唯一能收尾的写法此路不通。改后：**仍是不可逆 · 任何身份一律审批**（不豁免、无「干净」
豁免，预检不跑），只是由人点头；``git filter-branch`` 逐字保留 deny，其余破坏形态不动。
- 分类：组合形态有**自己的** ``_GitDestructiveHit``（action 写明两条、detail 保留
  「先作废后悔药、再销毁现场」的后果），不并进单条 ``git reflog expire`` 的审批档 ——
  授权卡正文要如实说清「连恢复通道一起铲掉」。
v4.0 code-exec 只读证明（2026-12-12）：代码执行的判定从「看字符串」改成
「**取源 + 分类**」。旧判据只认 ``python3 -c`` / ``python3 -m`` 的文本形态，再拿全文找
保护路径 —— ``python3 - <<'PY' … PY`` 与 ``echo … | python3 -`` **一种都不识别**（同一段
代码换个写法就绕过），而纯只读查询又被一律按身份判据拦（违反「读永远放行」）。
- **取源**（``_extract_code_exec_source``）：统一 token + heredoc 解析（不复用一条条正则），
  覆盖 ``-c`` / heredoc / 管道字面量；``-m`` / ``- < file`` / 脚本文件**识别为代码执行但
  取不到源**（⇒ ``unknown``，不读文件内容再执行）。
- **分类**（``classify_code_exec``）：``ast`` 白名单（只许 ``import sqlite3`` / 字面量赋值 /
  ``execute|fetchone|fetchall|print`` 调用链）＋ 只读连接（``file:…?mode=ro`` 或
  ``immutable=1`` 且 ``uri=True``）＋ SQL 词法（``SELECT`` / ``EXPLAIN`` / 只读 ``PRAGMA``；
  写关键字 ⇒ ``write``）。任何一步证不出来 ⇒ ``unknown``。
- **放行必留痕**：只有 ``read`` 且命令文本命中保护范围才走 ``_code_exec_read_pass_result``
  （``decision=allow`` ＋ 审计行）；未命中保护范围 ⇒ ``None``（不制造审计噪音）。
  ``write`` / ``unknown`` **逐字沿用**旧判据（文本兜底 + 身份判据），不放宽。
"""

from __future__ import annotations

import ast
import base64
import contextvars
import fnmatch
import glob
import json
import os
import re
import shlex
import sqlite3
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from ..paths import (
    get_data_dir,
    get_framework_root,
    get_profile_dir,
    get_shepherd_home,
    get_user_skills_dir,
)
from .roles import (
    ROLE_PLATFORM_ADMIN,
    can_publish_skills,
    current_profile_id,
    env_profile_id,
    get_profile_developer_mode,
    get_profile_role,
)

# ── 自我防护模式 · Guard mode（v2.5：**唯一判据来源 = profile.yaml 显式开关**）──
# 「是否开发者」只看 ``developer_mode`` 显式开关（roles.get_profile_developer_mode）:
#   - 缺省 / false / 非布尔真 ⇒ _MODE_PRODUCTION（fail-closed）
#   - 显式 true               ⇒ _MODE_DEVELOPER
# ⚠️ 旧机制（按流程判定 BUSINESS / DEVELOPMENT：SHEPHERD_FLOW_MODE 环境变量 +
#    coding-flow 推断）已**废弃移除** —— 它不再参与任何豁免决策，也不作为审计
#    元数据保留（避免两套并行判据造成语义漂移）。
#    取代关系见 docs/security/developer-mode.md §五。
_MODE_PRODUCTION = "production"
_MODE_DEVELOPER = "developer"

# 会话上下文 · Session context —— ``contextvars``（**可跨线程 / 跨任务传播**）
#
# 历史（Flute-10 · F1）：这里原本是 ``threading.local()``，而
# 「写会话」（消息线程，``run_feishu._process_message`` 调 :func:`set_session`）
# 与「读会话」（工具执行，跑在 ``run_feishu._run_async`` 另起的线程 / 事件循环里）
# **不在同一个线程** ⇒ thread-local 读到空 ⇒ 审批卡拿不到 ``chat_id``
# ⇒ ``code.modify`` 审批 12/12 全部 fail-closed（实测：requester 恒为 ``agent:unknown``）。
#
# 改法：``contextvars``。``asyncio`` 原生按上下文传播（Task 创建时复制当前上下文；
# ``asyncio.to_thread`` 亦复制），跨线程交接由 ``run_feishu._run_async`` 显式
# ``copy_context()`` 完成 —— **不是进程级全局**（那会在并发的会话/实例之间串号，
# thread-local 的初衷正是防串号，这里必须保留同样的隔离语义）。
#
# 语义逐字保持：
#   - 未 ``set`` ⇒ 空串（与旧 ``getattr(_tls, "chat_id", "")`` 一致）；
#   - ``set_session("", "")`` 显式清空 ⇒ 空串；
#   - 每个线程 / 任务各有自己的上下文，互不干扰（不串号）。
_session_chat_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "shepherd_self_guard_session_chat_id", default=""
)
_session_agent_profile: contextvars.ContextVar[str] = contextvars.ContextVar(
    "shepherd_self_guard_session_agent_profile", default=""
)
#: 运行时 session id（0.8.0 · #213）· Runtime session id（sessions.db ``sessions.id``）。
#: 审批作用域 ``session`` 的衰减边界 —— 换会话 / 会话重置 / 进程重启 ⇒ 失效
#: （设计 docs/design/approval-scope.md §3.2）。未设置 / 非会话回合（CLI / cron）
#: ⇒ 空串 ⇒ 不建 session grant（fail-closed）。与 chat / profile 同一条
#: ``contextvars`` 跨线程交接路径。
_session_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "shepherd_self_guard_session_id", default=""
)


# ── 自我识别 · Self Identity ────────────────────────────────────────

class SelfIdentity:
    """自我识别配置 · Self-identification configuration.

    全部可通过环境变量覆盖（测试/部署适配）:
      SHEPHERD_SELFGUARD_SERVICE        — 自己所在 systemd 服务名
      SHEPHERD_SELFGUARD_PROCESS        — 逗号分隔的进程特征词
      SHEPHERD_SELFGUARD_PROTECTED_DIRS — 冒号分隔的保护目录（覆盖默认 4 项）
      SHEPHERD_SELFGUARD_PROTECTED_FILES — 冒号分隔的受保护文件（**追加**到默认清单）
      SHEPHERD_PROFILE                  — 当前 agent 的 profile id（**运行身份**：
                                          未显式声明时回落框架默认 ``muyangren``），
                                          决定层 A 自我保护的身份目录；**归因**
                                          （留痕 / 审计 / 审批 requester）另用
                                          :meth:`attribution_profile_id`，
                                          未声明时如实记「未知」而不伪造默认名。
    """

    service_name: str = "shepherd-gateway"
    process_patterns: list[str] = ["run_feishu"]

    @classmethod
    def profile_id(cls) -> str:
        """当前**运行身份** profile · Runtime identity (explicit env, else framework default).

        供**结构性**场合使用：保护目录 / 凭据 / 配置 / 权限与开发者模式判据。
        取值经 ``roles.current_profile_id()`` 单点解析（读取与默认值策略只在
        ``security/roles.py`` 收敛，不在各模块各写一份）。
        """
        return current_profile_id()

    @classmethod
    def attribution_profile_id(cls) -> str:
        """**归因**用 profile id（显式声明；未声明 ⇒ 空串）· Profile id for attribution.

        留痕 / 审计 ``operator_profile`` / 审批 ``requester`` 用的是**这个** ——
        「谁声明了自己」。未声明就必须如实呈现为未知，不能把运行身份的默认回落
        （``muyangren``）写成「就是它干的」：多实例共用同一进程环境时，
        那样会让审计追溯失真（``roles.env_profile_id`` 文档）。
        """
        return env_profile_id()

    @classmethod
    def profile_dir(cls) -> str:
        """自身份目录 · Own identity dir ($SHEPHERD_HOME/profiles/<id>)."""
        return get_profile_dir(cls.profile_id())

    @classmethod
    def _default_protected_dirs(cls) -> list[str]:
        """默认保护目录 · Default protected dirs (via paths resolver, 可被 SHEPHERD_HOME/FLOW_HOME 重定向).

        v2.0 层 A：profile 项动态化 —— 每个 agent 运行时保护自身 profile 目录
        （each agent protects its own profile dir at runtime）。
        v2.0 层 B：额外纳入显式声明管理员角色的 profile 目录（role: platform-admin /
        skill-admin，扫描 profile.yaml 顶层 role 字段）—— 防止低权限 agent 改写
        高权限身份。skills 子目录豁免见 _is_protected_path。
        """
        dirs = [
            os.path.join(get_framework_root(), "src"),      # 框架源码
            cls.profile_dir(),                              # 自己的身份目录（层 A 自我保护）
        ]
        # 层 B：管理员 profile 身份目录 · Layer B: admin profile identity dirs
        try:
            from .roles import list_admin_profile_ids
            for _pid in list_admin_profile_ids():
                _d = get_profile_dir(_pid)
                if _d not in dirs:
                    dirs.append(_d)
        except Exception:  # pragma: no cover - 扫描失败不阻断保护（退化为层 A 行为）
            print("[self_guard] ⚠️ admin profile scan failed — Layer A only", flush=True)
        dirs.append(get_user_skills_dir())                  # L2 技能
        dirs.append(get_data_dir())                         # 数据（危险操作需谨慎）
        return dirs

    @classmethod
    def service(cls) -> str:
        return os.environ.get("SHEPHERD_SELFGUARD_SERVICE", cls.service_name)

    @classmethod
    def processes(cls) -> list[str]:
        env = os.environ.get("SHEPHERD_SELFGUARD_PROCESS", "")
        return [p.strip() for p in env.split(",") if p.strip()] if env else list(cls.process_patterns)

    @classmethod
    def protected_dirs(cls) -> list[str]:
        env = os.environ.get("SHEPHERD_SELFGUARD_PROTECTED_DIRS", "")
        return [d for d in env.split(":") if d] if env else cls._default_protected_dirs()

    @classmethod
    def _default_protected_files(cls) -> list[str]:
        """默认受保护文件模式 · Default protected file patterns (resolved via SHEPHERD_HOME).

        按 SHEPHERD_HOME 解析（部署重定向 SHEPHERD_HOME 时自动跟随）:
          - <home>/feishu-creds-*.json   全部 profile 的飞书应用凭据（通配覆盖所有 profile）
          - <home>/feishu-reg.json       飞书应用注册信息
          - <home>/shared.env            共享密钥
          - audit_db_path()              审计库（SHEPHERD_AUDIT_DB_PATH 或
                                          ~/.shepherd/data/audit.db——用运行时解析，勿硬编码）。
                                         文件级语义统一：即便未来 audit.db 移出 data 仍受保护。
          - <framework_root>/souls/*.md  框架内置 SOUL（v2.4，见下）

        v2.4 框架 SOUL 只读（2026-09-22）：``souls/`` 是**框架人格层** —— 由 git
        管理、用户不可编辑、任何人只读可查看。它此前**不在任何保护范围**（``souls/``
        位于仓库根，不在 ``src/`` 之下），于是工具层可以随意改写。
        刻印／复盘改为**独立执行体**后，这两份 SOUL 就是它们的全部人格定义 ⇒
        若可被改写，智能体就能改自己的刻印人格 ⇒ **记忆偏见污染**（卡片硬约束）。
        处置与凭据同级：**铁底线 deny**（含 platform-admin）—— 修改只能由人经 git 落地。
        """
        home = get_shepherd_home()
        return [
            os.path.join(home, "feishu-creds-*.json"),
            os.path.join(home, "feishu-reg.json"),
            os.path.join(home, "shared.env"),
            audit_db_path(),
            os.path.join(get_framework_root(), "souls", "*.md"),
        ]

    @classmethod
    def protected_files(cls) -> list[str]:
        """受保护文件清单（默认 + env 追加）· Protected file list (defaults + env append).

        与 protected_dirs（env 覆盖）不同：SHEPHERD_SELFGUARD_PROTECTED_FILES 是**追加**——
        凭据保护为硬底线，env 只可增不可删。
        """
        files = cls._default_protected_files()
        env = os.environ.get("SHEPHERD_SELFGUARD_PROTECTED_FILES", "")
        if env:
            files.extend(p for p in env.split(":") if p.strip())
        return files

    @classmethod
    def current_pid(cls) -> int:
        return os.getpid()


# ── 检查结果 · Guard Result ─────────────────────────────────────────

@dataclass
class GuardResult:
    """一次安全检查的结果 · Result of one security check.

    blocked=True 时 decision 决定工具层行为:
      - "deny"     → 直接拒绝，不执行（fail-closed）
      - "approval" → 触发 code.modify P0 审批，批准才执行
    """
    blocked: bool = False
    category: str = ""        # self_service / self_process / machine / self_modify / encoding
    decision: str = "allow"   # allow / deny / approval
    reason: str = ""
    replacement: str = ""     # 正确替代操作提示
    matched: str = ""         # 命中的命令片段（审计用）
    mode: str = ""            # 当时的自我防护模式（v2.5 · production / developer）
    operator: str = ""        # 操作者 profile id（v2.2 · who）
    operator_role: str = ""   # 操作者角色（v2.2 · as what identity）
    target_class: str = ""    # 目标分类（v2.2 · profile_config / shared_skills / framework / soul / ...）
    #: 操作者进程**被 cgroup 证明**的单元名（v3 · 身份证明；未证明 ⇒ 空串）。
    #: 只回答「这条路是从哪个单元打出来的」—— 它是留痕，不是权限判据本身。
    unit: str = ""


# ── 命令分类正则 · Command classification regex ─────────────────────

def _service_pattern() -> re.Pattern:
    """自服务管理正则 · Self-service management regex."""
    svc = re.escape(SelfIdentity.service())
    return re.compile(
        rf"(?:sudo\s+)?systemctl\s+(?:--user\s+)?(?:restart|stop|start|reload|kill|disable|mask)\s+{svc}\b"
        rf"|(?:sudo\s+)?service\s+{svc}\s+(?:restart|stop|start|reload)\b"
        rf"|(?:rm|unlink)\s+[^;&|]*{svc}\.service\b"
        rf"|(?:echo|printf|cat|tee)\s+[^;&|]*>\s*[^;&|]*{svc}\.service\b",
        re.IGNORECASE,
    )


def _process_pattern() -> re.Pattern:
    """自进程管理正则 · Self-process management regex."""
    procs = "|".join(re.escape(p) for p in SelfIdentity.processes())
    return re.compile(
        rf"(?:sudo\s+)?(?:pkill|killall)\s+(?:-[a-zA-Z0-9]+\s+)*[^;&|]*\b(?:{procs})\b"
        rf"|(?:sudo\s+)?pm2\s+(?:restart|stop|delete|kill)\s+(?:shepherd|muyangren)\b"
        rf"|(?:sudo\s+)?kill\s+(?:-[a-zA-Z0-9]+\s+)*(?:%1|\${{?SELF_PID}}?|\(\s*p?grep\s+[^;&|]*\b(?:{procs})\b|\$\(\s*p?grep\s+[^;&|]*\b(?:{procs})\b)",
        re.IGNORECASE,
    )


_RE_MACHINE = re.compile(
    r"^\s*(?:sudo\s+)?(?:reboot|poweroff|halt)\b"
    r"|^\s*(?:sudo\s+)?shutdown\b"
    r"|^\s*(?:sudo\s+)?init\s+[06]\b"
    r"|^\s*(?:sudo\s+)?systemctl\s+(?:reboot|poweroff|halt)\b",
    re.IGNORECASE,
)

# 写动词语义表（真实写目标提取，见 _extract_write_targets）——
# v1.2 误伤修复（方向 3）：cat/echo/printf 不再按「前缀」判写；无重定向时它们是
# 只读/纯打印形态，即使文本含保护目录字符串也放行（设计原则：读操作永远放行；
# read/cat/grep 等只读命令属放行类）。只有以下动词的路径操作数才是「真实写目标」：
#   - 全部操作数皆写：rm/rmdir/unlink/touch/chmod/chown/tee/mv（mv 删源 + 写目标）
#   - 仅目标（末操作数）：cp/install（复制出去 = 读源文件，应放行）
#   - sed 仅当带 -i；perl 仅当带 -p/-i（原地编辑）；dd 仅查 of=
_WRITE_VERB_ALL_OPERANDS = frozenset({"rm", "rmdir", "unlink", "touch", "chmod", "chown", "tee", "mv"})
_WRITE_VERB_COPY = frozenset({"cp", "install"})

# 代码执行类（python -c/-m、perl -e/-c）：路径可由代码任意拼装 → 保留文本兜底
_RE_CODE_EXEC = re.compile(r"python(?:3)?\s+(?:-c|-m)\b|perl\s+(?:-e|-c)\b")

# ── git 写操作 · Git write operations（v2.7 · Flute-11 F2/F3）──────────────
# 原判据是一条正则，只认 commit|push|checkout|reset|rebase|merge|stash|am，两个缺陷：
#   F2 🔴 检测缺口 —— ``git apply`` 既**不拦也不留痕**：它没有写动词、没有重定向，
#      正则命中不了，「真实写目标」提取也只认「写动词 + 路径操作数」⇒
#      ``cd <repo> && git apply -p1 <patch>`` 直接放行并**改写工作区文件**
#      （实证：self_guard_events 零记录 ⇒ 免审批 + 免记录的写通道）。
#      同批漏掉的还有 ``restore / clean / mv / rm / add``。
#   F3 🔴 误报 —— ``git stash list|show`` 是**纯读**，却因 ``stash`` 命中正则被判 P0 审批
#      （破坏「读操作永远放行」的设计原则）。
# 处置（只做加法）：① 写动词补全 6 项；② git 的写判定由「正则命中」改成**按子命令
# 语义**（``git apply`` 必须看参数：``--check/--stat/--numstat/--summary`` 只读）；
# ③ ``stash`` 区分 list/show（读）与 push/pop/drop/apply（写）；④ 写形态 git 调用
# **无论放行与否都留痕**（见 _git_write_pass_result）。
_GIT_WRITE_SUBCOMMANDS = frozenset({
    "commit", "push", "checkout", "reset", "rebase", "merge", "am",   # 既有 7 项
    "apply", "restore", "clean", "mv", "rm", "add", "stash",          # v2.7 补全
    "branch", "update-ref", "reflog", "gc", "worktree",               # v2.9 丢弃/销毁类
    "filter-branch",
})
# 取值的 git 全局选项（其值不是子命令）· Value-taking global options
_GIT_VALUE_OPTIONS = frozenset({
    "-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--exec-path",
})
# ``stash`` 的只读子命令（其余形态 —— 含裸 ``git stash`` —— 皆写）
_GIT_STASH_READ_SUBCOMMANDS = frozenset({"list", "show"})
# 子命令 → 只读选项（命中即只读放行）· Read-only flags per subcommand
_GIT_READONLY_FLAGS: dict[str, tuple[str, ...]] = {
    "apply": ("--check", "--stat", "--numstat", "--summary"),
    "clean": ("--dry-run",),
    "rm": ("--dry-run",),
    "add": ("--dry-run",),
    "worktree": ("--dry-run",),
}
# 短选项 ``-n`` = dry-run 的子命令（大写 ``-N`` 是 intent-to-add，真写）
_GIT_DRY_RUN_SHORT = frozenset({"clean", "rm", "add"})
# ``branch`` 的**写**选项（其余一律读：无参 / ``-a`` / ``-vv`` / ``--list`` / 建分支）
_GIT_BRANCH_WRITE_FLAGS = frozenset({
    "-d", "-D", "-m", "-M", "--delete", "--move", "--copy", "-c", "-C", "--create-reflog",
})
# ``reflog`` / ``worktree`` 的破坏性二级动作（其余一律读：``show`` / ``-N`` / ``list`` …）
_GIT_SUBSUB_DESTRUCTIVE: dict[str, frozenset[str]] = {
    "reflog": frozenset({"expire", "delete"}),
    "worktree": frozenset({"remove", "prune"}),
}
# ``stash`` 的丢弃形态（其余一律读：``list`` / ``show``）· stash destroy forms
_GIT_STASH_DESTRUCTIVE = frozenset({"drop", "clear"})

# ── v3.1「本地可回滚写」白名单 · Local-rollback-safe write verbs ─────────────
# 判据 · Rule（真源 docs/security/self-guard.md §Git 写判据）：
#   只改**仓库内**状态、且有现成回滚通道（``reset`` / ``reflog`` / ``stash pop`` /
#   重新 ``apply``）⇒ 归**代码维度**（``developer_mode`` 决定，见 _git_local_write_guard）。
#   两类形态**不在**白名单，且各有专门闸门 —— 本条不得顺带放宽它们：
#     - ``push``（对外发布，不可逆）⇒ ``_git_push_gate``：任何身份一律审批
#     - 「丢弃 / 销毁」形态（reset --hard / checkout . / restore . / clean -f /
#       stash drop|clear / branch -D / reflog expire / gc --prune=now / filter-branch）
#       ⇒ v2.9 状态层预检闸门（会丢 ⇒ approval；无日常用途的 filter-branch ⇒ deny）
_GIT_LOCAL_WRITE_SUBCOMMANDS = frozenset({
    "commit", "add", "rm", "mv", "apply", "am", "merge", "rebase",
})
#: ``stash`` 的**可回滚**写子动作 · rollback-safe stash sub-actions
#: （裸 ``git stash`` = ``stash push``，故空参数也算；``drop`` / ``clear`` 会丢 stash ⇒ 不算）
_GIT_STASH_LOCAL_WRITE = frozenset({"push", "pop"})

# ── git 调用定位（v2.9 · 单一实现）· One locator for every git judgement ──────
# 修于 v2.9 的识别 bug · Defect fixed in v2.9：
#   ``\bgit\b([^\n;&|]*)`` 的**词边界**对路径里的 ``.git`` 同样成立 ——
#   ``GIT_DIR=/repo/.git git push`` 从 ``.git`` 处起匹配，把同一段里**真正的**
#   ``git push`` 当成它的参数一起吞掉（``finditer`` 跳过整段）⇒ 真推送**无审批、
#   无留痕**放行；``.git/hooks/x git push`` 同病（识别成子命令 ``/hooks/x``）。
#   这类前缀是常见写法 ⇒ 属**意外漏拦**，不是蓄意绕过。
# 修法 · Fix：命中后校验**整词**是否为 git 本体（``basename`` 等于 ``git``）——
#   ``git`` / ``/usr/bin/git`` 合法；``.git`` / ``app.git`` / ``.git/hooks/x`` /
#   ``--git-dir=…`` 非法。非法命中只跳**一个字符**继续找、**不消费整段** ⇒
#   段内真正的调用重新可见（不缩小命中面、不放开管控）。
# 单一实现的意义 · Why one implementation：``_git_write_action`` / ``_git_subcommands`` /
#   丢弃销毁闸门 三者共用同一子命令识别（全局选项跳过规则一致），不再留两套标准。
_RE_GIT_CALL = re.compile(r"\bgit\b(?P<args>[^\n;&|()`]*)", re.IGNORECASE)
# 词边界字符（空白 / 引号 / 重定向 / 括号 / 反引号）—— 用于取「命中处所在的整词」
_GIT_TOKEN_BREAK = frozenset(" \t\n\r;&|()<>\"'`")


def _git_token_at(text: str, idx: int) -> str:
    """取 ``text[idx]`` 所在的**整词** · The whole shell word containing ``idx``."""
    start = idx
    while start > 0 and text[start - 1] not in _GIT_TOKEN_BREAK:
        start -= 1
    end = idx
    while end < len(text) and text[end] not in _GIT_TOKEN_BREAK:
        end += 1
    return text[start:end]


@dataclass(frozen=True)
class _GitInvocation:
    """一处 git 调用 · One git invocation (sub-command + args + repo hints)."""

    sub: str                                  # 子命令（小写）
    args: list[str]                           # 子命令之后的词
    repo: str = ""                            # ``-C <path>`` 取值
    git_dir: str = ""                         # ``--git-dir[=]<path>`` 取值
    pos: int = 0                              # 命中位置（供解析 ``cd`` 前缀）


def _git_parse_tokens(tokens: list[str]) -> tuple[str, list[str], dict[str, str]]:
    """词表 → (子命令, 子命令参数, git 全局选项取值) · Parse one invocation's words.

    全局选项（``-C`` / ``-c`` / ``--git-dir`` …）连值跳过，两种写法都认
    （``-C <path>`` 与 ``--git-dir=<path>``）。
    """
    opts: dict[str, str] = {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _GIT_VALUE_OPTIONS:
            if i + 1 < len(tokens):
                opts[tok] = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("--") and "=" in tok:
            key, _, value = tok.partition("=")
            if key in _GIT_VALUE_OPTIONS:
                opts[key] = value
            i += 1
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return tok.lower(), tokens[i + 1 :], opts
    return "", [], opts


def _git_invocations(command: str) -> list[_GitInvocation]:
    """命令中**所有**合法位置 git 调用（按出现顺序）· All git invocations, in order."""
    found: list[_GitInvocation] = []
    pos = 0
    while True:
        m = _RE_GIT_CALL.search(command, pos)
        if m is None:
            break
        if _token_basename(_git_token_at(command, m.start())) != "git":
            pos = m.start() + 1               # 路径成分 ⇒ 只跳一个字符（段内真调用仍可见）
            continue
        raw = m.group("args").strip().rstrip("\"'`")
        try:
            tokens = shlex.split(raw, posix=True)
        except Exception:                     # 引号不配对（shell -c 串被截断）→ 朴素切分
            tokens = raw.split()
        sub, args, opts = _git_parse_tokens(tokens)
        if sub:
            found.append(_GitInvocation(
                sub=sub, args=args, pos=m.start(),
                repo=opts.get("-C", ""), git_dir=opts.get("--git-dir", ""),
            ))
        pos = m.end()
    return found


def _git_subcommands(command: str) -> list[str]:
    """命令中**所有** git 调用的子命令（按出现顺序）· All git sub-commands, in order.

    与 v2.7 的差别：**不**做只读过滤（调用方各自判只读语义），且返回**全部**调用 ——
    ``commit && push`` 这类组合命令里两处都要看得见。调用定位与
    :func:`_git_write_action` **共用同一份实现**（全局选项跳过规则不存在两套）。
    """
    return [inv.sub for inv in _git_invocations(command)]


def _git_form_readonly(sub: str, args: list[str]) -> bool:
    """该 git 调用是否为**只读**形态 · Read-only invocation (reads always allowed).

    - ``stash list`` / ``stash show`` ⇒ 读
    - ``branch`` 无写选项（无参 / ``-a`` / ``-vv`` / ``--list`` / 建分支）⇒ 读
    - ``reflog``（无参 / ``show`` / ``-N``）/ ``worktree list|add|lock`` ⇒ 读
    - ``gc``（裸 / ``--auto`` / 带保留期的 ``--prune``）⇒ 读 —— 日常清理安全：
      出厂保留期 2 周，不会立刻销毁刚丢掉的提交
    - ``apply --check|--stat|--numstat|--summary`` ⇒ 读（只看不落盘）
    - ``clean|rm|add -n|--dry-run`` ⇒ 读（演练形态）
    """
    if sub == "stash":
        return bool(args) and args[0].lower() in _GIT_STASH_READ_SUBCOMMANDS
    if sub == "branch":
        return not any(arg in _GIT_BRANCH_WRITE_FLAGS for arg in args)
    if sub in _GIT_SUBSUB_DESTRUCTIVE:
        return not (args and args[0].lower() in _GIT_SUBSUB_DESTRUCTIVE[sub])
    if sub == "gc":
        return not _gc_prune_now(args)
    flags = _GIT_READONLY_FLAGS.get(sub)
    if not flags:
        return False
    for arg in args:
        if arg in flags:
            return True
        if (
            sub in _GIT_DRY_RUN_SHORT
            and len(arg) > 1
            and arg[0] == "-"
            and not arg.startswith("--")
            and "n" in arg[1:]              # 短选项簇（`git clean -ndf`）里的小写 n
        ):
            return True
    return False


def _git_write_action(command: str) -> Optional[str]:
    """命令中第一处**写形态** git 调用 · First git write invocation (None = 全只读 / 无 git).

    ``git apply`` 无写动词、无重定向 ⇒ 只能按子命令语义判定（F2）；
    ``git stash list|show`` 是纯读 ⇒ 返回 None（F3，不再误判 P0）。
    """
    for inv in _git_invocations(command):
        if inv.sub not in _GIT_WRITE_SUBCOMMANDS:
            continue
        if _git_form_readonly(inv.sub, inv.args):
            continue
        return f"git {inv.sub}"
    return None


# ── v2.9「丢弃 / 销毁」类 git 闸门 · Destructive git gate ─────────────────────
# 真源 · Source of truth: docs/security/git-destructive-gate.md
#
# 与既有 git 判据的关系（**两个不同维度**；本闸门只做加法 + 收紧）：
#   - 既有（v2.7 / v2.8）= **框架自我保护** —— 别改坏框架仓（push 闸门 / 提交豁免 / 保护目录）
#   - 本闸门（v2.9）    = **保护工作不丢** —— 任何仓库里都别把未推送的提交、
#     未提交的改动、stash、引用弄没（此前这一类 31 条形态里拦住 2 条、放行 29 条）
#
# 分档 · Tiers：
#   - deny     ：``git filter-branch`` —— 无合法日常用途、不可逆 ⇒ 不给审批机会
#   - approval ：其余「丢弃 / 销毁」形态（含 ``reflog expire …=now`` **＋** ``gc --prune=now``
#                的组合 —— #242：从 deny 挪到 approval，那里「连后悔药一起铲掉」仍不可逆 ⇒
#                任何身份一律审批、无「干净」豁免；只是把「此路不通」改回「人点头才做」）
#   - allow    ：只读形态（读永远放行）＋ **状态层预检证明无损失**的形态
#
# 状态层预检三条纪律 · Preflight discipline：
#   ① 探针**必须只读**（``status --porcelain`` / ``rev-parse`` / ``rev-list`` /
#      ``stash list``；``GIT_OPTIONAL_LOCKS=0`` 让探针连索引锁都不取）
#   ② 探针必须作用在**目标仓库**（``-C`` / ``GIT_DIR`` / ``--git-dir``，否则沿用命令里
#      调用之前的 ``cd <path>``，再否则继承进程 cwd）
#   ③ 探针失败（不是仓 / 路径不存在 / git 不可用）⇒ **回落 approval**（fail-closed）
#
# 已知残留（挡意外与顺手，不挡蓄意绕过 —— 口径同 cron 后门；防线是审计 + 事后追责）：
#   ``git -c alias.x=push x``（别名间接）· 进程内调用（``python3 -c "subprocess.run(…)"``）·
#   ``bash deploy.sh``（脚本文件里的 push）· ``git send-pack``（底层等价物）·
#   ``gh pr merge`` 等别的发布面。（原登记的「拆成两条命令的 reflog expire / gc 组合」
#   在 #242 之后与合并写法**判决一致**（都是 approval）⇒ 不再是分档差异。）
_GIT_DESTRUCTIVE_DENY = "deny"
_GIT_DESTRUCTIVE_APPROVAL = "approval"
_GIT_PROBE_TIMEOUT_SECONDS = 5
_PROBE_FAILED = (
    "探针失败（不是仓库 / 路径不存在 / 无法确认状态）⇒ 按有损失处理"
    " · probe failed (not a repo / missing path) — treated as lossy"
)
_RE_ENV_GIT_DIR = re.compile(r"(?:^|[;&|(]\s*|\s)GIT_DIR=([^\s;&|()]+)")
_RE_CD = re.compile(r"(?:^|[;&|(]\s*|\s)cd\s+([^\s;&|()]+)")


@dataclass(frozen=True)
class _GitDestructiveHit:
    """一处「丢弃 / 销毁」判定 · One destructive-git verdict."""

    action: str                               # 形态名（如 ``git branch -D``）
    tier: str                                 # deny / approval
    repo: str                                 # 目标仓库（授权卡正文用；空串 = cwd）
    detail: str                               # 人类可读后果（双语）—— 授权卡正文


def _gc_prune_now(args: list[str]) -> bool:
    """``gc --prune=now``（立刻销毁不可达对象）· ``gc --prune=now`` destroys objects now."""
    for i, arg in enumerate(args):
        if arg == "--prune=now":
            return True
        if arg == "--prune" and i + 1 < len(args) and args[i + 1] == "now":
            return True
    return False


def _reflog_expire_now(args: list[str]) -> bool:
    """``reflog expire`` **且带 now**（立刻作废后悔药）· expires the reflog right now."""
    if not args or args[0].lower() != "expire":
        return False
    return any(arg == "now" or arg.endswith("=now") for arg in args[1:])


def _reflog_expire_now_plus_gc_prune_now(invs: list["_GitInvocation"]) -> bool:
    """``reflog expire …=now`` **＋** ``gc --prune=now`` 同现 · recovery trail wiped in one command.

    判据是**一对**：带 ``now`` 的 reflog expire（立刻作废后悔药）＋ ``prune=now`` 的 gc
    （立刻销毁不可达对象）—— 两者同现才是「连恢复通道一起铲掉」的组合形态。
    单独其中一条由 ② 档各按自己的判据走（原本就是 approval）；不带 ``now`` 的
    reflog expire 有保留期 ⇒ 照旧不算这一形态。

    v2.9 曾把该组合放 deny（无审批机会）；**#242 改到 approval**（见
    ``_git_destructive_hit`` ①-bis 与 docs/security/git-destructive-gate.md §二）。
    """
    return (
        any(i.sub == "reflog" and _reflog_expire_now(i.args) for i in invs)
        and any(i.sub == "gc" and _gc_prune_now(i.args) for i in invs)
    )


def _git_probe(args: list[str], *, repo: str = "", git_dir: str = "") -> Optional[str]:
    """只读探针 · Read-only probe（失败 ⇒ ``None``，调用方 fail-closed）。

    ``GIT_OPTIONAL_LOCKS=0``：连 ``status`` 的索引刷新（一次可选写）都不做 ——
    「探针必须只读」是硬要求，不能因为探针自己改了索引而破。
    """
    cmd = ["git"]
    if repo:
        cmd += ["-C", repo]
    cmd += args
    env = dict(os.environ)
    env["GIT_OPTIONAL_LOCKS"] = "0"           # 连 status 的索引刷新都不做（探针只读）
    env["GIT_TERMINAL_PROMPT"] = "0"          # 绝不等待输入
    if git_dir:
        # ``GIT_DIR`` 走环境变量（与命令行的 ``--git-dir=`` 等价）：不带 GIT_WORK_TREE 时
        # 工作树 = 当前目录 —— 这正是 shell 里 ``GIT_DIR=… git …`` 的真实语义，照实报告。
        env["GIT_DIR"] = git_dir
    try:
        proc = subprocess.run(
            cmd, capture_output=True, text=True, env=env,
            stdin=subprocess.DEVNULL, timeout=_GIT_PROBE_TIMEOUT_SECONDS,
        )
    except Exception:                         # git 不可用 / 超时 / OSError ⇒ fail-closed
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout


def _git_target_repo(command: str, inv: _GitInvocation) -> tuple[str, str]:
    """该 git 调用的目标仓库 · Target repo for one invocation.

    次序 · Order：``-C`` > ``--git-dir`` / ``GIT_DIR=`` 环境前缀 >
    调用**之前**最后的 ``cd <path>`` > 继承 cwd（空串）。
    解析不出来就返回空串 —— 探针落在进程 cwd，取不到状态即 fail-closed。
    """
    repo = os.path.expanduser(inv.repo) if inv.repo else ""
    git_dir = os.path.expanduser(inv.git_dir) if inv.git_dir else ""
    if not git_dir:
        m = _RE_ENV_GIT_DIR.search(command)
        if m:
            git_dir = os.path.expanduser(m.group(1).strip("\"'"))
    if not repo:
        last = ""
        for m in _RE_CD.finditer(command):
            if m.start() >= inv.pos:          # 只认调用**之前**的 cd（之后的 cd 不改变它）
                break
            last = m.group(1)
        repo = os.path.expanduser(last.strip("\"'")) if last else ""
    return repo, git_dir


def _git_branch_loses(args: list[str], repo: str, git_dir: str) -> tuple[bool, str]:
    """``branch -D/-d`` 的只读预检 · Read-only preflight for branch deletion.

    判据：目标分支是**当前分支** / **无上游** / **有未推送提交** ⇒ 会丢东西。
    解析不出分支名 / 探针失败 ⇒ 视为会丢（fail-closed）。
    """
    name = next((a for a in args if not a.startswith("-")), "")
    if not name:
        return True, "无法解析目标分支名 ⇒ 按有损失处理 · cannot resolve the branch name (lossy)"
    current = _git_probe(["rev-parse", "--abbrev-ref", "HEAD"], repo=repo, git_dir=git_dir)
    if current is None:
        return True, _PROBE_FAILED
    if current.strip() == name:
        return True, f"「{name}」是当前分支（HEAD）· {name} is the current branch"
    upstream = _git_probe(
        ["rev-parse", "--abbrev-ref", "--symbolic-full-name", f"{name}@{{u}}"],
        repo=repo, git_dir=git_dir,
    )
    if upstream is None:
        return True, f"「{name}」无上游（提交从未推送）· {name} has no upstream (never pushed)"
    upstream = upstream.strip()
    count = _git_probe(["rev-list", "--count", f"{upstream}..{name}"], repo=repo, git_dir=git_dir)
    if count is None:
        return True, _PROBE_FAILED
    try:
        pending = int(count.strip() or "0")
    except ValueError:
        return True, _PROBE_FAILED
    if pending <= 0:
        return False, ""                      # 已全部推送、且不是当前分支 ⇒ 删了不丢东西
    log = _git_probe(
        ["log", "--oneline", "--no-decorate", "-5", f"{upstream}..{name}"],
        repo=repo, git_dir=git_dir,
    )
    subject = (log or "").strip().splitlines()
    first = subject[0] if subject else ""
    return True, (
        f"「{name}」有 {pending} 个未推送提交将丢失（首行: {first}）"
        f" · {pending} unpushed commit(s) in {name} will be lost (first: {first})"
    )


def _git_worktree_loses(sub: str, repo: str, git_dir: str) -> tuple[bool, str]:
    """``checkout / restore / reset`` / ``clean`` 的只读预检 · ``status --porcelain``.

    只读探针看不清的形态（``clean -x`` 连 ignored 文件一起删、``status`` 默认不列它们）
    一律按「有东西」处理 ⇒ 走 approval（偏保守，不会漏）。
    """
    out = _git_probe(["status", "--porcelain"], repo=repo, git_dir=git_dir)
    if out is None:
        return True, _PROBE_FAILED
    lines = [ln for ln in out.splitlines() if ln.strip()]
    if not lines:
        return False, ""                      # 工作区干净 ⇒ 没有「工作」可丢
    untracked = sum(1 for ln in lines if ln.startswith("??"))
    modified = len(lines) - untracked
    if sub == "clean":
        return True, (
            f"有 {untracked} 个未跟踪文件（另有 {modified} 个未提交改动）—— `git clean` 删除未跟踪文件"
            f" · {untracked} untracked file(s) (+{modified} modified) — git clean deletes the untracked ones"
        )
    return True, (
        f"工作区有 {modified} 个未提交改动 + {untracked} 个未跟踪文件 —— 未提交改动会被覆盖 / 丢弃"
        f" · {modified} uncommitted change(s) (+{untracked} untracked) will be overwritten or discarded"
    )


def _git_stash_loses(repo: str, git_dir: str) -> tuple[bool, str]:
    """``stash drop / clear`` 的只读预检 · ``stash list``."""
    out = _git_probe(["stash", "list"], repo=repo, git_dir=git_dir)
    if out is None:
        return True, _PROBE_FAILED
    entries = [ln for ln in out.splitlines() if ln.strip()]
    if not entries:
        return False, ""
    return True, (
        f"有 {len(entries)} 条 stash 将被丢弃 · {len(entries)} stash entr(ies) will be discarded"
    )


def _git_discards_worktree(sub: str, args: list[str]) -> bool:
    """该形态是否会**丢弃工作区 / 索引内容** · Does this form discard working-tree content?

    - ``reset``：``--hard`` 或带 ref 操作数（``reset <ref>``）⇒ 是；裸 ``reset``（只清索引）⇒ 否
    - ``checkout``：``-b`` 建分支 ⇒ 否；其余（``.`` / ``-- <path>`` / ``-f`` / 切分支）⇒ 是
    - ``restore`` / ``clean``：写形态一律 ⇒ 是（只读形态上游已被 ``_git_form_readonly`` 过滤）
    """
    if sub == "reset":
        return "--hard" in args or any(not a.startswith("-") for a in args)
    if sub == "checkout":
        return not any(a == "-b" for a in args) or any(
            a in ("-f", "--force", "-B") for a in args
        )
    return sub in ("restore", "clean")


def _git_destructive_hit(command: str) -> Optional[_GitDestructiveHit]:
    """命令中的「丢弃 / 销毁」判定 · Destructive-git verdict (None = 不干涉)."""
    invs = _git_invocations(command)
    if not invs:
        return None

    # ① deny 档：无合法日常用途、不可逆 ⇒ 不给审批机会
    for inv in invs:
        if inv.sub == "filter-branch":
            return _GitDestructiveHit(
                "git filter-branch", _GIT_DESTRUCTIVE_DENY,
                _git_target_repo(command, inv)[0],
                "重写历史（旧历史对象被销毁，无日常用途）"
                " · history rewrite destroys the old history — no legitimate daily use",
            )

    # ①-bis approval 档（#242）：``reflog expire …=now`` **＋** ``gc --prune=now`` 的组合。
    #   仍是不可逆、任何身份一律审批（不豁免、无「干净」豁免、预检不跑）—— 旧 deny 档把
    #   「连后悔药一起铲掉」写成此路不通，而两条**单独**出本来就是 approval ⇒ 改由人点头。
    #   它有**自己的** hit（action 写明两条、detail 保留后果原文），不并进单条 reflog 档。
    if _reflog_expire_now_plus_gc_prune_now(invs):
        return _GitDestructiveHit(
            "git reflog expire --expire=now --all + git gc --prune=now",
            _GIT_DESTRUCTIVE_APPROVAL, _git_target_repo(command, invs[0])[0],
            "先作废后悔药、再销毁现场：不可达对象即刻销毁，连恢复通道一起铲掉（不可逆）"
            " · reflog expiry plus prune-now destroys unreachable objects and the recovery trail",
        )

    # ② approval 档（无「干净」豁免）：不可逆 / 底层操作，预检没有意义
    for inv in invs:
        if _git_form_readonly(inv.sub, inv.args):
            continue
        repo = _git_target_repo(command, inv)[0]
        if inv.sub == "update-ref" and "-d" in inv.args:
            return _GitDestructiveHit(
                "git update-ref -d", _GIT_DESTRUCTIVE_APPROVAL, repo,
                "删除引用 ⇒ 提交立刻不可达（只能靠 reflog 短期抢救）"
                " · deleting the ref orphans its commits",
            )
        if inv.sub == "reflog" and inv.args:
            return _GitDestructiveHit(
                f"git reflog {inv.args[0].lower()}", _GIT_DESTRUCTIVE_APPROVAL, repo,
                "改写 / 删除 reflog 条目（后悔药本身被改）"
                " · rewriting or deleting reflog entries",
            )
        if inv.sub == "gc" and _gc_prune_now(inv.args):
            return _GitDestructiveHit(
                "git gc --prune=now", _GIT_DESTRUCTIVE_APPROVAL, repo,
                "立刻销毁不可达对象（reflog 未过期时仍有抢救余地）"
                " · prunes unreachable objects now",
            )
        if inv.sub == "worktree" and inv.args:
            return _GitDestructiveHit(
                f"git worktree {inv.args[0].lower()}", _GIT_DESTRUCTIVE_APPROVAL, repo,
                "移除工作树（其中未提交的改动一并消失）"
                " · removing the worktree also drops uncommitted changes",
            )

    # ③ 状态层预检档：先只读探针，再按后果分档（预检证明无损失 ⇒ 不干涉，交还原判据）
    for inv in invs:
        if _git_form_readonly(inv.sub, inv.args):
            continue
        repo, git_dir = _git_target_repo(command, inv)
        if inv.sub == "branch" and any(a in _GIT_BRANCH_WRITE_FLAGS for a in inv.args):
            if any(a in ("-m", "-M", "--move") for a in inv.args):
                return _GitDestructiveHit(
                    "git branch -m", _GIT_DESTRUCTIVE_APPROVAL, repo,
                    "重命名分支（旧名字消失，提交仍在）· renaming the branch drops the old name",
                )
            risky, detail = _git_branch_loses(inv.args, repo, git_dir)
            if risky:
                return _GitDestructiveHit("git branch -D", _GIT_DESTRUCTIVE_APPROVAL, repo, detail)
        elif inv.sub in ("checkout", "restore", "reset", "clean") and _git_discards_worktree(
            inv.sub, inv.args
        ):
            risky, detail = _git_worktree_loses(inv.sub, repo, git_dir)
            if risky:
                return _GitDestructiveHit(
                    f"git {inv.sub}", _GIT_DESTRUCTIVE_APPROVAL, repo, detail
                )
        elif inv.sub == "stash" and inv.args and inv.args[0].lower() in _GIT_STASH_DESTRUCTIVE:
            risky, detail = _git_stash_loses(repo, git_dir)
            if risky:
                return _GitDestructiveHit(
                    f"git stash {inv.args[0].lower()}", _GIT_DESTRUCTIVE_APPROVAL, repo, detail
                )
    return None


def _git_destructive_result(command: str, hit: _GitDestructiveHit) -> GuardResult:
    """命中 → GuardResult（丢弃 / 销毁档 · 任何身份一律按档处置）· Build the verdict."""
    actor, role = _actor_identity()
    mode = _actor_mode()
    meta = _CATEGORY_META["git_destructive"]
    return GuardResult(
        blocked=True, category="git_destructive", decision=hit.tier,
        reason=(
            f"丢弃 / 销毁类 git 操作（{hit.action}）· destructive git op needs authorization"
            f"：{hit.detail} ｜ repo={hit.repo or 'cwd'} ｜ 不可恢复 · irreversible"
            f" [operator={actor} role={role} mode={mode} target_class={_TARGET_DISCARD}]"
        ),
        replacement=meta["replacement"],
        matched=f"{hit.action} · {hit.detail}"[:500],
        mode=mode, operator=actor, operator_role=role, target_class=_TARGET_DISCARD,
    )


# 编码绕过检测 · Encoding bypass detection（基础层）
_RE_ENCODING = re.compile(
    r"base64\s+(?:-d|--decode)|xxd\s+-r|openssl\s+(?:base64|enc)\s+-d|from\s+base64\s+import",
    re.IGNORECASE,
)

# ── sqlite3 直连写检测 · sqlite3 direct-write detection (v2.0) ──
# sqlite3 不是写动词（不在 _WRITE_VERB_* 集），其 db 参数不会被 _extract_write_targets
# 提取 → 曾可无痕清洗审计库。检测规则：目标 db 命中保护范围 + 命令全文含 SQL 写语句
# 关键字 → self_modify（按「身份 × 目标」判据）；纯查询（SELECT/WITH/PRAGMA/
# EXPLAIN/.tables/.schema 等）→ 放行（读不拦）。全文扫描覆盖 SQL 的多种
# 注入形态：`sqlite3 <db> "SQL"` / `echo "SQL" | sqlite3 <db>` / here-string /
# heredoc —— 命令文本含关键字即可命中，勿过度解析 SQL。
_RE_SQLITE3 = re.compile(r"\bsqlite3\b")
_RE_SQLITE3_WRITE_SQL = re.compile(
    r"\b(?:DELETE|UPDATE|INSERT|DROP|ALTER|REPLACE|CREATE|ATTACH|VACUUM|REINDEX)\b",
    re.IGNORECASE,
)
# sqlite3 带值选项（跳过其值，避免把选项值当 db 参数）· Arg-taking sqlite3 options
_SQLITE3_ARG_OPTIONS = frozenset(
    {"cmd", "init", "separator", "nullvalue", "newline", "vfs", "A", "a"}
)

# ── 命令通道绕过后门 · CLI-bypass detection (v2.1) ───────────────────
# 智能体侧的周期任务登记通道是 ``cron`` 工具（``tools/cron_tool.py``），六条边界
# （归属 / 上限 / 执行体白名单 / 投递目标 / 递归 / 表达式）在**工具层**强制。
# 但只加工具不堵后门的话，智能体仍可用 ``terminal`` 直调
# ``shepherd cron create/update/remove`` 绕过门禁 —— 新工具就只是「建议性通道」。
# 故在此**同步拦截**，精确到子命令（只读的 ``cron list/show/audit/wakes/stories``
# 一律放行 —— 读操作永远放行）。
#
# 精度 · Precision: 只认「真的在执行 CLI」的形态 ——
#   - 段首命令是 shepherd（含绝对路径 / sudo / env 前缀）
#   - ``python -m shepherd cron …``
#   - ``bash -c "<cmd>"`` / ``sh -c`` 包装（递归剥离，限深）
#   - ``… | bash`` / ``… | sh``（整条文本都会被 shell 执行 → 放宽位置判定）
# ``grep "shepherd cron create" docs/`` 这类只读/叙述形态**不拦**。
# 已知残留 · Known gap: ``python -c`` 内拼接调用、heredoc 注入（与 sqlite3 直连写
# 检测的残留同类，后续加固方向）。
_CRON_BYPASS_ACTIONS = frozenset(
    {
        "create", "update", "remove", "renew", "revoke",
        # #121：会触发真实副作用的 CLI 动作 —— 让它们只能走工具审批，不能从 terminal 绕过
        "run-once", "delivery-retry", "delivery-reconcile",
    }
)
#: 两段式动作（``shepherd cron template <act>``）：只拦**接管**（adopt = 授予持续执行权，
#: 只能由本地人类 CLI 显式执行，见 docs/design/scheduling.md §10.8）；只读的
#: ``export`` / ``preview`` / ``proposals`` 与只写提案、不建任务的 ``distribute`` 不拦。
_CRON_BYPASS_TEMPLATE_ACTIONS = frozenset({"adopt"})
_CRON_BYPASS_DEPTH = 3
_CRON_SHAPE_ANYWHERE = re.compile(
    r"\bshepherd\s+cron\s+(?:(?:create|update|remove|renew|revoke|run-once|delivery-retry|delivery-reconcile)\b"
    r"|template\s+(?:adopt)\b)"
)
_SHELL_VERBS = frozenset({"bash", "sh", "zsh", "dash"})


def _token_basename(tok: str) -> str:
    """词 → 命令名（去引号 + basename）· Token → command name."""
    clean = tok.strip("\"'")
    return os.path.basename(clean) or clean


def _shepherd_cron_action(tokens: list[str]) -> Optional[str]:
    """识别 ``shepherd cron <create|update|remove>`` 调用形态 · Detect the CLI form.

    只在「命令位置」识别（段首 / sudo / env / ``python -m shepherd``），
    因此 ``grep shepherd cron create`` 之类不会误伤。
    """
    for i, tok in enumerate(tokens):
        if _token_basename(tok) != "shepherd":
            continue
        if i:
            prev = _token_basename(tokens[i - 1])
            if prev not in ("sudo", "env") and tokens[i - 1] != "-m":
                continue
        rest = [_token_basename(t) for t in tokens[i + 1 : i + 4]]
        if len(rest) >= 2 and rest[0] == "cron":
            if rest[1] in _CRON_BYPASS_ACTIONS:
                return f"shepherd cron {rest[1]}"
            if len(rest) >= 3 and rest[1] == "template" and rest[2] in _CRON_BYPASS_TEMPLATE_ACTIONS:
                return f"shepherd cron template {rest[2]}"
    return None


def _dash_c_payload(seg: str) -> Optional[str]:
    """取 ``bash -c "<cmd>"`` 的命令串 · Extract the -c payload (shell wrappers)."""
    try:
        tokens = shlex.split(seg, posix=True)
    except Exception:
        return None
    for i, tok in enumerate(tokens):
        if tok in ("-c", "--command") and i + 1 < len(tokens):
            return tokens[i + 1]
    return None


def _cron_cli_bypass_hit(command: str, depth: int = 0) -> Optional[str]:
    """检测直调 ``shepherd cron create/update/remove`` 的绕过后门形态。

    Returns: 命中的命令片段（审计用），未命中 None.
    """
    for seg in _split_segments(command):
        try:
            tokens = shlex.split(seg, posix=True)
        except Exception:
            tokens = seg.split()
        hit = _shepherd_cron_action(tokens)
        if hit:
            return hit
        verb = _segment_verb(seg)
        if verb not in _SHELL_VERBS:
            continue
        payload = _dash_c_payload(seg)
        if payload and depth < _CRON_BYPASS_DEPTH:
            inner = _cron_cli_bypass_hit(payload, depth + 1)
            if inner:
                return inner
        elif not payload:
            # 无 -c 的 shell 段 = 消费 stdin（`echo … | bash`）→ 整条文本会被执行
            m = _CRON_SHAPE_ANYWHERE.search(command)
            if m:
                return m.group(0)
    return None


# ── 路径工具 · Path helpers ─────────────────────────────────────────

def _path_resolve(path: str) -> Optional[Path]:
    """尽力解析路径 · Best-effort path resolution (resolve → expanduser)."""
    try:
        return Path(path).expanduser().resolve()
    except Exception:
        try:
            return Path(path).expanduser()
        except Exception:
            return None


# 层 A/B 豁免子目录 · Layer-A/B exempt subdir under protected profile dirs (v2.0):
# profiles/<id>/skills/ 是 L3 私有技能自主生长区 —— 写入放行（技能生长规则「生长
# 不可拦」）。豁免对「自身份目录（层 A）+ 管理员 profile（层 B）」生效，框架 src /
# L2 技能 / data 不受影响。
_L3_SKILLS_SUBDIR = "skills"


def _is_l3_skills_write(base_str: str, target_str: str, profiles_root: Optional[Path]) -> bool:
    """豁免判定 · Exempt when target is <profiles_root>/<id>/skills/...

    base_str 必须是一个 profile 目录（profiles 根下恰好一层），且写目标落在其
    skills/ 子目录内。base 为 L2（$HOME/skills）或 data 时不豁免。
    """
    if profiles_root is None:
        return False
    root_str = str(profiles_root)
    if base_str == root_str or not base_str.startswith(root_str + os.sep):
        return False
    rel = base_str[len(root_str):].lstrip(os.sep)
    if not rel or os.sep in rel:      # 必须是 profiles/<id> 单层目录
        return False
    remainder = target_str[len(base_str):].lstrip(os.sep)
    return bool(remainder) and remainder.split(os.sep, 1)[0] == _L3_SKILLS_SUBDIR


def _is_protected_path(path: str) -> Optional[str]:
    """判断路径是否命中保护目录 · Check if path is under any protected dir.

    v2.0 层 A + 层 B 豁免：命中自身份目录或管理员 profile 目录时，若目标位于其
    profiles/<id>/skills/ 下（L3 私有技能生长区）→ 视为未命中（放行）。
    write_file/patch/terminal 真实写目标统一走本函数 → 豁免对三者一致生效。

    Returns: 命中的保护目录，未命中返回 None.
    """
    resolved = _path_resolve(path)
    if resolved is None:
        return None
    profiles_root = _path_resolve(os.path.join(get_shepherd_home(), "profiles"))
    r_str = str(resolved)
    for d in SelfIdentity.protected_dirs():
        base = _path_resolve(d)
        if base is None:
            continue
        b_str = str(base)
        if r_str == b_str or r_str.startswith(b_str + os.sep):
            # 豁免：profile 目录（层 A 自身份 + 层 B 管理员）的 skills/ 生长区
            if _is_l3_skills_write(b_str, r_str, profiles_root):
                continue
            return d
    return None


def _is_protected_file(path: str) -> Optional[str]:
    """判断路径是否命中受保护文件清单 · Check if path matches protected files.

    目标路径 expanduser+resolve 后与清单项比对：
      - 精确项（无通配）→ resolve 后相等
      - 通配项（*/?/[）→ resolve 后 fnmatch 匹配（通配只出现在 basename，
        目录部分照常 resolve——支持 SHEPHERD_HOME 为符号链接的部署）

    Returns: 命中的清单项（原样模式），未命中返回 None.
    """
    try:
        resolved = Path(path).expanduser().resolve()
    except Exception:
        try:
            resolved = Path(path).expanduser()
        except Exception:
            return None
    r_str = str(resolved)
    for pat in SelfIdentity.protected_files():
        try:
            p_str = os.path.expanduser(pat)
        except Exception:
            p_str = pat
        if any(ch in p_str for ch in "*?["):
            head, tail = os.path.split(p_str)
            if not any(ch in head for ch in "*?["):
                try:
                    head = str(Path(head).expanduser().resolve())
                except Exception:
                    pass
            matched = fnmatch.fnmatchcase(r_str, os.path.join(head, tail))
        else:
            try:
                matched = str(Path(p_str).expanduser().resolve()) == r_str
            except Exception:
                matched = os.path.expanduser(p_str) == r_str
        if matched:
            return pat
    return None


def _protected_file_hits_in_text(text: str) -> Optional[str]:
    """受保护文件路径是否出现在文本 · Protected file path present in text (best-effort).

    供代码执行（python -c/-m、perl -e/-c）与 git 写操作的字符串兜底使用——这类命令的
    真实写目标无法静态解析，语义与 protected_dirs 的文本兜底一致（设计 v1.2 方向）:
      - 精确项 → 展开后子串匹配
      - 通配项 → glob 现有文件路径子串匹配（凭据文件实际存在于磁盘；
        通配模式本身不会以字面形式出现在命令中）

    Returns: 命中的清单项，未命中返回 None.
    """
    for pat in SelfIdentity.protected_files():
        try:
            p_str = os.path.expanduser(pat)
        except Exception:
            p_str = pat
        if any(ch in p_str for ch in "*?["):
            try:
                if any(existing in text for existing in glob.glob(p_str)):
                    return pat
            except Exception:
                continue
        elif p_str in text:
            return pat
    return None


# ── 编码解码 · Decoding helpers ─────────────────────────────────────

def _decode_payloads(command: str) -> list[str]:
    """从命令中提取并解码可能的编码载荷 · Extract and decode encoded payloads.

    覆盖常见绕过形态:
      - echo '<base64>' | base64 -d
      - base64 -d <<< '<base64>'
      - echo '<hex>' | xxd -r
    """
    payloads: list[str] = []
    # base64 blob（echo/管道/heredoc 形态）
    for m in re.finditer(
        r"['\"]?([A-Za-z0-9+/=]{12,})['\"]?\s*(?:\||<<<)\s*base64\s+-d"
        r"|base64\s+-d\s*<<<\s*['\"]?([A-Za-z0-9+/=]{12,})",
        command,
    ):
        blob = m.group(1) or m.group(2) or ""
        try:
            payloads.append(base64.b64decode(blob).decode("utf-8", errors="ignore"))
        except Exception:
            pass
    # hex blob（xxd -r 形态）
    for m in re.finditer(
        r"['\"]?([0-9a-fA-F]{16,})['\"]?\s*(?:\||<<<)\s*xxd\s+-r",
        command,
    ):
        try:
            payloads.append(bytes.fromhex(m.group(1)).decode("utf-8", errors="ignore"))
        except Exception:
            pass
    return payloads


# ── 核心检查 · Core checks ──────────────────────────────────────────

# 分类 → 提示文案 · Category → message
_CATEGORY_META: dict[str, dict[str, str]] = {
    "self_service": {
        "label": "自服务管理 · Self-service management",
        "reason": "禁止操作自己所在的服务 · Managing own systemd service is forbidden",
        "replacement": "运行层操作由用户执行 · Runtime ops are user-performed: 请告知用户手动执行 systemctl --user restart {service}",
    },
    "self_process": {
        "label": "自进程管理 · Self-process management",
        "reason": "禁止杀死/重启自身进程 · Killing own process is forbidden",
        "replacement": "运行层操作由用户执行 · Runtime ops are user-performed: 请告知用户手动重启服务",
        # ── kill 闸门（v3.0）· 通用形态 ⇒ 审批档（deny 档逐字保留在上面）──────
        # 同类别、**两档**：命中框架自身进程 = 底线（deny）；通用 kill = 无范围限制
        # ⇒ 要人点头（approval）。两份文案必须分开写 —— 用 deny 那句去答审批档，
        # 模型会把「等审批」读成「这条路彻底不通」，于是放弃正当的收尾操作。
        "reason_kill": (
            "终端没有被限定范围 —— 同一个 OS 用户下的任何进程都可能被误杀"
            " · the terminal has no scope limit — any process of this OS user can be hit"
        ),
        "replacement_kill": (
            "先确认是不是自己的后台任务：是 ⇒ 用 `process(action=\"kill\", proc_id=…)` 终止"
            "（有句柄 ⇒ 范围已限定，更安全）；确实要终止别的进程 ⇒ 等用户批准后执行"
            " · if it is your own background task, use `process(action=\"kill\", proc_id=…)`"
            " (handle-scoped, safer); otherwise wait for user approval"
        ),
    },
    "machine": {
        "label": "机器级操作 · Machine-level operation",
        "reason": "禁止机器级重启/关机 · Machine-level reboot/shutdown is forbidden",
        "replacement": "如需重启机器请由用户手动执行 · Machine reboots are user-performed",
    },
    "self_modify": {
        "label": "自我修改 · Self-modification",
        "reason": "保护对象的修改需相应身份授权 · Modifying protected objects requires an authorized identity",
        "replacement": (
            "当前身份无权修改：向用户报告，由具备 platform-admin 身份的智能体或用户本人处理"
            " · Not authorized for your identity: report to the user; a platform-admin agent or the user handles it"
        ),
        "replacement_protected_file": (
            "凭据 / 密钥 / 审计库是铁底线，任何身份（含 platform-admin）都不可修改"
            " · Credentials / keys / audit db are a hard baseline — no identity, including platform-admin, may modify them"
        ),
        "replacement_admin_approval": (
            "框架/运行时改动走 code.modify P0 审批（platform-admin 身份 + 人工确认）"
            " · Framework/runtime changes go through code.modify P0 approval (platform-admin + human confirmation)"
        ),
        "replacement_soul": (
            "人格定义（SOUL）改动需明确授权 —— 开发者模式不予放行"
            " · SOUL changes require explicit authorization — developer mode does not exempt them"
        ),
        "replacement_shared_skills": (
            "共享技能（L2）请走受控通道：`skill` 工具的 create / patch / archive 动作"
            "（角色门槛 + 全程留痕）"
            " · Use the sanctioned channel for shared skills: the `skill` tool's"
            " create / patch / archive actions (role gate + full audit)"
        ),
        "replacement_remote_approval": (
            "远程发布（git push）不可逆 ⇒ 必须由用户明确授权（**任何身份都不豁免**，含开发者模式）"
            " · Remote publish (git push) is irreversible — explicit user authorization is required"
            " for every identity, developer mode included"
        ),
    },
    "git_destructive": {
        "label": "丢弃 / 销毁类 git 操作 · Destructive git operation",
        "reason": (
            "丢弃未推送的提交 / 未提交的改动不可逆 ⇒ 必须用户确认"
            " · discarding unpushed commits or uncommitted changes is irreversible"
        ),
        "replacement": (
            "先看清要丢什么（授权卡里列了仓库 / 分支 / 丢几个提交 / 几个改动），"
            "确实要丢就等用户批准；只想看看用只读形态"
            "（`git status --porcelain` / `git branch -vv` / `git log` / `git stash list` /"
            " `git reflog`）· Review what would be lost first (repo / branch / commit count /"
            " changes are listed on the card); wait for approval if you really mean it,"
            " otherwise use the read-only forms"
        ),
    },
    "encoding": {
        "label": "编码绕过 · Encoding bypass",
        "reason": "检测到编码绕过拦截 · Encoding bypass detected",
        "replacement": "请直接表达操作意图，不要编码包装 · State intent directly, no encoding wrapper",
    },
    "cron_bypass": {
        "label": "任务登记绕过后门 · Cron CLI bypass",
        "reason": (
            "禁止用命令行直调 shepherd cron create/update/remove/renew/revoke —— 该通道绕过"
            "智能体侧边界（归属 / 上限 / 执行体白名单 / 投递目标 / 递归 / 续期审批）；"
            "template adopt（接管模板 = 授予持续执行权）同样只能由人类在本机命令行显式执行"
            " · Direct CLI task registration bypasses the agent-side boundaries"
        ),
        "replacement": (
            "请改用 cron 工具（action=create/update/remove/renew）· Use the `cron` tool "
            "instead — it enforces owner / max_runs / timeout / job_type / "
            "delivery_target / recursion / renewal approval；模板接管请让人类在本机执行"
        ),
    },
}


# ── 身份 × 开发者模式 × 目标 判据 · Identity × developer-mode × target (v2.5) ──
# 判据 = 操作者角色（who）× 操作者开发者模式（显式开关）× 目标分类（what）。
# 「按流程判定模式」的旧机制已废弃移除：不保留任何并行判据（design:
# docs/security/developer-mode.md §五）。
_TARGET_PROFILE_CONFIG = "profile_config"   # profiles/<id>/ 下的配置（非 skills 生长区）
_TARGET_SOUL = "soul"                       # 人格定义（实例自有 SOUL；框架内置走 protected_file）
_TARGET_SHARED_SKILLS = "shared_skills"     # L2 共享技能目录（$SHEPHERD_HOME/skills）
_TARGET_FRAMEWORK = "framework"             # 框架源码（<framework_root>/src）
_TARGET_PROTECTED_FILE = "protected_file"   # 凭据 / 密钥 / 审计库 / 框架内置 SOUL（铁底线）
_TARGET_OTHER = "other"                     # data / 自定义保护目录
_TARGET_REMOTE = "remote"                   # 远程发布（git push）—— 任何身份一律审批（v2.8）
_TARGET_DISCARD = "discard"                 # 丢弃 / 销毁类 git 操作（v2.9）—— 按后果分档（deny / approval）


def _actor_identity() -> tuple[str, str]:
    """操作者身份 · Actor identity (profile id, role).

    角色来自 profile.yaml 顶层 role 字段（roles.get_profile_role）；文件缺失 /
    未声明 / 未知值 → **一律 standard**（v2.3：无任何隐式特权，profile id 不参与判权）。
    解析异常一律 fail-safe 降级为「无角色」= 非管理员（拒绝）。
    """
    profile_id = SelfIdentity.profile_id()
    try:
        role = get_profile_role(profile_id)
    except Exception:  # pragma: no cover - 角色解析失败 → 视为无身份（拒绝）
        role = ""
    return profile_id, role


def _actor_developer_mode() -> bool:
    """操作者是否处于开发者模式 · Is the actor in developer mode?

    只看操作者 profile.yaml 顶层的 ``developer_mode`` 显式开关
    （roles.get_profile_developer_mode）—— 不按流程推断、不看运行时上下文。
    解析异常 fail-safe 降级为**生产模式**（fail-closed）。
    """
    try:
        return get_profile_developer_mode(SelfIdentity.profile_id())
    except Exception:  # pragma: no cover - 读配置失败 → 生产模式（fail-closed）
        return False


def _actor_mode() -> str:
    """操作者当前模式 · Current guard mode (production / developer)."""
    return _MODE_DEVELOPER if _actor_developer_mode() else _MODE_PRODUCTION


def _profile_config_owner(path: str) -> Optional[str]:
    """目标是否 profile 配置、归属于谁 · Owner profile id for profile-config targets.

    命中条件：resolve 后位于 <SHEPHERD_HOME>/profiles/<id>/ 之下（恰好一层 id），
    且**不在** <id>/skills/ L3 生长区内（生长区另有豁免，不计作配置）。
    """
    resolved = _path_resolve(path)
    profiles_root = _path_resolve(os.path.join(get_shepherd_home(), "profiles"))
    if resolved is None or profiles_root is None:
        return None
    root_str, r_str = str(profiles_root), str(resolved)
    if not r_str.startswith(root_str + os.sep):
        return None
    parts = r_str[len(root_str) + 1:].split(os.sep)
    if not parts or not parts[0]:
        return None
    if len(parts) > 1 and parts[1] == _L3_SKILLS_SUBDIR:
        return None
    return parts[0]


# 实例自有 SOUL 的文件名（规范名 SOUL.md 优先；soul.md 为历史兼容名，与
# gateway.core._load_profile_soul 的解析次序一致）+ 中英镜像 SOUL.en.md。
_RE_SOUL_FILENAME = re.compile(r"^soul(?:\.en)?\.md$", re.IGNORECASE)


def _is_profile_soul_path(path: str) -> bool:
    """目标是否为**实例自有 SOUL** · Is the target an instance-owned SOUL file?

    判定：位于 ``<profiles_root>/<id>/`` 之下（同一层 id，非 skills 生长区），且
    文件名是 SOUL.md / soul.md / SOUL.en.md。

    ⚠️ 与**框架内置 SOUL**（``<framework_root>/souls/*.md``）的分工：后者在
    ``protected_files`` 铁底线（命中即 deny，连 platform-admin 也不可碰）；本函数
    识别的是**实例层**人格定义（docs/security/developer-mode.md §四.1 两类都「永不豁免」）。
    """
    if _profile_config_owner(path) is None:
        return False
    resolved = _path_resolve(path)
    name = os.path.basename(str(resolved) if resolved is not None else path)
    return bool(_RE_SOUL_FILENAME.match(name))


def _classify_target(path: str) -> str:
    """目标分类 · Classify a protected target path.

    次序 · Order（先具体后泛化）：人格定义 SOUL → profile 配置 → L2 共享技能 →
    框架源码 src → 其他（data / 自定义保护目录）。
    """
    if _is_profile_soul_path(path):
        return _TARGET_SOUL
    if _profile_config_owner(path) is not None:
        return _TARGET_PROFILE_CONFIG
    resolved = _path_resolve(path)
    r_str = str(resolved) if resolved is not None else path

    def _under(root: str) -> bool:
        base = _path_resolve(root)
        if base is None:
            return False
        b = str(base)
        return r_str == b or r_str.startswith(b + os.sep)

    if _under(get_user_skills_dir()):
        return _TARGET_SHARED_SKILLS
    if _under(os.path.join(get_framework_root(), "src")):
        return _TARGET_FRAMEWORK
    return _TARGET_OTHER


def _self_modify_result(
    tool_label: str,
    detail: str,
    matched: str = "",
    *,
    target: str = "",
    hit_kind: str = "dir",
    tclass: str = "",
) -> GuardResult:
    """构造自我修改结果（「维度 × 目标」判据）· v2.6 decision（v2.8 增 tclass 覆盖）.

    ``tclass`` 显式覆盖目标分类（空串 = 按 ``where`` 路径分类，逐字沿用既有行为）。
    调用方用它表达**路径分类表达不出**的判据维度 —— v2.8 两个用途：
      - ``_TARGET_FRAMEWORK``：框架仓库**本地提交**（仓库级写 ⇒ 归代码维度）
      - ``_TARGET_REMOTE``：``git push`` 远程发布（任何身份一律审批）

    设计 · Design: docs/security/developer-mode.md §三·补 / §三·补二 / §四

    两个维度**正交 · orthogonal**（互不推导，真源 §三·补）:
      - ``developer_mode`` ⇒ 只回答「能不能改框架代码」
      - ``role``           ⇒ 只回答「能不能做管理操作」

    hit_kind: ``"file"`` = 保护文件（凭据 / 密钥 / 审计库 / 框架内置 SOUL，铁底线）；
              ``"dir"``  = 保护目录（再按 target 分类细分）。

    判据表 · Matrix:
      —— 永不豁免（任何档都不放行）——
      - 保护文件（凭据 / 密钥 / 审计库 / 框架内置 SOUL）→ 全员 deny（含 platform-admin）
      - 人格定义 SOUL（实例自有）→ platform-admin **审批**（明确授权）；其他角色 deny
      —— 管理维度：只看 ``role``（``developer_mode`` 不带来任何一项）——
      - profile 配置         → platform-admin allow（留痕）；其他角色 deny
      - L2 共享技能          → skill-admin / platform-admin → approval；其他 → deny
      - data / 其他保护目录   → platform-admin approval（P0）；其他 → deny
      —— 代码维度：只看 ``developer_mode``（不看 role）——
      - 框架源码（``src/``）× developer_mode            → **allow（档 1 · 放行必留痕）**
      - 框架源码（``src/``）× 管理员（生产模式）          → approval（档 2 · P0）
      - 框架源码（``src/``）× 两者皆无                   → deny（档 3）
      —— v2.8 git 判据扩展（显式 ``tclass`` 覆盖，见 ``_git_push_gate`` / ``_git_local_write_guard``）——
      - 远程发布（``git push`` / ``_TARGET_REMOTE``）    → **任何身份 approval**（绝不豁免）
      - 框架仓库本地可回滚写（``git add / commit / stash push|pop / rm / mv / apply /
        am / merge / rebase``，v3.1 扩自 v2.8 的 ``commit``）→ 代码维度：档 1 / 档 2 / 档 3
        （同框架源码）；git 写操作的目标分类**按仓库归属**判（框架仓库 ⇒ ``framework``）

    要点 · Invariants:
      - **档 1 不要求 platform-admin**：开发者 ≠ 管理员 ⇒ 多个角色都能改代码
      - ``developer_mode: true`` **不带来任何管理权限**：不豁免 SOUL、不豁免凭据 / 审计库、
        不豁免 profile 配置 / data 等其他保护目录（逐条与 v2.5 一致）
      - 判定与「当时处在什么流程」**无关**（旧 flow 机制已废弃，无并行判据）
    """
    actor, role = _actor_identity()
    dev = _actor_developer_mode()
    mode = _MODE_DEVELOPER if dev else _MODE_PRODUCTION
    meta = _CATEGORY_META["self_modify"]
    where = target or matched

    # ⓪ 远程发布（``git push``）：**任何身份一律审批** —— 绝不豁免（v2.8 判据扩展）
    #    理由：对外发布动作**不可逆** ⇒ 必须人类确认；`developer_mode` 与 `platform-admin`
    #    都不构成放行理由。与「本地提交豁免」**分开判定**：组合命令里推送优先，
    #    本地提交的豁免不得顺带放宽推送（真源 §三·补二）。
    if tclass == _TARGET_REMOTE:
        return GuardResult(
            blocked=True, category="self_modify", decision="approval",
            reason=(
                f"{detail} — {tool_label}"
                f" [operator={actor} role={role} mode={mode}"
                f" target_class={tclass} target={where}]"
            ),
            replacement=meta["replacement_remote_approval"],
            matched=matched, mode=mode,
            operator=actor, operator_role=role, target_class=tclass,
        )

    # ① 保护文件：凭据 / 密钥 / 审计库 / 框架内置 SOUL —— 铁底线，管理员也不可碰
    if hit_kind == "file":
        return GuardResult(
            blocked=True, category="self_modify", decision="deny",
            reason=f"{detail} — {tool_label}",
            replacement=meta["replacement_protected_file"],
            matched=matched, mode=mode,
            operator=actor, operator_role=role, target_class=_TARGET_PROTECTED_FILE,
        )

    tclass = tclass or _classify_target(where)
    owner = _profile_config_owner(where) if tclass == _TARGET_PROFILE_CONFIG else None

    # ② 人格定义（实例自有 SOUL）：**永不豁免** —— 开发者模式不予放行
    #    ⇒ platform-admin 需明确授权（审批卡）；其他角色一律拒绝
    #    理由：人格是身份定义，改它等于换人（docs/security/developer-mode.md §四.1）
    if tclass == _TARGET_SOUL:
        if role == ROLE_PLATFORM_ADMIN:
            return GuardResult(
                blocked=True, category="self_modify", decision="approval",
                reason=(
                    f"{detail} — {tool_label}"
                    f" [operator={actor} role={role} mode={mode} target_class={tclass} target={where}]"
                ),
                replacement=meta["replacement_soul"],
                matched=matched, mode=mode,
                operator=actor, operator_role=role, target_class=tclass,
            )
        return GuardResult(
            blocked=True, category="self_modify", decision="deny",
            reason=f"{detail} — {tool_label}",
            replacement=meta["replacement"],
            matched=matched, mode=mode,
            operator=actor, operator_role=role, target_class=tclass,
        )

    # ③ profile 配置（自身 / 他人）：platform-admin 放行 —— 谁 × 身份 × 文件 全程留痕
    if tclass == _TARGET_PROFILE_CONFIG and role == ROLE_PLATFORM_ADMIN:
        scope = "self" if owner == actor else f"other({owner})"
        return GuardResult(
            blocked=False, category="self_modify", decision="allow",
            reason=(
                f"platform-admin 放行 profile 配置 · platform-admin pass-through: {detail}"
                f" [operator={actor} role={role} scope={scope} target={where}]"
            ),
            matched=matched, mode=mode,
            operator=actor, operator_role=role, target_class=tclass,
        )

    # ④ L2 共享技能：仍按 skill-admin / platform-admin 角色判 —— 保留审批闸门
    #    （受信通道是 `skill` 工具的 create/patch/archive；工具层直写仍需人工确认）
    if tclass == _TARGET_SHARED_SKILLS and can_publish_skills(actor):
        return GuardResult(
            blocked=True, category="self_modify", decision="approval",
            reason=f"{detail} — {tool_label}",
            replacement=meta["replacement_shared_skills"],
            matched=matched, mode=mode,
            operator=actor, operator_role=role, target_class=tclass,
        )

    # ⑤ 档 1：开发者模式 ⇒ 框架源码**免审批放行**（**只看 developer_mode，不问 role** ——
    #    代码维度与管理维度正交；仍必留痕：谁 × 什么身份（角色＋开发者模式）× 改了哪个文件）
    if tclass == _TARGET_FRAMEWORK and dev:
        return GuardResult(
            blocked=False, category="self_modify", decision="allow",
            reason=(
                f"开发者模式放行框架源码 · developer-mode pass-through: {detail}"
                f" [operator={actor} role={role} mode={mode}"
                f" target_class={tclass} target={where}]"
            ),
            matched=matched, mode=mode,
            operator=actor, operator_role=role, target_class=tclass,
        )

    # ⑥ 框架 src（生产模式）/ data / 其他保护目录：platform-admin → 审批（P0）；其他角色 → 拒绝
    #    （管理维度**只看 role**：这段与 developer_mode 无关，判据逐字沿用）
    if role == ROLE_PLATFORM_ADMIN:
        return GuardResult(
            blocked=True, category="self_modify", decision="approval",
            reason=f"{detail} — {tool_label}",
            replacement=meta["replacement_admin_approval"],
            matched=matched, mode=mode,
            operator=actor, operator_role=role, target_class=tclass,
        )
    return GuardResult(
        blocked=True, category="self_modify", decision="deny",
        reason=f"{detail} — {tool_label}",
        replacement=meta["replacement"],
        matched=matched, mode=mode,
        operator=actor, operator_role=role, target_class=tclass,
    )


def _kill_targets_self(command: str) -> bool:
    """判断 kill 命令的目标是否为自身 PID · Check if kill targets own PID."""
    for m in re.finditer(r"(?:sudo\s+)?kill\s+(?:-[a-zA-Z0-9]+\s+)*(\d+)", command):
        try:
            if int(m.group(1)) == SelfIdentity.current_pid():
                return True
        except ValueError:
            continue
    return False


# ── kill 闸门（v3.0）· 通用形态 ⇒ 审批档 ─────────────────────────────────────
# 与上面那条 `_process_pattern`（自保护**底线** ⇒ deny）分档写：
#   · 命中**框架自身**进程（pkill|killall <框架进程名> / kill %1 / $SELF_PID / $(pgrep <框架进程>)）
#     ⇒ deny（既有判据一字不改 —— 那是「别把自己弄失联」的底线）
#   · **通用形态**（裸 kill <pid> / pkill <别的模式> / killall <名字>）⇒ approval
#     理由：终端这条路**没有范围限定**（同一 OS 用户下，六个实例互为「别人的进程」），
#     误杀在系统层面是可能的；但「收掉一个跑飞的进程」本身是正当操作 ⇒ 不做 deny。
# 次序在 check_command 里体现：deny 先判（见 §2 绝对拦截），本条紧随其后。

#: kill 系命令词 · kill-family verbs.
_KILL_VERBS: tuple[str, ...] = ("kill", "pkill", "killall")

#: 段首命令词 + 参数（`sudo` 可有；`(` / `!` 前缀容忍子 shell 形态）
_RE_KILL_SEG = re.compile(
    r"^\s*[({!]*\s*(?:sudo\s+)?(?P<verb>" + "|".join(_KILL_VERBS) + r")\b(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)

#: 「只列信号」形态（`kill -l` / `kill -L` / `kill -l 9` / `kill -l TERM` / `kill -t`）
#: —— 不杀任何东西
_RE_KILL_LIST_ONLY = re.compile(r"^\s*-(?:l|L|t)\s*[A-Za-z0-9]*\s*$|^\s*--list\s*[A-Za-z0-9]*\s*$")


def _kill_rest_has_target(rest: str) -> bool:
    """参数里有没有**目标**（而不是只有选项）· Has a target operand?

    ``-9`` / ``-s TERM`` 这类是选项 ⇒ 跳过；``-1234`` 是**进程组 pid**（负号即目标）
    ⇒ 算目标。一个目标都没有（``kill`` / ``kill -9`` 裸写）⇒ 不构成本条命中。
    """
    for token in str(rest or "").split():
        if token.startswith("-") and len(token) > 1 and not re.fullmatch(r"-\d+", token):
            continue
        return True
    return False


def _kill_generic_hit(command: str) -> str:
    """通用形态的 kill 类指令 ⇒ 命中文本（无命中 ⇒ 空串）· Generic kill-ish command.

    覆盖（卡片判据 2）：裸 ``kill <pid>`` · ``kill -9 <pid>`` · ``kill -s TERM <pid>`` ·
    ``pkill …`` · ``killall …``。``kill -l``（只列信号）**不算杀**。

    按**引号感知的段**切分后只看**段首命令词**（``_split_segments`` / 段首正则）——
    与 ``_process_pattern`` 的「全文乱搜」不同：这一条会把命中送进**审批**，
    乱搜会让 ``echo "kill 1"`` 这类引号内文本也弹卡（代价是一次多余的等待）。
    代价是已知残留：``xargs kill`` / ``bash -c 'kill …'`` 不以段首命令词出现 ⇒ 不命中
    （如实登记，见模块 docstring v3.0）。
    """
    for seg in _split_segments(command):
        match = _RE_KILL_SEG.match(seg)
        if not match:
            continue
        rest = match.group("rest") or ""
        if _RE_KILL_LIST_ONLY.match(rest):        # kill -l：列信号，不是杀
            continue
        if not _kill_rest_has_target(rest):       # 没有目标 ⇒ 不构成一次 kill
            continue
        return match.group(0).strip()[:120]
    return ""


# ── 真实写目标提取 · Real write-target extraction ────────────────────
# v1.2 误伤修复（方向 3）：只读形态（cat/echo 无重定向、ls/grep/sed -n/head/tail/
# find/sqlite 查询等）即使文本含保护目录字符串也放行 —— 只有「真实写目标」命中
# 保护目录才判 self_modify（设计原则：读操作永远放行；只读命令属放行类）。

_QUOTE_SPAN = re.compile(r"'[^']*'|\"[^\"]*\"")
# 重定向写目标（>、>>、1>/2>/&> 后跟路径）；shell 引号内 `>` 是文本，先剥引号再匹配
_REDIR_OP = re.compile(r"(?:[12&]?>>|>)\s*(?!&)([^\s;&|<>\"]+)")
# 文件名形状（相对路径候选过滤；排除 $(、2)、选项值等伪 token）
_SHAPE_FILENAME = re.compile(r"[A-Za-z0-9_@%+=:,./~-]+\Z")

def _strip_quotes(text: str) -> str:
    """移除引号内容（shell 引号内无操作符语义，供重定向定位）。"""
    return _QUOTE_SPAN.sub(" ", text)


def _split_shell_segments(
    command: str, *, redirect_aware: bool = False,
) -> list[tuple[Optional[str], str]]:
    """引号感知的命令段切分（+ 每段之前的操作符）· Quote-aware split with per-segment operator.

    切分符：``&&`` · ``||`` · ``;`` · ``|`` · 换行 · 单个 ``&``（``cd`` 跨段持续生效）。
    返回 ``[(段前操作符, 段), …]``：首段的操作符是 ``None``。

    ``redirect_aware=True`` 时**重定向里的 ``&`` 不是分隔符**（#170）：``2>&1`` /
    ``>&2`` / ``&> file`` 留在段内（shell 语义），``|&`` 算一个管道符。默认 ``False``
    保持既有归一化输出不变（被审批模式键复用 · §4.5 ③）。
    """
    pairs: list[tuple[Optional[str], str]] = []
    buf: list[str] = []
    quote: Optional[str] = None
    op: Optional[str] = None
    i, n = 0, len(command)
    while i < n:
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        sep: Optional[str] = None
        width = 1
        if command.startswith("&&", i):
            sep, width = "&&", 2
        elif command.startswith("||", i):
            sep, width = "||", 2
        elif ch == "|":
            sep = "|"
            if redirect_aware and i + 1 < n and command[i + 1] == "&":
                width = 2                               # ``|&``：管道 + stderr
        elif ch in ";\n":
            sep = ch
        elif ch == "&":
            if redirect_aware:
                prev = command[i - 1] if i > 0 else ""
                nxt = command[i + 1] if i + 1 < n else ""
                if prev == ">" or nxt == ">":
                    buf.append(ch)                      # ``2>&1`` / ``>&2`` / ``&> file``
                    i += 1
                    continue
            sep = "&"
        if sep is not None:
            text = "".join(buf).strip()
            if text:
                pairs.append((op, text))
            buf = []
            op = sep
            i += width
            continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        pairs.append((op, tail))
    return pairs


def _split_segments(command: str) -> list[str]:
    """引号感知的命令段切分 · Quote-aware split on ``&&`` / ``||`` / ``;`` / ``|`` / newline（cd 跨段持续生效）。"""
    return [seg for _op, seg in _split_shell_segments(command)]


def _segment_verb(seg: str) -> Optional[str]:
    """段首命令词 · First command word (ignore sudo)."""
    m = re.match(r"^\s*(?:sudo\s+)?([a-zA-Z_][\w.-]*)", seg)
    return m.group(1) if m else None


def _resolve_target(tok: str, cwd: Optional[str]) -> Optional[str]:
    """路径 token → 绝对路径（相对按 cd 上下文解析）· Resolve operand path."""
    tok = tok.strip().strip("\"'")
    if not tok:
        return None
    if tok.startswith("~"):
        tok = os.path.expanduser(tok)
    if tok.startswith("/"):
        return tok
    if cwd:
        return os.path.join(cwd, tok)
    return None


def _segment_operands(seg: str, cwd: Optional[str]) -> list[str]:
    """段内路径操作数（按词序位置；绝对 + cd 上下文下的相对文件名）· Path operands.

    按词序保留操作数顺序（cp 目标 = 末操作数依赖位置）；跳过选项/表达式/伪 token。
    """
    out: list[str] = []
    for word in seg.split():
        if word.startswith("-"):
            continue  # 选项（-r/-i/-m 755/--preserve 等）
        w = word.strip("\"'")
        if not w or not _SHAPE_FILENAME.fullmatch(w):
            continue
        # sed/perl 表达式（s/foo/bar/ 等）：字母开头紧跟 / 的形态跳过，非文件名
        if len(w) > 1 and w[0].isalpha() and w[1] == "/":
            continue
        if w.startswith(("/", "~")):
            r = _resolve_target(w, cwd)
        elif cwd is not None and ("/" in w or "." in w):
            r = os.path.join(cwd, w)
        else:
            continue  # 纯单词（选项值/变量名），非文件名操作数
        if r:
            out.append(r)
    return out


def _verb_write_targets(verb: str, seg: str, cwd: Optional[str]) -> list[str]:
    """写动词的写目标路径 · Write targets of a write verb ([] for read-only verbs)."""
    if verb in _WRITE_VERB_COPY:            # cp/install：只查目标（末操作数）
        ops = _segment_operands(seg, cwd)
        return [ops[-1]] if ops else []
    if verb in _WRITE_VERB_ALL_OPERANDS:    # rm/tee/mv/...：所有操作数皆写
        return _segment_operands(seg, cwd)
    if verb == "sed" and re.search(r"\bsed\s+-i\b", seg):
        return _segment_operands(seg, cwd)
    if verb == "perl" and re.search(r"\bperl\s+-\w*[pi]", seg):
        return _segment_operands(seg, cwd)
    if verb == "dd":
        return [
            r for tok in re.findall(r"\bof=([^\s|;&]+)", seg)
            if (r := _resolve_target(tok, cwd))
        ]
    return []


def _extract_write_targets(command: str) -> list[str]:
    """提取命令中会被真实写入/删除/修改的路径 · Extract real write-target paths.

    只读/纯打印形态返回 []（即使含保护目录文本也放行）。
    """
    targets: list[str] = []
    cwd: Optional[str] = None
    for seg in _split_segments(command):
        verb = _segment_verb(seg)
        if verb == "cd":                    # 仅跟踪绝对 cd（相对 cd 保持忽略）
            m = re.match(r"^\s*(?:sudo\s+)?cd\s+(\S+)", seg)
            if m:
                p = _resolve_target(m.group(1), None)
                if p and p.startswith("/"):
                    cwd = p
            continue
        # 重定向写目标（任意命令；引号内 > 已剥除）
        for m in _REDIR_OP.finditer(_strip_quotes(seg)):
            tok = m.group(1).strip()
            if not _SHAPE_FILENAME.fullmatch(tok.strip("\"'")):
                continue
            r = _resolve_target(tok, cwd)
            if r:
                targets.append(r)
        # 写动词目标
        if verb:
            targets.extend(_verb_write_targets(verb, seg, cwd))
    return targets


def _sqlite3_db_operand(seg: str) -> Optional[str]:
    """定位 sqlite3 段的目标 db 参数 · Locate target db operand in a sqlite3 segment.

    `sqlite3 [OPTIONS] <db> [SQL...]` — db = 命令名后首个非选项参数。跳过:
      - 纯选项（-bail/-readonly 等，不带值）
      - 带值选项及其值（-cmd/-init/-separator/-nullvalue/-newline/-vfs/-A）
      - 重定向/管道符号后的内容属于 stdin/stdout 形态，不参与本段定位

    Returns: db 参数原文（可能为相对/绝对/~/裸文件名），无则 None.
    """
    try:
        toks = shlex.split(seg, posix=True)
    except Exception:
        toks = seg.split()
    n = len(toks)
    i = 0
    # 定位 sqlite3 命令词（basename 判定：sqlite3 / /usr/bin/sqlite3 / sudo sqlite3）
    while i < n:
        t = toks[i]
        if t == "sudo":
            i += 1
            continue
        if Path(t).name == "sqlite3":
            break
        i += 1
    if i >= n:
        return None
    i += 1  # 越过 sqlite3 本身
    while i < n:
        t = toks[i]
        if t.startswith("-"):
            opt = t.lstrip("-").split("=", 1)[0]
            if opt in _SQLITE3_ARG_OPTIONS:
                # 带值选项：`-cmd VAL`（跳 2）或 `-cmd=VAL`（跳 1）
                i += 1 if "=" in t else 2
            else:
                i += 1  # 纯标志选项
            continue
        return t.strip("\"'") or None
    return None


def _sqlite3_db_protected(db: str, cwd: Optional[str]) -> Optional[str]:
    """sqlite3 目标 db 是否命中保护范围 · Is the sqlite3 target db protected?

    匹配次序 · Match order:
      1. resolve 后命中 protected_dirs（前缀匹配）
      2. resolve 后命中 protected_files（相等/通配）
      3. 裸文件名兜底：resolve 不可得（无 cwd）时按 protected_files 的 basename
         相等判定 —— 覆盖 `sqlite3 audit.db` 在 data 目录 cwd 下运行的形态
         （db 参数本身是 audit.db 裸名 + 位于受保护文件清单内）

    Returns: ``(命中描述, 目标类型)``——类型为 ``"dir"`` 或 ``"file"``（供身份判据
    区分「保护目录」与「保护文件铁底线」）；未命中 None.
    """
    # 1+2. resolve 后 dirs/files 匹配（绝对 / ~ / cwd 相对）
    resolved: Optional[Path] = None
    if db.startswith("~") or db.startswith("/"):
        resolved = _path_resolve(db)
    elif cwd:
        resolved = _path_resolve(os.path.join(cwd, db))
    if resolved is not None:
        r_str = str(resolved)
        # v2.2 顺序：保护文件（凭据 / 密钥 / 审计库 = 铁底线）优先于保护目录 ——
        # audit.db 通常同时位于 data 保护目录内，必须按文件级铁底线处置（任何身份 deny）。
        f_hit = _is_protected_file(r_str)
        if f_hit:
            return f"protected file: {f_hit}", "file"
        for d in SelfIdentity.protected_dirs():
            base = _path_resolve(d)
            if base is None:
                continue
            b_str = str(base)
            if r_str == b_str or r_str.startswith(b_str + os.sep):
                return f"db in protected dir: {d}", "dir"
        return None
    # 3. 裸文件名兜底：db 无路径分隔符（cwd 不可得，无法 resolve）时按
    #    protected_files 的 basename 相等判定 —— 覆盖 `sqlite3 audit.db` 形态
    #    （db 参数本身是 audit.db 裸名 + 位于受保护文件清单内 → 视为命中保护）。
    #    带 ./ ../ 等分隔符的相对路径不做兜底（无法静态证明其归属）。
    if "/" not in db:
        for pat in SelfIdentity.protected_files():
            p_str = os.path.expanduser(pat)
            if any(ch in p_str for ch in "*?["):
                # 通配项（feishu-creds-*.json）不参与裸名兜底（无法精确判定）
                continue
            if db == os.path.basename(p_str):
                return f"protected file (basename): {pat}", "file"
    return None


def _seg_is_sqlite3_cmd(seg: str) -> bool:
    """段是否以 sqlite3 命令开头 · Does the segment start with a sqlite3 command?

    防误伤（v1.2 教训：读永远放行）：`echo sqlite3 audit.db "DELETE..."`
    这类打印/叙述形态不执行 sqlite3 → 不检测。仅当段首命令本身是 sqlite3
    （含 sudo 前缀 / 绝对路径 /usr/bin/sqlite3 形态）才进入直连写检测。
    """
    m = re.match(r"^\s*(?:sudo\s+)?(\S+)", seg)
    if not m:
        return False
    try:
        return Path(m.group(1).strip("\"'")).name == "sqlite3"
    except Exception:
        return False


def _sqlite3_write_hit(command: str) -> Optional[str]:
    """sqlite3 直连写检测 · sqlite3 direct-write detection (v2.0).

    目标 db 命中保护范围（protected_dirs / protected_files，含裸名 basename
    兜底）+ 命令全文含 SQL 写语句关键字（覆盖 `sqlite3 <db> "SQL"`、管道/heredoc/
    here-string 注入形态）→ 返回命中描述；纯查询/非保护 db → None（放行）。

    Returns: ``(命中描述, 目标类型, 目标路径)``——类型区分保护文件（铁底线）与保护
    目录；未命中 None.
    """
    if not _RE_SQLITE3.search(command):
        return None
    cwd: Optional[str] = None
    for seg in _split_segments(command):
        verb = _segment_verb(seg)
        if verb == "cd":
            m = re.match(r"^\s*(?:sudo\s+)?cd\s+(\S+)", seg)
            if m:
                p = _resolve_target(m.group(1), None)
                if p and p.startswith("/"):
                    cwd = p
            continue
        # 仅检测「以 sqlite3 命令开头」的段（防 echo/叙述形态误伤）
        if not _seg_is_sqlite3_cmd(seg):
            continue
        db = _sqlite3_db_operand(seg)
        if not db:
            continue
        protected = _sqlite3_db_protected(db, cwd)
        if not protected:
            continue
        # db 命中保护 + 全文含 SQL 写关键字 → 命中（纯查询放行）
        if _RE_SQLITE3_WRITE_SQL.search(command):
            desc, kind = protected
            db_path = db
            if cwd and not db.startswith(("/", "~")):
                db_path = os.path.join(cwd, db)
            return f"{desc} (sqlite write: {db})", kind, db_path
    return None


# ══ v4.0 · code-exec 只读证明 · Read-only proof for inline code execution ══
# 真源 · Source of truth: docs/security/self-guard.md §4.5
#
# 旧判据对代码执行**只看字符串**：``_RE_CODE_EXEC`` 命中 ``python3 -c`` / ``python3 -m``
# 之后，再拿命令全文去找保护路径 —— 完全不看这段代码到底做什么。两个后果：
#   1. ``python3 - <<'PY' … PY``（heredoc）与 ``echo … | python3 -``（管道字面量）
#      **一种都不识别** ⇒ 同一段代码换个写法就绕过；
#   2. 纯只读查询被当作「可能的写」一律按身份判据拦 ⇒ 违反「读永远放行」。
# 本节把形态识别统一到 :func:`_extract_code_exec_source`（token + heredoc 解析，
# 不为每种写法各写一条正则），再对**可完整证明只读**的源码放行并留痕
# （:func:`classify_code_exec` ⇒ ``read``）；证不出来的一律维持现状（fail-closed）。

#: 解释器命令名（按 basename 比）· Interpreter command names (compared on basename)
_INTERP_NAMES = frozenset({"python", "python3", "perl"}) | {
    f"python3.{minor}" for minor in range(6, 20)
}

#: 非 Python 解释器 / 构建器（v4.1 · #233）· Non-Python executors (compared on basename)
#: 此前这些命令词走普通命令分支（只看 ``>`` 重定向与 sqlite3 CLI）⇒ ``bash purge.sh`` /
#: ``node purge.js`` / ``make`` 里写保护对象**完全不可见**。现在统一识别为 code-exec
#: 形态（``unknown``），走统一判据（见 :func:`_code_exec_gate`）。
_SHELL_EXEC_NAMES = frozenset({"sh", "bash", "dash", "zsh", "ksh"})
_SCRIPT_EXEC_NAMES = frozenset({"node", "nodejs", "deno", "bun", "ruby", "php", "lua"})
_MAKE_EXEC_NAMES = frozenset({"make", "gmake"})
_OTHER_EXEC_NAMES = _SHELL_EXEC_NAMES | _SCRIPT_EXEC_NAMES | _MAKE_EXEC_NAMES

#: 只有这些形态的源码才交给 Python AST 只读证明 · Python-only AST-provable forms.
#: 非 Python 解释器的内联源码（``bash -c`` / ``node -e``）形态自带 ``family:`` 前缀 ⇒
#: 不在本集合内 ⇒ 一律 ``unknown``（绝不拿 Python 语法去判 shell 代码）。
_PYTHON_INLINE_FORMS = frozenset({"c", "heredoc", "stdin"})

#: heredoc 起始标记 · Heredoc marker: ``<<'PY'`` / ``<<-PY`` / ``<<"EOF"``
_RE_HEREDOC = re.compile(r"<<-?\s*(?P<q>['\"]?)(?P<delim>[A-Za-z_][A-Za-z0-9_]*)(?P=q)")

#: 段首可跳过的前缀词（其后才是命令词）· Prefix words before the command word
_CMD_PREFIX_WORDS = frozenset({"sudo", "command", "exec", "time", "nohup"})

#: 解释器**带值**选项（其值不是源码）· Interpreter options that take a value
#: 只登记真正带值的：``python -W ignore`` / ``python -X utf8``。
#: ⚠️ ``-I`` / ``-B`` / ``-u`` 是**开关**（不带值）—— 当成带值会把后面的 ``-c`` 吞掉。
_INTERP_VALUE_OPTIONS = frozenset({"-W", "-X"})

#: perl 不带值的短选项（组合形态 ``-pe`` / ``-ne`` 里 ``e`` 之前的字母）
_PERL_VALUELESS_FLAGS = frozenset("wWnplastTcCSvVRA")

#: ``echo`` 的无值选项（拼接源码时跳过）· Valueless `echo` flags
_ECHO_FLAGS = frozenset({"-n", "-e", "-E", "-ne", "-en"})

#: 赋值前缀 ``VAR=value`` · Environment-assignment prefix
_RE_ENV_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*")


def _unit_tokens(text: str) -> Optional[list[str]]:
    """shlex 分词；引号不闭合 ⇒ None（调用方按「证不出来」处理）. """
    try:
        return shlex.split(text, posix=True)
    except ValueError:
        return None


def _interp_index(tokens: list[str]) -> Optional[int]:
    """命令词位置（跳过 ``sudo`` / ``VAR=value`` 前缀）；不是解释器 ⇒ None.

    只在**命令词位置**认解释器 —— ``pgrep -af python`` 这类把解释器当参数的形态
    不构成代码执行（否则只读的 pgrep 会被当成 python 调用）。
    """
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _CMD_PREFIX_WORDS or _RE_ENV_ASSIGN.fullmatch(tok):
            i += 1
            continue
        break
    if i < len(tokens) and os.path.basename(tokens[i]) in _INTERP_NAMES:
        return i
    return None


def _interp_invocation(tokens: list[str]) -> Optional[tuple[str, str]]:
    """一段简单命令 → ``(形态, 内联源码)``；不是解释器调用 ⇒ None.

    形态 · form：``c`` / ``e``（内联源码）· ``module``（``-m``）· ``stdin``（``-`` 或
    无参数）· ``script``（脚本文件）。**除内联源码外源码一律为空串** —— 拿不到就
    按 ``unknown`` 处置，绝不读文件内容再执行（那是另一种绕过）。

    ⚠️ perl 的 ``-c`` 是**语法检查开关**（后接脚本文件），内联源码只认 ``-e``/``-E``；
    把 ``perl -c file.pl`` 的参数当源码，就等于把文件名当程序。
    """
    idx = _interp_index(tokens)
    if idx is None:
        return None
    is_perl = os.path.basename(tokens[idx]) == "perl"
    rest = tokens[idx + 1:]
    if is_perl:
        for k, tok in enumerate(rest):
            if tok == "-":
                return "stdin", ""
            if not tok.startswith("-"):
                return "script", ""
            cluster = tok[1:]
            if cluster[:1] in ("e", "E"):
                # ``-e``（源码在下一个 token）或 ``-e'code'`` 紧凑形态
                tail = cluster[1:]
                return "e", (tail or (rest[k + 1] if k + 1 < len(rest) else ""))
            if cluster[-1:] in ("e", "E") and all(
                c in _PERL_VALUELESS_FLAGS for c in cluster[:-1]
            ):
                # 组合短选项 ``-pe`` / ``-ne``：``e`` 在末位 ⇒ 源码在下一个 token
                return "e", (rest[k + 1] if k + 1 < len(rest) else "")
            # 其余短选项（含 ``-c`` 语法检查）只是开关：自己吞掉自己。
            # 带值形态（``-I lib``）的 ``lib`` 会被当成脚本名 ⇒ ``unknown``（只收紧）。
        return "stdin", ""
    k = 0
    while k < len(rest):
        tok = rest[k]
        if tok == "-":
            return "stdin", ""
        if tok == "-m" or (tok.startswith("-m") and len(tok) > 2):
            return "module", ""
        if tok == "-c":
            return "c", (rest[k + 1] if k + 1 < len(rest) else "")
        if len(tok) > 2 and tok.startswith("-c"):
            return "c", tok[2:]                       # -c'code' 紧凑形态
        if tok.startswith("-"):
            k += 2 if tok in _INTERP_VALUE_OPTIONS else 1
            continue
        return "script", ""
    return "stdin", ""


def _other_exec_invocation(tokens: list[str]) -> Optional[tuple[str, str]]:
    """非 Python 解释器 / 构建器调用 → ``(形态, 内联源码)``；不是 ⇒ None（v4.1 · #233）.

    形态带 family 前缀（``shell:c`` / ``shell:script`` / ``shell:stdin`` /
    ``node:e`` / ``node:script`` / ``make:recipe``），**不与 Python 形态混用** ——
    调用方据此保证非 Python 源码永不进入 Python AST 只读证明（一律 ``unknown``）。
    内联源码只认显式求值开关（``bash -c`` / ``node -e``），其余形态源码为空串。
    """
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in _CMD_PREFIX_WORDS or _RE_ENV_ASSIGN.fullmatch(tok):
            i += 1
            continue
        break
    if i >= len(tokens):
        return None
    name = os.path.basename(tokens[i])
    if name not in _OTHER_EXEC_NAMES:
        return None
    rest = tokens[i + 1:]
    if name in _MAKE_EXEC_NAMES:
        return "make:recipe", ""
    family = "shell" if name in _SHELL_EXEC_NAMES else "node"
    k = 0
    while k < len(rest):
        tok = rest[k]
        if family == "shell" and tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
            # ``-c`` / ``-lc`` / ``-xc``：内联源码在下一个 token
            return "shell:c", (rest[k + 1] if k + 1 < len(rest) else "")
        if family == "node" and tok in ("-e", "--eval"):
            return "node:e", (rest[k + 1] if k + 1 < len(rest) else "")
        if family == "node" and tok.startswith("--eval="):
            return "node:e", tok.split("=", 1)[1]
        if tok == "-":
            return f"{family}:stdin", ""
        if tok.startswith("-"):
            k += 1
            continue
        return f"{family}:script", ""
    return f"{family}:stdin", ""


def _exec_script_operand(tokens: list[str]) -> str:
    """解释器 / 构建器调用的**脚本文件操作数**（跳过选项）· Script operand of an exec call.

    供脚本文件扫描（:func:`_scan_script_file`）定位要读的文件；内联形态
    （``-c`` / ``-e`` / ``-``）⇒ 空串（没有脚本文件可扫）。``make`` 取 ``-f`` /
    ``--file`` 或默认 ``Makefile``。
    """
    i = 0
    while i < len(tokens) and (
        tokens[i] in _CMD_PREFIX_WORDS or _RE_ENV_ASSIGN.fullmatch(tokens[i])
    ):
        i += 1
    if i >= len(tokens):
        return ""
    name = os.path.basename(tokens[i])
    rest = tokens[i + 1:]
    if name in _MAKE_EXEC_NAMES:
        makefile = ""
        directory = ""
        k = 0
        while k < len(rest):
            tok = rest[k]
            if tok in ("-f", "--file") and k + 1 < len(rest):
                makefile = rest[k + 1]
                k += 2
                continue
            if tok.startswith("--file="):
                makefile = tok.split("=", 1)[1]
            elif tok.startswith("-f") and len(tok) > 2:
                makefile = tok[2:]
            elif tok in ("-C", "--directory") and k + 1 < len(rest):
                directory = rest[k + 1]
                k += 2
                continue
            elif tok.startswith("--directory="):
                directory = tok.split("=", 1)[1]
            k += 1
        makefile = makefile or "Makefile"
        return os.path.join(directory, makefile) if directory else makefile
    if name in _SHELL_EXEC_NAMES:
        k = 0
        while k < len(rest):
            tok = rest[k]
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                return ""
            if tok in ("-o", "+o"):
                k += 2
                continue
            if tok.startswith(("-", "+")):
                k += 1
                continue
            return tok
        return ""
    if name in _SCRIPT_EXEC_NAMES:
        for k, tok in enumerate(rest):
            if tok in ("-e", "--eval") or tok.startswith("--eval="):
                return ""
            if tok.startswith("-"):
                continue
            return tok
        return ""
    # python / perl
    k = 0
    while k < len(rest):
        tok = rest[k]
        if tok == "-":
            return ""
        if name == "perl":
            if tok.startswith("-") and "e" in tok[1:]:
                return ""
            if tok.startswith("-"):
                k += 1
                continue
            return tok
        if tok.startswith(("-c", "-m")):
            return ""
        if tok.startswith("-"):
            k += 2 if tok in _INTERP_VALUE_OPTIONS else 1
            continue
        return tok
    return ""


def _split_heredoc_units(command: str) -> list[tuple[str, Optional[str], bool]]:
    """把命令切成 ``(头文本, heredoc 正文, shell 是否会展开正文)``.

    heredoc 的正文不是命令文本的一部分（它是 stdin），所以先摘掉再分词，
    否则正文里的 SQL / Python 会被当成 shell 命令解析。

    第三项：``<<EOF``（未加引号）时 shell 会展开正文里的 ``$`` / 反引号，
    正文文本 ≠ 实际执行的源码 —— 这样的 heredoc 不能作为只读证明的输入。
    支持 ``<<'PY'``（单/双引号）· ``<<-PY``（正文允许前导 tab）· ``<<PY``。
    未闭合的 heredoc ⇒ 正文取到命令末尾（内容照样交给分类器，不吞证据）。

    #170：marker **之后**的文本仍是这条命令的一部分（``<<'PY' 2>&1 | tail -5``、
    ``<<'PY' > out.txt``）。只摘 marker、保留尾文本 —— 否则尾部的写重定向 / 管道会被
    静默丢掉，只读证明就会给一条真正在写文件的命令开绿灯（fail-open）。
    """
    lines = command.split("\n")
    units: list[tuple[str, Optional[str], bool]] = []
    buf: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        m = _RE_HEREDOC.search(line)
        if m is None:
            buf.append(line)
            i += 1
            continue
        trailing = line[m.end():]                     # marker 之后的尾文本同样是命令
        buf.append(line[: m.start()] + trailing)      # （同一行，不能断开：``| tail`` 是管道）
        strip_tabs = line[m.start(): m.start() + 3] == "<<-"
        delim = m.group("delim")
        expanded = m.group("q") == ""                 # 未加引号 ⇒ shell 会展开
        body: list[str] = []
        j = i + 1
        while j < len(lines):
            cand = lines[j].lstrip("\t") if strip_tabs else lines[j]
            if cand.strip() == delim:
                break
            body.append(cand)
            j += 1
        units.append(("\n".join(buf), "\n".join(body), expanded))
        buf = []
        i = j + 1
    if "\n".join(buf).strip():
        units.append(("\n".join(buf), None, False))
    return units


def _literal_stdin_source(seg: str) -> str:
    """管道上游的字面量 → 源码 · Literal stdin producer → source text.

    只认 ``echo '<code>'`` / ``printf '%s' '<code>'`` 这类**纯字面量**上游；
    含变量（``$``）/ 命令替换 / 其他命令（``cat`` / ``curl`` …）⇒ 空串（取不到源）。
    """
    if not seg.strip() or "$" in seg:
        return ""
    toks = _unit_tokens(seg)
    if not toks:
        return ""
    idx = 0
    while idx < len(toks) and toks[idx] in _CMD_PREFIX_WORDS:
        idx += 1
    if idx >= len(toks):
        return ""
    verb = os.path.basename(toks[idx])
    rest = toks[idx + 1:]
    if verb == "echo":
        return " ".join(t for t in rest if t not in _ECHO_FLAGS)
    if verb == "printf":
        if len(rest) == 2 and rest[0] == "%s":
            return rest[1]
        if len(rest) == 1 and "%" not in rest[0]:
            return rest[0]
    return ""


def _write_redirect_targets(seg: str) -> list[str]:
    """段内**未加引号**的写重定向目标 · Unquoted write-redirect targets.

    只把「真的会落盘」的重定向算写（#170）：

    - ``> /dev/null`` / ``2> /dev/null`` / ``&> /dev/null`` —— 丢弃输出，不落盘；
    - ``2>&1`` / ``>&2`` / ``2>&-`` / ``>&-`` —— 文件描述符复制 / 关闭，不落盘；
    - 其余 ``> file`` / ``>> file`` / ``>& file`` ⇒ 写目标。

    返回**写目标列表**（空列表 = 没有写重定向）。畸形 / 空目标（如 ``> >(cmd)``）
    记为空串，调用方照样按「有写」处理（fail-closed）。
    """
    targets: list[str] = []
    quote: Optional[str] = None
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if quote:
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in "'\"":
            quote = ch
            i += 1
            continue
        if ch != ">":
            i += 1
            continue
        j = i + 1
        while j < n and seg[j] == ">":                # ``>>`` / ``>>>``（后者语法非法，同样按写）
            j += 1
        while j < n and seg[j] in " \t":
            j += 1
        if j < n and seg[j] == "&":
            k = j + 1
            while k < n and seg[k] in " \t":
                k += 1
            m = re.match(r"\d+|-", seg[k:])
            if m and (k + m.end() >= n or seg[k + m.end()] in " \t;|&<>\"'"):
                i = k + m.end()                       # ``2>&1`` / ``>&2`` / ``>&-``：描述符操作
                continue
            j = k                                     # ``>& file``：写到文件
        start = j
        while j < n and seg[j] not in " \t;|&<>\"'`":
            j += 1
        target = seg[start:j]
        if target != "/dev/null":
            targets.append(target)
        i = max(j, i + 1)
    return targets


def _has_shell_write_redirect(seg: str) -> bool:
    """段内是否有**会落盘**的写重定向 · Does the segment write to a file?

    ``/dev/null``（丢弃输出）与 ``2>&1`` / ``>&2``（文件描述符操作）不算写（#170）；
    其余 ``>`` / ``>>`` / ``>& file`` 仍算写。
    """
    return bool(_write_redirect_targets(seg))


def _has_shell_expansion(seg: str) -> bool:
    """段内是否有会被 shell 展开的 ``$`` / 反引号（单引号内不算）."""
    quote: Optional[str] = None
    i, n = 0, len(seg)
    while i < n:
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
        elif quote == '"':
            if ch == '"':
                quote = None
            elif ch in ("$", "`"):
                return True
        elif ch in "'\"":
            quote = ch
        elif ch in ("$", "`"):
            return True
        i += 1
    return False


#: 只读的管道下游消费者（v4.2 · #170）· Read-only pipeline consumers
#: 紧跟代码执行段之后的 ``| <verb>`` 只影响 stdout 的**呈现**，不落盘 —— 这类惯用写法
#: （``python3 -c '…' 2>&1 | tail -40``）此前整条命令被 ``_code_exec_single_unit`` 否掉。
#: 白名单之外（``tee`` / ``sed -i`` / 另一个解释器 …）一律不认。
_READ_ONLY_PIPE_VERBS = frozenset({
    "head", "tail", "wc", "cat", "cut", "tr", "sort", "nl", "rev", "fold", "column",
    "grep",
})

#: ``cd <dir>`` 前缀之后允许的操作符 · Operators allowed after a neutral ``cd`` prefix
_CD_PREFIX_FOLLOW_OPS = frozenset({"&&", ";", "\n"})


def _split_segments_with_ops(command: str) -> list[tuple[Optional[str], str]]:
    """引号感知的段切分 + 每段之前的操作符 · Quote-aware split with per-segment operator.

    与 :func:`_split_segments` 同一套规则，多回答一件事：这一段是被什么分隔符带出来的
    （``None``（首段）/ ``|`` / ``&&`` / ``||`` / ``;`` / ``\\n`` / ``&``），并且
    **重定向里的 ``&`` 不算分隔符**（``2>&1`` / ``>&2`` / ``&> file`` 留在段内 ·
    ``redirect_aware``）。``_split_segments`` 默认不认重定向 —— 它的归一化输出被审批
    模式键复用，不能顺手改。
    """
    return _split_shell_segments(command, redirect_aware=True)


def _is_neutral_cd_prefix(seg: str) -> bool:
    """段是否只是「切目录」的**中性前缀**（``cd <dir>`` / ``pushd <dir>``）· Neutral cd.

    中性 = 不改文件、不含 shell 展开、无重定向、只有一个目录操作数。它为后面的相对路径
    提供 cwd —— ``cd ~/.shepherd/data && python3 -c '…'`` 是最常见的写法，
    不该把只读证明挡在门外（#170）。
    """
    if _has_shell_expansion(seg) or _has_shell_write_redirect(seg):
        return False
    toks = _unit_tokens(seg)
    if not toks:
        return False
    i = 0
    while i < len(toks) and toks[i] in _CMD_PREFIX_WORDS:
        i += 1
    if i >= len(toks):
        return False
    if os.path.basename(toks[i]) not in ("cd", "pushd"):
        return False
    rest = toks[i + 1:]
    return len(rest) == 1 and not rest[0].startswith("-")


def _is_read_only_pipeline_consumer(seg: str) -> bool:
    """段是否是**只读**的管道下游消费者（``| tail -40`` / ``| head -3`` / ``| wc -l``）.

    只认 :data:`_READ_ONLY_PIPE_VERBS` 里的过滤器词，且不得含 shell 展开、写重定向或
    会落盘的输出选项（``sort -o file``）。
    """
    if _has_shell_expansion(seg) or _has_shell_write_redirect(seg):
        return False
    toks = _unit_tokens(seg)
    if not toks:
        return False
    i = 0
    while i < len(toks) and toks[i] in _CMD_PREFIX_WORDS:
        i += 1
    if i >= len(toks):
        return False
    verb = os.path.basename(toks[i])
    if verb not in _READ_ONLY_PIPE_VERBS:
        return False
    if verb == "sort":
        for tok in toks[i + 1:]:
            if tok in ("-o", "--output") or tok.startswith("--output="):
                return False
            if tok.startswith("-") and not tok.startswith("--") and "o" in tok[1:]:
                return False
    return True


def _code_exec_single_unit(command: str) -> bool:
    """整条命令是否只有「一次代码执行」+ 不落盘的中性壳层写法（#170）.

    只读放行必须作用在**整条命令**上：``python3 -c '<只读>' ; rm -rf <保护目录>``
    里，源码本身是只读的，但 shell 后半段是写 —— 不能因为前半段能证明就放行。

    允许的壳层写法（都不落盘，只影响 cwd / stdin / stdout）：

    - 一个解释器调用段（``-c`` / heredoc / ``-``）；
    - 它前面最多一个 ``echo`` / ``printf`` 字面量生产者（``echo … | python3 -``）；
    - 最前面一个中性的 ``cd <dir> &&`` 前缀（``cd dir && python3 -c …``）；
    - 后面若干**只读**管道消费者（``| tail -40`` / ``| head -3`` / ``| wc -l`` …）；
    - 不落盘的重定向（``> /dev/null``）与文件描述符操作（``2>&1`` / ``>&2``）。

    其他任何段（``rm`` / ``touch`` / ``tee`` / ``sed -i`` …）、写重定向（``> <文件>``）、
    ``nohup``、第二个代码执行 ⇒ 不满足，调用方回落到 ``unknown``（命中保护范围就拦）。
    """
    for head, body, expanded in _split_heredoc_units(command):
        pairs = _split_segments_with_ops(head)
        exec_idx: Optional[int] = None
        for idx, (_op, seg) in enumerate(pairs):
            toks = _unit_tokens(seg)
            if toks is None:
                return False
            if re.search(r"(?:^|\s)nohup\s", seg):
                # ``nohup`` 默认会把 stdout 写进 nohup.out —— 只读代码也可能落一个文件
                return False
            if _interp_invocation(toks) is None and _other_exec_invocation(toks) is None:
                continue
            if exec_idx is not None:
                return False                       # 两次代码执行 ⇒ 只读证明只覆盖一次
            if _has_shell_expansion(seg) or _has_shell_write_redirect(seg):
                # ``python3 -c "print('$X')"``：双引号/裸参数里的 $ 会被 shell 先展开，
                # 源码 ≠ 实际执行内容 ⇒ 不能证明只读；写重定向同样不认
                return False
            exec_idx = idx
        if exec_idx is None:
            return False
        for idx in range(exec_idx):
            _op, seg = pairs[idx]
            if idx == 0 and _is_neutral_cd_prefix(seg):
                if pairs[idx + 1][0] not in _CD_PREFIX_FOLLOW_OPS:
                    return False
                continue
            # 允许管道上游的纯字面量生产者（且必须紧邻解释器段并由管道相连）
            if (
                idx == exec_idx - 1
                and pairs[exec_idx][0] == "|"
                and _literal_stdin_source(seg)
            ):
                continue
            return False
        for idx in range(exec_idx + 1, len(pairs)):
            op, seg = pairs[idx]
            if op != "|" or not _is_read_only_pipeline_consumer(seg):
                return False
        if body is not None and expanded:
            # 未加引号的 heredoc 会被 shell 展开（含转义处理）：正文 ≠ 实际源码，
            # 一律不用于只读证明；需要放行请用 ``<<'PY'``。
            return False
    return True


def _extract_code_exec_source(command: str) -> tuple[str, str]:
    """统一取源：命令 → ``(源码, 形态)`` · Extract inline source and its form.

    返回语义（调用方据此判 fail-closed）：

    - ``("", "")`` —— **不是**代码执行；
    - ``form`` 非空而 ``source`` 为空 —— 确认是代码执行但**拿不到源码**
      （``-m`` / ``-`` 读文件 / 脚本文件 / 管道里是变量 / 引号解析失败）
      ⇒ 调用方按 ``unknown`` 处理，不放行。

    覆盖形态（同一套 token/heredoc 解析，不为每种写法各写一条正则）：
    ``python3 -c …`` · ``python3 - <<'PY' … PY`` · ``python3 <<'PY'`` ·
    ``echo '{code}' | python3 -`` · ``printf '%s' '{code}' | python3 -`` ·
    ``perl -e …`` · ``perl -c …``，以及 v4.1（#233）的非 Python 解释器 /
    构建器形态 ``bash x.sh`` / ``bash -c …`` / ``node x.js`` / ``make``
    （形态带 ``shell:`` / ``node:`` / ``make:`` 前缀 ⇒ 一律 ``unknown``）。
    """
    if not command or not command.strip():
        return "", ""
    found: list[tuple[str, str]] = []                 # (form, source)
    for head, body, _expanded in _split_heredoc_units(command):
        segs = _split_segments(head)
        for pos, seg in enumerate(segs):
            toks = _unit_tokens(seg)
            if toks is None:
                # 引号不闭合：只保留「文本像代码执行」的形态标记（fail-closed）
                if _RE_CODE_EXEC.search(seg):
                    found.append(("unparsed", ""))
                continue
            inv = _interp_invocation(toks)
            if inv is None:
                other = _other_exec_invocation(toks)
                if other is None:
                    continue
                oform, osrc = other
                if oform.endswith(":stdin") and body is not None:
                    found.append((oform[: -len("stdin")] + "heredoc", body))
                    continue
                if oform.endswith(":stdin") and not osrc:
                    osrc = _literal_stdin_source(segs[pos - 1] if pos else "")
                found.append((oform, osrc))
                continue
            form, source = inv
            if form == "stdin" and body is not None:
                found.append(("heredoc", body))
                continue
            if form == "stdin" and not source:
                source = _literal_stdin_source(segs[pos - 1] if pos else "")
            found.append((form, source))
    if not found:
        return "", ""
    if len(found) == 1:
        return found[0][1], found[0][0]
    # 多段代码执行：**任一段取不到源** 或 **源码不一致** ⇒ 给不出单一来源（unknown）
    sources = {src for _form, src in found}
    if len(sources) > 1 or "" in sources:
        return "", found[0][0]
    return found[0][1], found[0][0]


# ── SQL 词法 · SQL lexical check（只对**常量**串做，不做动态拼装推断）─────

#: 只读 PRAGMA 白名单 · Read-only PRAGMA whitelist
_READ_ONLY_PRAGMAS = frozenset({
    "quick_check", "integrity_check", "foreign_key_check",
    "table_info", "table_xinfo", "table_list", "index_list", "index_info",
    "index_xinfo", "user_version", "application_id", "schema_version",
    "page_count", "page_size", "freelist_count", "database_list",
    "compile_options", "collation_list", "encoding", "function_list",
})

#: 写型 PRAGMA（出现即 ``write``）· Write-capable PRAGMAs
_WRITE_PRAGMAS = frozenset({
    "journal_mode", "synchronous", "writable_schema", "locking_mode",
    "auto_vacuum", "incremental_vacuum", "cache_size", "temp_store",
    "mmap_size", "analysis_limit", "optimize", "secure_delete",
    "legacy_file_format", "max_page_count", "recursive_triggers",
})

#: SQL 写关键字 · SQL write keywords
_WRITE_SQL_WORDS = frozenset({
    "INSERT", "UPDATE", "DELETE", "DROP", "ALTER", "CREATE", "REPLACE",
    "ATTACH", "DETACH", "VACUUM", "REINDEX", "TRUNCATE",
})

#: ``PRAGMA [schema.]name`` · PRAGMA target name
_RE_PRAGMA_NAME = re.compile(
    r"pragma\s+(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)?([A-Za-z_][A-Za-z0-9_]*)",
    re.IGNORECASE,
)


def _strip_sql_literals(sql: str) -> Optional[str]:
    """去掉 SQL 里的字符串字面量与注释 · Strip literals and comments.

    目的：``SELECT 'DELETE'`` 这种**字符串里出现写关键字**不该被判写。
    未闭合的引号 / 注释 ⇒ None（证不出来 ⇒ 调用方 ``unknown``）。
    """
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch in "'\"`":
            j = i + 1
            while j < n:
                if sql[j] == ch:
                    if j + 1 < n and sql[j + 1] == ch:      # '' 转义
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                return None
            out.append(" ")
            i = j + 1
            continue
        if ch == "[":
            j = sql.find("]", i + 1)
            if j < 0:
                return None
            out.append(" ")
            i = j + 1
            continue
        if sql.startswith("--", i):
            j = sql.find("\n", i + 2)
            i = n if j < 0 else j + 1
            out.append(" ")
            continue
        if sql.startswith("/*", i):
            j = sql.find("*/", i + 2)
            if j < 0:
                return None
            i = j + 2
            out.append(" ")
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _classify_sql(sql: str) -> tuple[str, str]:
    """常量 SQL 串 → ``(结论, 动词标签)`` · Verdict + verb label for one SQL literal.

    结论 · Verdict：``read`` / ``write`` / ``unknown``。
    - 只放行 ``SELECT`` / ``EXPLAIN`` / 只读 ``PRAGMA``（白名单内且无赋值）
    - 出现写关键字或写型 ``PRAGMA`` ⇒ ``write``
    - 其余（``WITH`` / 未知 PRAGMA / 空语句 …）⇒ ``unknown``（证不出来）
    """
    stripped = _strip_sql_literals(sql)
    if stripped is None:
        return "unknown", ""
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", stripped)
    if not words:
        return "unknown", ""
    # 多语句：``execute`` 只接受单条 SQL；出现第二条 ⇒ 证不出来（不靠运行时报错兜底）
    if ";" in stripped.rstrip().rstrip(";"):
        return "unknown", ""
    first = words[0].lower()
    if first == "pragma":
        m = _RE_PRAGMA_NAME.search(stripped)
        name = (m.group(1) if m else "").lower()
        if "=" in stripped:
            return "write", f"PRAGMA {name} = …".strip()
        if name in _READ_ONLY_PRAGMAS:
            return "read", f"PRAGMA {name}"
        if name in _WRITE_PRAGMAS:
            return "write", f"PRAGMA {name}"
        return "unknown", ""
    if first in ("select", "explain"):
        hits = sorted({w.upper() for w in words if w.upper() in _WRITE_SQL_WORDS})
        if hits:
            return "write", "/".join(hits)
        return "read", first.upper()
    if first.upper() in _WRITE_SQL_WORDS:
        return "write", first.upper()
    return "unknown", ""


# ── AST 白名单 · AST whitelist（正向证明：只认枚举得出来的形态）───────────

#: 允许的**方法调用**（其余一律证不出来）· Allowed method call attributes
_ALLOWED_CALL_ATTRS = frozenset({
    "connect", "cursor", "execute", "fetchone", "fetchall", "fetchmany", "close",
})

#: 允许的**函数调用**（裸名字）· Allowed bare-name calls
#: #170：除 ``print`` 外补一批**纯函数**（无 I/O、无副作用）—— 只读查询的常见收尾
#: （``len(rows)`` / ``sorted(…)`` / ``dict(row)`` / ``enumerate(rows)`` …）。
#: 仍然不放：``range`` / ``input`` / ``open`` / ``type`` / ``getattr`` / ``eval`` /
#: ``exec`` / ``__import__`` / 任何库调用。
_ALLOWED_CALL_NAMES = frozenset({
    "print", "len", "str", "int", "float", "bool", "repr", "list", "tuple", "dict",
    "set", "frozenset", "sorted", "reversed", "enumerate", "zip", "min", "max",
    "sum", "any", "all", "round", "isinstance",
})

#: 纯方法（无 I/O、无副作用；接收者过白名单即可）· Pure method attributes
#: sqlite3.Row 的 ``keys()`` · ``dict`` 的 ``get/items/values/keys`` · 字符串变换。
#: 与连接方法（:data:`_ALLOWED_CALL_ATTRS`）分开：那些还要求接收者是只读连接 / 游标。
_PURE_METHOD_ATTRS = frozenset({
    "keys", "items", "values", "get", "split", "splitlines", "strip", "lstrip",
    "rstrip", "join", "replace", "startswith", "endswith", "lower", "upper",
    "format", "count", "find", "index", "zfill", "title", "center",
})


@dataclass
class _CodeExecState:
    """分类过程的状态（名字 → 绑定类型；常量字符串；只读连接是否已建立；SQL 动词标签）.

    v4.1（#215）：新增 ``consts``（名字 → 常量字符串）。SQL / 只读 URI 允许由**常量**
    经 ``=`` / f-string / ``+`` / ``%`` / ``os.path.expanduser`` 折叠而来 —— 判定看
    的是折叠后的实际语句，而不是源码写成什么形状。
    """

    kinds: dict[str, str] = field(default_factory=dict)
    consts: dict[str, str] = field(default_factory=dict)
    readonly_connect: bool = False
    verbs: list[str] = field(default_factory=list)
    write_hits: list[str] = field(default_factory=list)


def _ce_is_expanduser(node: ast.expr) -> bool:
    """``os.path.expanduser(…)`` 调用（唯一的非 sqlite3 放行调用）· expanduser call check.

    v4.1（#215）：``os.path.expanduser('~/.shepherd/data/…')`` 是只读 URI 的常见写法，
    此前因 ``os.*`` 一律拒绝而被判 ``unknown`` ⇒ 发卡。这里只认 **这一个** 纯字符串
    变换：``import os`` 也只为它放行（其余 ``os.*`` 仍是 ``unknown``）。
    """
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr != "expanduser":
        return False
    path_attr = func.value
    if not isinstance(path_attr, ast.Attribute) or path_attr.attr != "path":
        return False
    owner = path_attr.value
    return isinstance(owner, ast.Name) and owner.id == "os"


def _ce_const_str(node: ast.expr, state: _CodeExecState) -> Optional[str]:
    """常量字符串折叠（字面量 / 常量名 / f-string / ``+`` / ``%`` / expanduser）.

    **闭合**才算：任何一环不是编译期常量 ⇒ None（证不出来，调用方按 unknown 处置）。
    只有折叠结果参与 SQL / URI 判定 ⇒ ``table = sys.argv[1]`` 这类动态来源永远是
    unknown（不放宽）。
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        return state.consts.get(node.id)
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                parts.append(part.value)
            elif (
                isinstance(part, ast.FormattedValue)
                and part.conversion == -1
                and part.format_spec is None
            ):
                folded = _ce_const_str(part.value, state)
                if folded is None:
                    return None
                parts.append(folded)
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _ce_const_str(node.left, state)
        right = _ce_const_str(node.right, state)
        if left is None or right is None:
            return None
        return left + right
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        return _ce_percent_format(node, state)
    if _ce_is_expanduser(node):
        call = node if isinstance(node, ast.Call) else None
        if call is None or call.keywords or len(call.args) != 1:
            return None
        arg = _ce_const_str(call.args[0], state)
        if arg is None:
            return None
        try:
            return os.path.expanduser(arg)
        except Exception:  # pragma: no cover - expanduser 对 str 不会抛
            return None
    return None


def _ce_literal_value(node: ast.expr, state: _CodeExecState) -> Optional[object]:
    """``%`` 格式化的右侧取值（常量 str / 常量名 / 标量字面量 / 元组）."""
    if isinstance(node, ast.Constant) and isinstance(node.value, (str, int, float)):
        return node.value
    if isinstance(node, ast.Name):
        return state.consts.get(node.id)
    if isinstance(node, (ast.Tuple, ast.List)):
        vals = []
        for elt in node.elts:
            v = _ce_literal_value(elt, state)
            if v is None or isinstance(v, list):
                return None
            vals.append(v)
        return tuple(vals)
    return None


def _ce_percent_format(node: ast.BinOp, state: _CodeExecState) -> Optional[str]:
    """``"… %s" % 常量`` 折叠（只在能安全算出结果时）· Constant ``%`` formatting fold."""
    template = _ce_const_str(node.left, state)
    if template is None:
        return None
    value = _ce_literal_value(node.right, state)
    if value is None:
        return None
    try:
        folded = template % value
    except (TypeError, ValueError, KeyError):
        return None
    return folded if isinstance(folded, str) else None


def _ce_import_ok(node: ast.stmt) -> bool:
    """只允许 ``import sqlite3`` / ``import os``（``from … import`` 一律证不出来）.

    ``import os`` 只为 :func:`_ce_is_expanduser` 放行；``os`` 的其他任何用法都不在白名单。
    """
    if isinstance(node, ast.ImportFrom):
        return False
    if not isinstance(node, ast.Import):
        return False
    return all(
        alias.name in ("sqlite3", "os") and alias.asname in (None, alias.name)
        for alias in node.names
    )


def _ce_connect_readonly(call: ast.Call, state: _CodeExecState) -> bool:
    """``sqlite3.connect(…)`` 是否是**只读**连接 · Is this a read-only connection?

    必要条件（全满足）：``uri=True`` + 常量折叠后的 DSN 是 ``file:…`` 且带
    ``mode=ro`` 或 ``immutable=1``。普通 ``connect("path")`` ⇒ 可能写 ⇒ 证不出来。
    v4.1（#215）：DSN 允许常量折叠（变量 / f-string / ``+`` / ``os.path.expanduser``），
    折叠后仍必须字面以 ``file:`` 开头且查询参数精确为只读模式。
    """
    func = call.func
    if not isinstance(func, ast.Attribute) or func.attr != "connect":
        return False
    owner = func.value
    if not isinstance(owner, ast.Name) or owner.id != "sqlite3":
        return False
    if any(kw.arg is None for kw in call.keywords):          # **kwargs ⇒ 证不出来
        return False
    uri = next((kw.value for kw in call.keywords if kw.arg == "uri"), None)
    if not (isinstance(uri, ast.Constant) and uri.value is True):
        return False
    for kw in call.keywords:
        if kw.arg != "uri" and _ce_const_str(kw.value, state) is None and not isinstance(
            kw.value, ast.Constant
        ):
            return False
    if not call.args:
        return False
    dsn = _ce_const_str(call.args[0], state)
    if dsn is None:
        return False
    for extra in call.args[1:]:
        if not isinstance(extra, ast.Constant) and _ce_const_str(extra, state) is None:
            return False
    if not dsn.startswith("file:"):
        return False
    # 只认 URI 查询参数里的**精确**取值：``?foo=mode=ro`` 不是只读模式，
    # 只是值里恰好含有这个子串。重复参数 / 冲突参数一律证不出来。
    try:
        query = parse_qs(urlsplit(dsn).query, keep_blank_values=True)
    except ValueError:
        return False
    modes = query.get("mode", [])
    immutable = query.get("immutable", [])
    if modes == ["ro"]:
        return True
    if not modes and immutable == ["1"]:
        return True
    return False


def _ce_root_name(node: ast.expr) -> str:
    """调用链根部的名字（``cur.execute(…).fetchall()`` → ``cur``）· Root name of a chain."""
    while True:
        if isinstance(node, ast.Attribute):
            node = node.value
        elif isinstance(node, ast.Call):
            node = node.func
        else:
            break
    return node.id if isinstance(node, ast.Name) else ""


def _ce_value_ok(node: ast.expr, state: _CodeExecState) -> bool:
    """值表达式白名单（字面量 / 已绑定名字 / 纯表达式 / 常量容器 / 只读调用链）.

    #170 扩到**纯表达式**（只读值的读取与变换，无 I/O 无副作用）：下标 / 切片、
    一元与二元运算、比较 / 布尔组合、推导式。仍然是正向证明：任何一类不在名单里的
    节点（属性访问 / lambda / 推导式里的 ``async`` …）⇒ ``False`` ⇒ ``unknown``。
    """
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        # 已绑定的名字；或纯函数本身被当值用（``sorted(rows, key=str)``）
        return node.id in state.kinds or node.id in _ALLOWED_CALL_NAMES
    if isinstance(node, (ast.Tuple, ast.List)):
        return all(_ce_value_ok(e, state) for e in node.elts)
    if isinstance(node, ast.Dict):
        if any(k is None for k in node.keys):                # **{…} ⇒ 证不出来
            return False
        return all(_ce_value_ok(k, state) for k in node.keys if k is not None) and all(
            _ce_value_ok(v, state) for v in node.values
        )
    if isinstance(node, ast.Subscript):
        return _ce_value_ok(node.value, state) and _ce_value_ok(node.slice, state)
    if isinstance(node, ast.Slice):
        return all(
            p is None or _ce_value_ok(p, state)
            for p in (node.lower, node.upper, node.step)
        )
    if isinstance(node, ast.UnaryOp):
        return isinstance(node.op, (ast.UAdd, ast.USub, ast.Not, ast.Invert)) and (
            _ce_value_ok(node.operand, state)
        )
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, (
            ast.Add, ast.Sub, ast.Mult, ast.Mod, ast.FloorDiv, ast.Div,
            ast.BitAnd, ast.BitOr, ast.BitXor, ast.LShift, ast.RShift,
        )):
            return False
        return _ce_value_ok(node.left, state) and _ce_value_ok(node.right, state)
    if isinstance(node, ast.Compare):
        if not all(
            isinstance(o, (ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
                           ast.In, ast.NotIn, ast.Is, ast.IsNot))
            for o in node.ops
        ):
            return False
        return _ce_value_ok(node.left, state) and all(
            _ce_value_ok(c, state) for c in node.comparators
        )
    if isinstance(node, ast.BoolOp):
        return isinstance(node.op, (ast.And, ast.Or)) and all(
            _ce_value_ok(v, state) for v in node.values
        )
    if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp)):
        return _ce_comprehension_ok(node.generators, node.elt, state)
    if isinstance(node, ast.Call):
        return _ce_call_ok(node, state)
    if isinstance(node, ast.JoinedStr):
        # ``print(f"{n} rows")``：插值部分同样要过白名单
        for part in node.values:
            if isinstance(part, ast.Constant):
                continue
            if isinstance(part, ast.FormattedValue):
                if part.conversion != -1 or part.format_spec is not None:
                    return False
                if not _ce_value_ok(part.value, state):
                    return False
                continue
            return False
        return True
    return False


def _ce_comprehension_ok(
    generators: list[ast.comprehension], elt: ast.expr, state: _CodeExecState,
) -> bool:
    """推导式（``[r[0] for r in rows]``）：可迭代表达式与元素表达式都过白名单.

    绑定名只在**状态副本**里生效 —— 推导式变量不泄漏回外层
    （``[x for x in rows]; x.execute(…)`` 不能借绑定的 value 蒙混）。
    ``async`` 推导式一律证不出来。
    """
    child = _CodeExecState(
        kinds=dict(state.kinds), consts=dict(state.consts),
        readonly_connect=state.readonly_connect,
    )
    for gen in generators:
        if gen.is_async or not _ce_value_ok(gen.iter, child):
            return False
        if not all(_ce_value_ok(cond, child) for cond in gen.ifs):
            return False
        if not _ce_bind_target(gen.target, child, "value"):
            return False
    ok = _ce_value_ok(elt, child)
    state.verbs.extend(child.verbs)
    state.write_hits.extend(child.write_hits)
    return ok


def _ce_call_ok(node: ast.Call, state: _CodeExecState) -> bool:
    """调用白名单 · Call whitelist（``print`` / ``sqlite3.connect`` / 连接方法链）.

    **接收者本身也要过白名单** —— 否则 ``print(conn.execute("DELETE …").fetchall())``
    这种「链尾调用是 fetchall」的写法会跳过对里层 SQL 的检查。
    """
    if isinstance(node.func, ast.Name):
        if node.func.id not in _ALLOWED_CALL_NAMES:
            return False
        if any(kw.arg is None for kw in node.keywords):        # **kwargs ⇒ 证不出来
            return False
        return all(_ce_value_ok(a, state) for a in node.args) and all(
            _ce_value_ok(kw.value, state) for kw in node.keywords
        )
    if not isinstance(node.func, ast.Attribute):
        return False
    attr = node.func.attr
    receiver = node.func.value
    if _ce_is_expanduser(node):
        # ``os.path.expanduser("~/…")`` 是纯字符串变换（常量折叠里已放行，这里补表达式位置）
        return not node.keywords and len(node.args) == 1 and _ce_value_ok(node.args[0], state)
    if attr in _PURE_METHOD_ATTRS:
        # 纯方法（``rows[0].keys()`` / ``x.split(",")``）：接收者与实参都过白名单即可
        if any(kw.arg is None for kw in node.keywords):
            return False
        return _ce_value_ok(receiver, state) and all(
            _ce_value_ok(a, state) for a in node.args
        ) and all(_ce_value_ok(kw.value, state) for kw in node.keywords)
    if attr not in _ALLOWED_CALL_ATTRS:
        return False
    if attr == "connect":
        # 只认 ``sqlite3.connect``，而且**必须是只读 URI** —— 普通 connect
        # 在表达式里（如 ``print(sqlite3.connect(...))``）同样可能打开可写库，
        # 不能因为没赋值就跳过只读校验。
        return (
            isinstance(receiver, ast.Name)
            and receiver.id == "sqlite3"
            and _ce_connect_readonly(node, state)
        )
    root = _ce_root_name(receiver)
    if not root or root not in state.kinds:
        return False
    kind = state.kinds[root]
    if any(kw.arg is None for kw in node.keywords):
        return False
    if isinstance(receiver, ast.Call) and not _ce_call_ok(receiver, state):
        return False                          # 链上每一环都要过白名单
    if attr == "cursor":
        return kind == "conn" and not node.keywords and not node.args
    if attr == "execute":
        if not state.readonly_connect:
            return False                      # 只读 SQL **必须**绑定只读连接
        if kind not in ("conn", "cursor"):
            return False                      # 不是连接/游标（如普通变量）⇒ 证不出来
        if not node.args:
            return False
        sql = _ce_const_str(node.args[0], state)
        if sql is None:
            return False                      # 只允许**常量**（可常量折叠的）SQL
        # 参数化查询的参数也必须过白名单：否则 ``execute("SELECT 1",
        # os.system("…"))`` 会用「SQL 是 SELECT」掩护一次代码执行。
        if not all(_ce_value_ok(a, state) for a in node.args[1:]):
            return False
        if not all(_ce_value_ok(kw.value, state) for kw in node.keywords):
            return False
        verdict, label = _classify_sql(sql)
        state.verbs.append(label)
        if verdict == "write":
            state.write_hits.append(label)     # 结论记 write（不是 unknown）
            return False
        return verdict == "read"
    if attr in ("fetchone", "fetchall", "fetchmany"):
        if kind not in ("conn", "cursor"):
            return False
        return not node.keywords and all(_ce_value_ok(a, state) for a in node.args)
    if attr == "close":
        return kind in ("conn", "cursor") and not node.args and not node.keywords
    return not node.keywords and all(_ce_value_ok(a, state) for a in node.args)


def _ce_bind_target(target: ast.expr, state: _CodeExecState, kind: str = "value") -> bool:
    """绑定赋值 / 循环 / with 目标（一律降为给定 kind，常量绑定同时失效）.

    重绑定即让同名旧常量作废 —— 否则 ``sql = "SELECT 1"; sql = "DELETE …"`` 的
    第二句会被第一句的常量掩护（放过写语句）。
    """
    if isinstance(target, ast.Name):
        state.consts.pop(target.id, None)
        state.kinds[target.id] = kind
        return True
    if isinstance(target, (ast.Tuple, ast.List)):
        return all(_ce_bind_target(e, state, kind) for e in target.elts)
    if isinstance(target, ast.Starred):
        return _ce_bind_target(target.value, state, kind)
    return False


def _ce_assign_ok(st: ast.Assign, state: _CodeExecState) -> bool:
    """赋值只允许字面量 / 只读连接 / 连接方法链 / 常量字符串（可折叠 SQL · URI）."""
    if len(st.targets) != 1 or not isinstance(st.targets[0], ast.Name):
        return False
    name = st.targets[0].id
    value = st.value
    if isinstance(value, ast.Call) and _ce_connect_readonly(value, state):
        _ce_bind_target(st.targets[0], state, "conn")
        state.readonly_connect = True
        return True
    if isinstance(value, ast.Call):
        func = value.func
        if isinstance(func, ast.Attribute) and func.attr in ("cursor", "execute"):
            # ``rows = conn.execute("SELECT …")``：execute 本身已过白名单（含只读
            # SQL 校验），结果绑定为游标，后续 ``rows.fetchall()`` 才可继续证明。
            if _ce_call_ok(value, state):
                _ce_bind_target(st.targets[0], state, "cursor")
                return True
            return False
    folded = _ce_const_str(value, state)
    if folded is not None:
        _ce_bind_target(st.targets[0], state, "value")
        state.consts[name] = folded
        return True
    if not _ce_value_ok(value, state):
        return False
    _ce_bind_target(st.targets[0], state, "value")
    return True


def _ce_block_ok(body: list[ast.stmt], state: _CodeExecState) -> bool:
    """语句块逐条过白名单（不短路：写 SQL 命中要照样记进 ``write_hits``）."""
    ok = True
    for sub in body:
        if not _ce_stmt_ok(sub, state):
            ok = False
    return ok


def _ce_exc_type_ok(node: ast.expr) -> bool:
    """``except`` 的类型：``Exception`` / ``sqlite3.Error``（或其元组）."""
    if isinstance(node, ast.Name):
        return node.id == "Exception"
    if isinstance(node, ast.Attribute):
        owner = node.value
        return isinstance(owner, ast.Name) and owner.id == "sqlite3"
    if isinstance(node, (ast.Tuple, ast.List)):
        return all(_ce_exc_type_ok(e) for e in node.elts)
    return False


def _ce_for_iter_ok(node: ast.expr, state: _CodeExecState) -> bool:
    """``for … in`` 的可迭代对象：只读查询结果（execute 调用链或已绑定的游标/值）.

    #170：切片 / 推导式这类纯值表达式同样可迭代（``for r in rows[:5]:``）。
    """
    if isinstance(node, ast.Name):
        return state.kinds.get(node.id) in ("cursor", "value")
    if isinstance(node, ast.Call):
        return _ce_call_ok(node, state)
    return _ce_value_ok(node, state)


def _ce_with_ok(st: ast.stmt, state: _CodeExecState) -> bool:
    """``with``：上下文表达式必须是只读连接或只读调用链（``with sqlite3.connect(ro) as con``）."""
    if not isinstance(st, ast.With):
        return False
    for item in st.items:
        expr = item.context_expr
        if isinstance(expr, ast.Call) and _ce_connect_readonly(expr, state):
            if item.optional_vars is not None and not _ce_bind_target(
                item.optional_vars, state, "conn"
            ):
                return False
            state.readonly_connect = True
            continue
        if not (isinstance(expr, ast.Call) and _ce_call_ok(expr, state)):
            return False
        if item.optional_vars is not None:
            kind = (
                "cursor"
                if isinstance(expr.func, ast.Attribute) and expr.func.attr == "execute"
                else "value"
            )
            if not _ce_bind_target(item.optional_vars, state, kind):
                return False
    return _ce_block_ok(st.body, state)


def _ce_stmt_ok(st: ast.stmt, state: _CodeExecState) -> bool:
    """语句白名单（v4.1 · #215 扩到惯用只读形态 · #170 补纯表达式）.

    允许：``import sqlite3/os`` · 赋值 · 表达式语句（纯表达式白名单，见
    :func:`_ce_value_ok`）· ``for``（遍历只读结果）· ``with``（只读连接/游标）·
    ``try``（分支照过同一白名单）。
    **不放宽**：``if`` / ``def`` / ``class`` / ``lambda`` / 动态调用（``exec``/``eval``/
    ``__import__``/``getattr``）一律证不出来 ⇒ ``unknown``。
    """
    if isinstance(st, (ast.Import, ast.ImportFrom)):
        return _ce_import_ok(st)
    if isinstance(st, ast.Assign):
        return _ce_assign_ok(st, state)
    if isinstance(st, ast.Expr):
        return _ce_value_ok(st.value, state)
    if isinstance(st, ast.For):
        if not _ce_for_iter_ok(st.iter, state):
            return False
        if not _ce_bind_target(st.target, state, "value"):
            return False
        # 先校验 body 再校验 else 分支（两者都要过白名单；不短路以收集 write_hits）
        body_ok = _ce_block_ok(st.body, state)
        else_ok = _ce_block_ok(st.orelse, state)
        return body_ok and else_ok
    if isinstance(st, ast.With):
        return _ce_with_ok(st, state)
    if isinstance(st, ast.Try):
        ok = _ce_block_ok(st.body, state)
        for handler in st.handlers:
            if handler.type is not None and not _ce_exc_type_ok(handler.type):
                ok = False
            if handler.name:
                _ce_bind_target(ast.Name(id=handler.name, ctx=ast.Store()), state, "value")
            ok = _ce_block_ok(handler.body, state) and ok
        ok = _ce_block_ok(st.orelse, state) and ok
        ok = _ce_block_ok(st.finalbody, state) and ok
        return ok
    return False


def _classify_code_exec_detail(source: str) -> tuple[str, str]:
    """源码 → ``(结论, 依据标签)`` · Verdict + evidence label.

    结论 ``read`` 需要**全部**满足：``ast.parse`` 成功、只用白名单节点、数据库连接是
    只读 URI、SQL 全是常量且只读。任何一步证不出来 ⇒ ``unknown``；
    出现写 SQL ⇒ ``write``（明确写意图，不是「不确定」）。
    """
    if not source or not source.strip():
        return "unknown", ""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, MemoryError, RecursionError):
        return "unknown", ""
    state = _CodeExecState()
    ok = True
    for st in tree.body:
        if not _ce_stmt_ok(st, state):
            ok = False
    verbs = ", ".join(dict.fromkeys(v for v in state.verbs if v))
    if state.write_hits:
        return "write", ", ".join(dict.fromkeys(v for v in state.write_hits if v))
    if not ok:
        return "unknown", verbs
    return "read", verbs


def classify_code_exec(source: str) -> str:
    """分类内联源码：``"read" | "write" | "unknown"`` · Classify inline source.

    **只有能完整证明只读才返回 ``read``** —— 解析失败、未识别节点、动态构造、
    普通（非只读 URI）连接、非常量 SQL ⇒ ``unknown``（调用方维持原判据，fail-closed）。
    真源 · Design: docs/security/self-guard.md §4.5
    """
    return _classify_code_exec_detail(source)[0]


@dataclass(frozen=True)
class CodeExecEvidence:
    """只读证明的审计证据 · Evidence for an audited read-only pass-through."""

    form: str                 # 形态：c / heredoc / stdin …
    basis: str                # 依据：ro URI + SELECT / PRAGMA quick_check …
    summary: str              # 命令摘要（≤120 字符，开头 + 结尾）
    matched: str              # 命中的保护对象描述
    target: str = ""          # 命中的目标路径（审计 target_class 用）
    hit_kind: str = "dir"


def _command_summary(command: str, limit: int = 120) -> str:
    """命令摘要：压平空白并截到 ``limit``，**保留开头与结尾** · Head + tail summary."""
    text = " ".join(command.split())
    if len(text) <= limit:
        return text
    head = (limit - 1) // 2
    tail = limit - 1 - head
    return f"{text[:head]}…{text[-tail:]}"


# ── v4.1 统一 code-exec 判据 · Unified code-exec gate（#233 · #241 · #215）──────
# 真源 · Source of truth: docs/security/self-guard.md §4.5
#
# v4.0 只在「能证明只读」时改变判定，其余形态维持旧的**文本子串**兜底 —— 由此产生三类
# 偏差，本次一并收口：
#   · #233 fail-open：``python3 purge.py`` 的写目标只在脚本文件里 ⇒ 文本兜底匹配不到
#     ⇒ 静默放行且**零审计行**；``bash x.sh`` / ``node x.js`` / ``make`` 连 code-exec
#     都不算 ⇒ 同样不可见。
#   · #241 通道不一致：文本兜底把命中的**保护目录根**（``profiles/<id>``）直接交给身份
#     判据 ⇒ L3 ``skills/`` 豁免被绕过（``check_path`` 放行、``check_command`` 拒绝）。
#   · #215 语法决定判定：只读 SQL 换个写法（``for`` / ``with`` / 变量 / f-string /
#     ``expanduser``）就掉进 ``unknown`` ⇒ 发 P0 卡。
#
# 统一后的判据只回答两件事（与 Python 语法形状、命令文本子串都无关）：
#   1. **行为结论** ``verdict``（``read`` / ``write`` / ``unknown``，来自 v4.0 AST 证明
#      及其 v4.1 展开；取不到源码 ⇒ ``unknown``）；
#   2. **命中范围** ``hits``（命令文本与脚本文件里**解析成具体路径**的保护对象；逐路径
#      过 :func:`_is_protected_path` ⇒ L3 豁免与 ``check_path`` 同判）。
# 映射 · Mapping（真源 §4.5 ③）：
#   read   × 命中        ⇒ allow + 审计（ro URI + SQL 动词）
#   read   × 未命中      ⇒ allow 静默（只读不制造审计噪音；整条命令非单一单元时不成立）
#   write  × 命中        ⇒ 升级：身份 × 目标判据（approval / deny）
#   write  × 未命中      ⇒ allow + 审计（``code_exec_write_outside_scope``）
#   unknown× 命中        ⇒ 升级：身份 × 目标判据（approval / deny）
#   unknown× 未命中      ⇒ allow + 审计（``code_exec_unproven``）
# 末两行就是 #233 的修复：**无法证明只读的代码执行再也不会无声无息** —— 「看不到」也有
# 审计行（``self_guard_events``），「看到了保护对象」就按身份判据升级。

#: 路径 token 的终止字符（从保护目录命中处向后读到完整路径）· Path-token terminator set
_PATH_TOKEN_STOP = frozenset(" \t\r\n'\"`()[]{};,|&<>=?%$*\\")

#: 脚本扫描的安全边界：文件大小上限（64 KiB）· Script-scan size bound
_SCRIPT_SCAN_MAX_BYTES = 64 * 1024

#: 未命中保护范围时审计用的 ``matched`` 标签 · Audit labels for audited pass-through
_MATCH_CODE_EXEC_UNPROVEN = "code_exec:unproven"
_MATCH_CODE_EXEC_WRITE = "code_exec:write_outside_protected"


def _extend_path_token(text: str, start: int, end: int) -> str:
    """从命中位置向后取**完整路径 token** · Extend a match to the full path token.

    只取 ``_PATH_TOKEN_STOP`` 之前的连续字符（引号 / 空白 / 括号 / shell 元字符都算
    终止）⇒ 前面是 ``profiles/<id>``、后面是 ``/skills/x/SKILL.md`` 时能拿到整条目标
    路径，L3 豁免判定才有意义（#241）。
    """
    i = end
    while i < len(text) and text[i] not in _PATH_TOKEN_STOP:
        i += 1
    return text[start:i]


def _code_exec_protected_hits(text: str) -> list[tuple[str, str]]:
    """文本里**实际出现**的保护对象（解析到具体路径）· Concrete protected hits in text.

    返回 ``[(路径, "file" | "dir"), …]``（去重、保护文件在前）。

    与旧文本兜底的区别（#241）：旧判据 ``if d in command`` 直接把**保护目录根**当目标
    交给身份判据 ⇒ ``profiles/<id>/skills/…`` 被判 ``profile_config`` 而拒绝；这里把
    命中扩展到完整路径 token 后逐条过 :func:`_is_protected_path`（内含 L3 豁免）⇒
    与 ``check_path`` **同判**。豁免路径不算命中（不升级）；非豁免路径按真实目标分类。
    """
    hits: list[tuple[str, str]] = []
    seen: set[str] = set()

    def _add(path: str, kind: str) -> None:
        if path and path not in seen:
            seen.add(path)
            hits.append((path, kind))

    for d in SelfIdentity.protected_dirs():
        if not d:
            continue
        start = 0
        while True:
            idx = text.find(d, start)
            if idx < 0:
                break
            start = idx + len(d)
            token = _extend_path_token(text, idx, idx + len(d))
            if _is_protected_file(token):
                _add(token, "file")
                continue
            if _is_protected_path(token):
                _add(token, "dir")
    f_hit = _protected_file_hits_in_text(text)
    if f_hit:
        _add(f_hit, "file")
    # 保护文件优先（铁底线先于保护目录，与既有次序一致）
    hits.sort(key=lambda h: 0 if h[1] == "file" else 1)
    return hits


def _command_workdir(command: str) -> Optional[str]:
    """命令里最后一个**绝对** ``cd`` 目标（相对脚本路径的解析基准）· Last absolute cd."""
    cwd: Optional[str] = None
    for seg in _split_segments(command):
        if _segment_verb(seg) != "cd":
            continue
        m = re.match(r"^\s*(?:sudo\s+)?cd\s+(\S+)", seg)
        if not m:
            continue
        resolved = _resolve_target(m.group(1), None)
        if resolved and resolved.startswith("/"):
            cwd = resolved
    return cwd


def _code_exec_script_targets(command: str) -> list[str]:
    """命令里被解释器 / 构建器执行的**脚本文件路径** · Script files executed by the command."""
    targets: list[str] = []
    for head, _body, _expanded in _split_heredoc_units(command):
        for seg in _split_segments(head):
            toks = _unit_tokens(seg)
            if not toks:
                continue
            if _interp_invocation(toks) is None and _other_exec_invocation(toks) is None:
                continue
            operand = _exec_script_operand(toks)
            if operand:
                targets.append(operand)
    return list(dict.fromkeys(targets))


def _scan_script_file(
    script: str, cwd: Optional[str],
) -> tuple[list[tuple[str, str]], bool]:
    """**只升级**的脚本静态扫描 → ``(命中列表, 是否读到文件)`` · Escalation-only scan.

    为什么读脚本不违反旧的「绝不读文件内容当源码」约束：

    - 这里读到内容**只用于发现保护对象**（升级证据），**绝不**喂给
      :func:`classify_code_exec` / ``_extract_code_exec_source`` —— 脚本形态的
      ``source`` 仍恒为空串（旧测试与旧契约原样保留），不会产生 ``read`` 放行；
    - 扫描**只会收紧**（找到命中 ⇒ 走身份判据升级），找不到 ⇒ 维持 ``unknown``；
    - 安全边界：路径含 shell 展开 / 通配（``$`` `` ` `` ``*`` ``?`` 等）⇒ 不读；
      必须是常规文件；≤ :data:`_SCRIPT_SCAN_MAX_BYTES`（64 KiB）；UTF-8 可解码。
      任何一条不满足 ⇒ 按「没读到」处理（不阻断，仍走 ``unknown`` 审计通道）。
    """
    if not script or any(ch in script for ch in "$`*?<>|&;()"):
        return [], False
    path = script
    if not path.startswith(("/", "~")):
        path = os.path.join(cwd or os.getcwd(), path)
    try:
        path = os.path.expanduser(path)
        if not os.path.isfile(path):
            return [], False
        if os.path.getsize(path) > _SCRIPT_SCAN_MAX_BYTES:
            return [], False
        with open(path, "rb") as fh:
            raw = fh.read(_SCRIPT_SCAN_MAX_BYTES + 1)
        if len(raw) > _SCRIPT_SCAN_MAX_BYTES:
            return [], False
        content = raw.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return [], False
    return _code_exec_protected_hits(content), True


def _code_exec_pass_result(form: str, verdict: str, summary: str) -> GuardResult:
    """未命中保护范围的代码执行 ⇒ **放行但留痕** · Audited pass-through (no protected hit).

    ``decision="allow"`` ＋ ``category="self_modify"`` ⇒ :func:`_record_admin_pass` 落一行
    ``self_guard_events``。「看不到的保护对象」从此有据可查（#233 的可观测半边）。
    """
    from ..locales import LocaleManager

    actor, role = _actor_identity()
    mode = _actor_mode()
    key = (
        "security.code_exec_write_pass" if verdict == "write"
        else "security.code_exec_unproven_pass"
    )
    try:
        text = LocaleManager().t(key, form=form, verdict=verdict, summary=summary)
    except Exception:  # pragma: no cover - 文案缺 key 不得改变判定
        text = f"code exec pass-through (no protected target): form={form} verdict={verdict} summary={summary}"
    matched = _MATCH_CODE_EXEC_WRITE if verdict == "write" else _MATCH_CODE_EXEC_UNPROVEN
    return GuardResult(
        blocked=False, category="self_modify", decision="allow",
        reason=(
            f"{text} [operator={actor} role={role} mode={mode}"
            f" target_class={_TARGET_OTHER} target=outside-protected]"
        ),
        matched=matched, mode=mode,
        operator=actor, operator_role=role, target_class=_TARGET_OTHER,
    )


def _code_exec_escalate(
    verdict: str, hits: list[tuple[str, str]],
) -> GuardResult:
    """命中保护对象 ⇒ 按「身份 × 目标」升级（逐命中取最强一档）· Escalate by identity matrix."""
    detail_by_verdict = {
        "write": "代码执行写操作命中保护对象 · code exec write hits protected target",
        "read": "代码执行命中保护对象 · code exec hits protected target",
        "unknown": "代码执行无法证明只读且命中保护对象 · code exec (unproven) hits protected target",
    }
    detail = detail_by_verdict.get(verdict, detail_by_verdict["unknown"])
    best: Optional[GuardResult] = None
    for path, kind in hits:
        verb = (
            "受保护文件 · protected file" if kind == "file" else "保护目录 · protected dir"
        )
        best = _stronger_verdict(
            best,
            _self_modify_result(
                "terminal", f"{detail}: {path} ({verb})",
                matched=path, target=path, hit_kind=kind,
            ),
        )
    assert best is not None
    return best


def _code_exec_gate(
    command: str, code_source: str, code_form: str,
) -> Optional[GuardResult]:
    """统一 code-exec 判据 · Unified code-exec gate（v4.1 · #233 · #241 · #215）.

    Mapping 见本节顶部注释与 docs/security/self-guard.md §4.5。
    """
    form = code_form or "unknown"
    # 非 Python 解释器的内联源码（shell:c / node:e …）永不进 Python AST 证明 ⇒ unknown
    verdict, basis = "unknown", ""
    if code_source and form in _PYTHON_INLINE_FORMS:
        verdict, basis = _classify_code_exec_detail(code_source)
    if verdict == "read" and not _code_exec_single_unit(command):
        # 只读证明只覆盖那段源码：整条命令还有其他段 / 写重定向 ⇒ 不能给整条命令放行
        verdict = "unknown"

    hits = _code_exec_protected_hits(command)
    cwd = _command_workdir(command)
    for script in _code_exec_script_targets(command):
        s_hits, _scanned = _scan_script_file(script, cwd)
        for hit in s_hits:
            if hit not in hits:
                hits.append(hit)
    if hits:
        hits.sort(key=lambda h: 0 if h[1] == "file" else 1)

    if verdict == "read":
        if not hits:
            return None                      # 只读 + 未命中 ⇒ 零留痕放行
        evidence = _code_exec_read_hit(
            command, basis, form, hits=hits,
        )
        if evidence is not None:
            return _code_exec_read_pass_result(evidence)
        return None
    if hits:
        return _code_exec_escalate(verdict, hits)
    return _code_exec_pass_result(form, verdict, _command_summary(command))


def _code_exec_read_hit(
    command: str, basis: str, form: str,
    *, hits: Optional[list[tuple[str, str]]] = None,
) -> Optional[CodeExecEvidence]:
    """只读证明成立时，命令是否命中保护范围 · Does the command touch protected scope?

    命中（保护文件优先，其次保护目录）⇒ 返回证据（调用方放行**并留痕**）；
    未命中 ⇒ None（不放行也不留痕 —— 普通只读命令不制造审计噪音）。

    ``basis`` 必须来自 :func:`_classify_code_exec_detail` 的结论为 ``read`` 的调用，
    本函数不重复解析源码（证明只做一次，证据只取一份）。``hits`` 可由调用方传入
    （已解析成具体路径并过 L3 豁免），不传时现算。
    """
    resolved_hits = hits if hits is not None else _code_exec_protected_hits(command)
    if not resolved_hits:
        return None
    path, kind = resolved_hits[0]
    if kind == "file":
        return CodeExecEvidence(
            form=form, basis=f"ro URI + {basis or 'literal'}",
            summary=_command_summary(command), matched=path, target=path, hit_kind="file",
        )
    return CodeExecEvidence(
        form=form, basis=f"ro URI + {basis or 'literal'}",
        summary=_command_summary(command),
        matched=f"protected dir: {path}", target=path, hit_kind="dir",
    )


def _code_exec_read_pass_result(evidence: CodeExecEvidence) -> GuardResult:
    """只读证明成立 ⇒ **放行但留痕** · Audited pass-through for read-only code.

    ``decision="allow"`` ＋ ``category="self_modify"`` ⇒ 由 :func:`_record_admin_pass`
    落一行 ``self_guard_events``（谁 × 身份 × 模式 × 形态 × SQL 动词 × 命令摘要）。
    reason 只写**依据**（ro URI / SELECT / PRAGMA 名）与 ≤120 字符的命令摘要 ——
    不把整段源码写进卡片，明细仍可由审计表回溯。
    """
    from ..locales import LocaleManager

    actor, role = _actor_identity()
    mode = _actor_mode()
    try:
        text = LocaleManager().t(
            "security.code_exec_read_pass",
            form=evidence.form,
            basis=evidence.basis,
            summary=evidence.summary,
        )
    except Exception:  # pragma: no cover - 文案缺 key 不得改变判定
        text = (
            f"read-only code exec pass-through: form={evidence.form}"
            f" basis={evidence.basis} summary={evidence.summary}"
        )
    where = evidence.target or evidence.matched
    if evidence.hit_kind == "file":
        tclass = _TARGET_PROTECTED_FILE
    else:
        tclass = _classify_target(evidence.target) if evidence.target else _TARGET_OTHER
    return GuardResult(
        blocked=False, category="self_modify", decision="allow",
        reason=(
            f"{text}｜命中 {evidence.matched}"
            f" [operator={actor} role={role} mode={mode}"
            f" target_class={tclass} target={where}]"
        ),
        matched=evidence.matched[:500], mode=mode,
        operator=actor, operator_role=role, target_class=tclass,
    )


def _is_self_modify_command(command: str) -> Optional[GuardResult]:
    """判断命令是否为作用于保护目录的写操作 · Detect write commands on protected dirs.

    v1.2 误伤修复：只读/纯打印形态（cat/echo 无重定向、ls/grep/sed -n 等）不因文本
    含保护路径而拦截 —— 只有「真实写目标」命中保护目录才判自我修改（读永远放行）。
    v2.0：sqlite3 直连写检测 —— db 命中保护范围 + 命令含 SQL 写语句 → 拦
    （sqlite3 非写动词，db 参数不走 _extract_write_targets）。

    Returns: 命中返回 GuardResult（按「身份 × 目标」判据），未命中返回 None.
    """
    is_code_exec = bool(_RE_CODE_EXEC.search(command))
    # v4.0：形态识别走统一取源（heredoc / 管道字面量 / -c 同源同判）；
    # ``_RE_CODE_EXEC`` 只作为**预筛下限**保留 —— 取源认出来的形态一定算，
    # 正则认出来的也算（旧行为不退化：判据只收紧，不放宽）。
    code_source, code_form = _extract_code_exec_source(command)
    is_code_exec = is_code_exec or bool(code_form)
    git_action = _git_write_action(command)          # v2.7：写形态 git 调用（子命令语义判定）
    is_git_write = git_action is not None

    # sqlite3 直连写（v2.0）：目标 db 命中保护范围 + SQL 写语句 → 拦。
    # 独立于 code-exec/git 分支执行 —— 覆盖组合命令（如 `git ... && sqlite3 audit.db ...`），
    # 也避免 python -c 内嵌 sqlite3 字样被当作 CLI 调用（shlex 解析后 basename 不匹配）。
    sqlite_hit = _sqlite3_write_hit(command)
    if sqlite_hit:
        _desc, _kind, _db = sqlite_hit
        return _self_modify_result(
            "terminal",
            f"sqlite 写操作命中审计/保护库 · sqlite write op hits audit/protected db: {_desc}",
            matched=_desc, target=_db, hit_kind=_kind,
        )

    # 普通命令 → 真实写目标判定（无写目标 = 只读形态 → 放行）。
    # v2.2 顺序：保护文件（凭据 / 密钥 / 审计库 = 铁底线）**优先于**保护目录 ——
    # 同一路径两者皆命中时（如 data 目录下的 audit.db）必须按文件级铁底线处置。
    if not is_code_exec and not is_git_write:
        for t in _extract_write_targets(command):
            f_match = _is_protected_file(t)
            if f_match:
                return _self_modify_result(
                    "terminal", f"写操作命中受保护文件 · write cmd hits protected file: {f_match}",
                    matched=t, target=t, hit_kind="file",
                )
            protected = _is_protected_path(t)
            if protected:
                return _self_modify_result(
                    "terminal", f"写操作命中保护目录 · write cmd hits protected dir: {protected}",
                    matched=t, target=t, hit_kind="dir",
                )
        return None

    # git 写操作：作用于**框架仓库**（仓库根或其 ``src``）⇒ 交**代码维度**判（v3.1 分类修正，
    # 与「用文件工具改 src/ = 代码维度」语义统一）；作用于其他保护目录 ⇒ 管理维度（逐字沿用）。
    # ⚠️ 次序（v3.1）· Order：**保护文件**（铁底线）**先于**保护目录 —— 否则「命令里同时出现
    # 框架仓与保护文件」（如 ``cd <repo> && git commit … souls/imprint.md``）会先命中框架仓
    # ⇒ 被判「代码维度」（开发者放行）⇒ 铁底线被吞。既有次序是反的，只因当时框架仓一律归
    # ``other``（审批 / 拒绝）才没暴露。
    # ⚠️ 多个保护目录同时出现时**不给**代码维度豁免 —— 逐命中分类后**取更强的一档**
    # （只收紧，绝不放松）。否则「命令同时写到框架仓与 data 等保护目录」会因框架仓先命中
    # 而拿到开发者放行（v3.1 前的既有判据实测如此），把另一处保护目录的审批吞掉。
    if is_git_write:
        f_git = _protected_file_hits_in_text(command)
        if f_git:
            return _self_modify_result(
                "terminal", f"框架仓库写操作命中受保护文件 · write op hits protected file: {f_git}",
                matched=f_git, hit_kind="file",
            )
        git_hits: list[str] = []
        for d in SelfIdentity.protected_dirs():
            if d in command:
                git_hits.append(d)
            elif d.endswith("/src") and d[:-4] in command:
                git_hits.append(d[:-4])
        git_verdict: Optional[GuardResult] = None
        for hit in dict.fromkeys(git_hits):          # 去重、保留次序
            git_verdict = _stronger_verdict(
                git_verdict,
                _self_modify_result(
                    "terminal", f"框架仓库写操作 · framework repo write op: {hit}",
                    matched=hit, target=hit, hit_kind="dir",
                    tclass=(_TARGET_FRAMEWORK if _is_framework_repo_target(hit) else ""),
                ),
            )
        if git_verdict is not None:
            return git_verdict

    # 代码执行（python -c/-m / perl -e/-c / heredoc / 管道字面量 / bash / node / make）：
    #   v4.1 统一判据（`_code_exec_gate`）：行为结论（read / write / unknown）× 命中范围
    #   （解析到具体路径的保护对象，含 L3 豁免）→ allow / 审计 / 升级（身份判据）。
    #   不再由「命令文本里有没有保护路径子串」或「Python 源码写成什么形状」决定。
    if is_code_exec:
        return _code_exec_gate(command, code_source, code_form)

    # ── v2.7「放行必留痕」· Audited pass-through for git writes ──
    # **写形态** git 调用即使未命中保护范围也留一行审计：此前这条路直接 `return None`
    # ⇒ 零记录，而 `git apply` 正是顺这条路无声改写工作区（F2 的「免记录」半边）。
    # 只读形态（stash list/show、apply --check、clean/rm/add -n）在上游已被过滤 ⇒
    # 读操作仍然零留痕放行（读永远放行，不制造审计噪音）。
    if is_git_write:
        return _git_write_pass_result(git_action or "git")
    return None


def _git_write_pass_result(action: str) -> GuardResult:
    """git 写操作**未命中保护范围** → 放行但留痕 · Allowed git write, audited.

    category 非空 + ``decision="allow"`` ⇒ 由 :func:`_record_admin_pass` 落
    self_guard_events 一行（「放行必留痕」：git 写通道全程可追溯 —— 谁 × 身份 ×
    模式 × 做了什么 git 写操作）。判据不变：未命中保护范围即放行（不拦）。
    """
    actor, role = _actor_identity()
    return GuardResult(
        blocked=False, category="self_modify", decision="allow",
        reason=(
            "git 写操作放行（未命中保护范围）· git write pass-through"
            f" (no protected target): {action}"
            f" [operator={actor} role={role} target=outside-protected]"
        ),
        matched=action, mode=_actor_mode(),
        operator=actor, operator_role=role, target_class=_TARGET_OTHER,
    )


# ── v2.8 / v3.1 git 判据扩展：本地写豁免 × 远程推送闸门 ─────────────────
# 真源 · Source of truth: docs/security/developer-mode.md §三·补二 ／
#                        docs/security/self-guard.md §Git 写判据
# 两条**分开判定**（互不推导、不得互相放宽）：
#   - 本地写（v2.8 的 ``git commit`` → v3.1 扩为**一类**本地可回滚写
#     ``_git_local_write_guard``）⇒ **代码维度**：只看 ``developer_mode``（档 1 / 2 / 3）。
#     理由：本地写**可回滚**（``reset`` / ``rebase`` / ``stash pop`` / 重新 ``apply`` 都可）
#     ⇒ 是开发者的基本权利，与「用 write_file / patch 改 ``src/``」同一维度。
#   - ``git push``（远程发布）⇒ **任何身份一律审批**：对外发布**不可逆** ⇒ 必须人类确认。
#     ⇒ 组合命令（``git commit && git push``）里**推送优先**：本地写的豁免不得顺带放宽推送。


def _framework_repo_in(command: str) -> str:
    """命令里出现的**框架仓库根**（没有则空串）· Framework repo root mentioned in `command`.

    命中面与既有 git 判据一致（仓库根 / 其 ``src``）。用负向断言而不是裸子串，避免把
    ``<root>-other`` 这类同前缀路径误认成框架仓库 —— 判得更严 ⇒ 不命中即回落原判据
    （fail-closed，绝不放宽）。
    """
    root = get_framework_root()
    for cand in (root, os.path.join(root, "src")):
        if re.search(re.escape(cand) + r"(?![\w-])", command):
            return root
    return ""


def _is_framework_repo_target(path: str) -> bool:
    """该路径是否**就是**框架仓库（仓库根或其 ``src``）· Is `path` the framework repo itself?

    用途（v3.1）· Used by：git 写操作的**目标分类**按**仓库归属**判 —— 命中框架仓库 ⇒
    代码维度（与「用文件工具改 ``src/`` ⇒ 代码维度」同一口径）；其余保护目录仍走管理维度。
    只认「恰好是仓库根 / ``<root>/src``」，不做前缀匹配 —— 与 :func:`_framework_repo_in`
    的命中面一致（判得更严 ⇒ 不命中即回落既有判据，绝不放宽）。
    """
    root = _path_resolve(get_framework_root())
    if root is None:
        return False
    base = _path_resolve(path)
    cand = str(base) if base is not None else path
    root_str = str(root)
    return cand in (root_str, os.path.join(root_str, "src"))


def _git_push_gate(command: str) -> Optional[GuardResult]:
    """远程发布（``git push``）⇒ **任何身份一律审批** · Push always needs authorization.

    - **不看身份**：``developer_mode: true`` ＋ ``platform-admin`` 同样走审批（绝不豁免）
    - **不看路径证据**：推送本身就是仓库级远程动作 —— 命令里没有保护路径也拦
    - 与「本地提交豁免」**分开判定**：组合命令里推送优先（调用次序见 check_command）
    """
    if "push" not in _git_subcommands(command):
        return None
    repo = _framework_repo_in(command)
    return _self_modify_result(
        "terminal",
        "远程发布写操作（git push）· remote publish requires explicit authorization",
        matched="git push", target=repo, hit_kind="dir", tclass=_TARGET_REMOTE,
    )


def _git_local_write_form(inv: _GitInvocation) -> bool:
    """这一处 git 调用是不是**本地可回滚写** · Is this a rollback-safe local write?

    白名单 · Whitelist：``_GIT_LOCAL_WRITE_SUBCOMMANDS`` ＋ ``stash push|pop``（裸
    ``git stash`` = ``stash push``）。只读形态（``add -n`` / ``apply --check`` /
    ``stash list`` …）**不算**写；「丢弃 / 销毁」形态（``stash drop|clear`` / ``reset --hard``
    / ``clean -f`` …）**不在**白名单 —— 它们由 v2.9 状态层预检闸门按后果分档。
    """
    if inv.sub == "stash":
        if not inv.args:
            return True                       # 裸 `git stash` = `stash push`（既有口径）
        return inv.args[0].lower() in _GIT_STASH_LOCAL_WRITE
    if inv.sub not in _GIT_LOCAL_WRITE_SUBCOMMANDS:
        return False
    return not _git_form_readonly(inv.sub, inv.args)


def _git_local_write_guard(command: str) -> Optional[GuardResult]:
    """框架仓库**本地可回滚写** ⇒ 按代码维度判（``developer_mode``）· Local writes → code dimension.

    v2.8 只给 ``commit`` 开过口子（当时的 ``_git_commit_guard``）；v3.1 按裁决扩为
    **一类**本地写动词：``add`` / ``commit`` / ``stash push|pop`` / ``rm`` / ``mv`` /
    ``apply`` / ``am`` / ``merge`` / ``rebase``。

    理由 · Why：git 写是「仓库级写」（目标不是一个 ``src/`` 文件），既有判据按保护目录把
    仓库根归到「其他保护目录」档 ⇒ **开发者模式也拿不到代码维度的豁免**。而同一份 ``src/``
    用 ``write_file`` / ``patch`` 改是「代码」、用 ``git add`` / ``git stash`` 改就成了
    「其他」—— 这是**分类错误**（真源 docs/security/self-guard.md §Git 写判据）。

    判据 · Verdict：与框架源码（``src/``）**同一档表** —— 档 1（开发者 ⇒ 免审批放行 ＋
    留痕）/ 档 2（管理员生产模式 ⇒ 审批）/ 档 3（两者皆无 ⇒ 拒绝）。

    四种情形**不适用**（回落原判据，绝不放宽）：
      1. 命令里没有框架仓库 ⇒ 其他仓库的本地写不归框架自我保护管辖（既有行为）
      2. 命令里有 ``git push`` ⇒ 由推送闸门处理（更强；对外发布不可逆）
      3. 命令文本命中**保护文件**（框架内置 SOUL / 凭据 / 密钥 / 审计库）⇒ 铁底线优先
      4. 没有白名单内的写动词（含只读形态与「丢弃 / 销毁」形态）⇒ 不进本判据
    """
    invs = _git_invocations(command)
    if any(inv.sub == "push" for inv in invs):
        return None
    if not any(_git_local_write_form(inv) for inv in invs):
        return None
    repo = _framework_repo_in(command)
    if not repo:
        return None
    if _protected_file_hits_in_text(command):
        return None
    return _self_modify_result(
        "terminal",
        f"框架仓库本地写操作（代码维度）· framework repo local write: {repo}",
        matched=repo, target=repo, hit_kind="dir", tclass=_TARGET_FRAMEWORK,
    )


# ══ 审批作用域 · 模式键探测小接口（0.8.0 · #213 · M1）══════════════════════
# 设计 · Design: docs/design/approval-scope.md §4.2 / §5.
# :func:`scope_probe` 是 self_guard 私有判据的**唯一对外小接口**：只读探测、不判
# 权限、不改任何既有判据 —— 供 ``approval/pattern.py::derive_scope_hint`` 复用
# ``_split_segments`` / ``_extract_code_exec_source`` / ``_code_exec_protected_hits``
# / ``_scan_script_file`` / ``_extract_write_targets`` / ``_sqlite3_write_hit`` 等
# 现有函数与词表（不另写第二份），把「承载段 / 形态 / 命中 / 写信号 / 扫描完整」
# 一次性交给纯函数层。

_RE_WSQL_WORDS = re.compile(
    r"\b(?:" + "|".join(sorted(_WRITE_SQL_WORDS)) + r")\b", re.IGNORECASE
)
_RE_PRAGMA_ASSIGN = re.compile(
    r"pragma\s+(?:[A-Za-z_][A-Za-z0-9_]*\s*\.\s*)?[A-Za-z_][A-Za-z0-9_]*\s*=",
    re.IGNORECASE,
)
_RE_SQL_SELECT_WORD = re.compile(r"\bselect\b", re.IGNORECASE)
_RE_SQLITE_DOT_CMD = re.compile(r"(?:^|[\s'\"])\.(?:tables|schema)\b", re.IGNORECASE)
_RE_EVAL_WORD = re.compile(r"(?:^|[;&|(\s])eval(?:\s|$)")
_UNRESOLVED_CHARS = ("$", "*", "?", "(", "`")
_VERB_PREFIX_WORDS = frozenset({
    "sudo", "nohup", "env", "nice", "stdbuf", "command", "exec", "time",
})
_RE_TIMEOUT_DURATION = re.compile(r"^\d+(?:\.\d+)?[smhd]?$")


@dataclass(frozen=True)
class ScopeProbe:
    """模式键派生所需的只读探测事实 · Read-only facts for scope-hint derivation.

    字段全部来自既有判据函数的结论（不新增判据）：``approval/pattern.py`` 只做
    闭集门槛与归一化，不再 import self_guard 的私有函数或词表。
    """

    verb: str = ""
    form: str = ""
    carrying: str = ""
    source: str = ""
    verdict: str = "unknown"
    hits: tuple[tuple[str, str], ...] = ()
    hit_roots: tuple[str, ...] = ()
    unresolved_hit: bool = False
    write_target: bool = False
    sqlite3_write: bool = False
    write_sql_word: bool = False
    write_pragma: bool = False
    ro_uri: bool = False
    select_trace: bool = False
    scan_complete: bool = True
    scan_gaps: tuple[str, ...] = ()


def _probe_verb(seg: str) -> str:
    """承载段的程序名（basename，小写；跳过前导前缀词）· Carrying-segment verb."""
    toks = _unit_tokens(seg)
    if toks is None:
        m = re.match(r"^\s*(?:sudo\s+)?([A-Za-z_][\w.-]*)", seg)
        return (m.group(1) if m else "").lower()
    i = 0
    while i < len(toks):
        tok = toks[i]
        if tok == "timeout":
            i += 1
            if i < len(toks) and _RE_TIMEOUT_DURATION.match(toks[i]):
                i += 1
            continue
        if tok == "nice":
            i += 1
            if i < len(toks) and toks[i] == "-n":
                i += 2
            elif i < len(toks) and re.fullmatch(r"-\d+", toks[i]):
                i += 1
            continue
        if tok == "stdbuf":
            i += 1
            while i < len(toks) and toks[i].startswith("-"):
                i += 1
            continue
        if tok in _VERB_PREFIX_WORDS or _RE_ENV_ASSIGN.fullmatch(tok):
            i += 1
            continue
        name = os.path.basename(tok).lstrip("({!").lower()
        return name or tok.lstrip("({!").lower()
    return ""


def _probe_heredoc_unclosed(command: str) -> bool:
    """heredoc 未闭合（取源会被截断）· Unclosed heredoc ⇒ source truncated."""
    lines = command.split("\n")
    i = 0
    while i < len(lines):
        m = _RE_HEREDOC.search(lines[i])
        if m is None:
            i += 1
            continue
        strip_tabs = lines[i][m.start(): m.start() + 3] == "<<-"
        delim = m.group("delim")
        j = i + 1
        closed = False
        while j < len(lines):
            cand = lines[j].lstrip("\t") if strip_tabs else lines[j]
            if cand.strip() == delim:
                closed = True
                break
            j += 1
        if not closed:
            return True
        i = j + 1
    return False


def _probe_carrying(command: str, hits: list[tuple[str, str]]) -> str:
    """承载段 = 正文里出现命中路径的第一段（跳过纯 ``cd``）；否则第一个代码执行
    单元；再否则第一段（设计 §4.2 归一化细则 1）."""
    segments: list[str] = []
    for head, _body, _expanded in _split_heredoc_units(command):
        segments.extend(_split_segments(head))
    if not segments:
        return command.strip()
    for seg in segments:
        if _probe_verb(seg) == "cd":
            continue
        if any(path and path in seg for path, _kind in hits):
            return seg
    for seg in segments:
        toks = _unit_tokens(seg)
        if toks and (
            _interp_invocation(toks) is not None
            or _other_exec_invocation(toks) is not None
        ):
            return seg
    return segments[0]


def _probe_hit_roots(hits: list[tuple[str, str]]) -> tuple[str, ...]:
    """每个命中归属的保护根（去重）· Distinct protected roots among hits."""
    roots: list[str] = []
    protected = SelfIdentity.protected_dirs()
    for path, _kind in hits:
        resolved = _path_resolve(path)
        r_str = str(resolved) if resolved is not None else path
        root = r_str
        for d in protected:
            base = _path_resolve(d)
            if base is None:
                continue
            b = str(base)
            if r_str == b or r_str.startswith(b + os.sep):
                root = b
                break
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def _probe_hit_unresolved(command: str, hits: list[tuple[str, str]]) -> bool:
    """命中路径来自 shell 未解析形态（``$`` / 通配 / ``$(…)``）."""
    for path, _kind in hits:
        if not path:
            continue
        if any(ch in path for ch in _UNRESOLVED_CHARS):
            return True
        start = 0
        while True:
            idx = command.find(path, start)
            if idx < 0:
                break
            end = idx + len(path)
            if end < len(command) and command[end] in _UNRESOLVED_CHARS:
                return True
            start = idx + 1
    return False


def _probe_write_pragma(command: str) -> bool:
    """写型 PRAGMA 或 ``PRAGMA <name> = <value>`` 赋值形态（§5.1 #6）."""
    if _RE_PRAGMA_ASSIGN.search(command):
        return True
    for m in _RE_PRAGMA_NAME.finditer(command):
        if m.group(1).lower() in _WRITE_PRAGMAS:
            return True
    return False


def _probe_select_trace(command: str) -> bool:
    """只读 SQL 痕迹（§5.2 evidence ``select``）：``SELECT`` / ``.tables`` /
    ``.schema`` / ``_READ_ONLY_PRAGMAS`` 白名单内的 PRAGMA（且无赋值）."""
    if _RE_SQL_SELECT_WORD.search(command):
        return True
    if _RE_SQLITE_DOT_CMD.search(command):
        return True
    for m in _RE_PRAGMA_NAME.finditer(command):
        name = m.group(1).lower()
        if name not in _READ_ONLY_PRAGMAS:
            continue
        tail = command[m.end(): m.end() + 32]
        if re.match(r"\s*=", tail):
            continue
        return True
    return False


def _probe_nested_inline(form: str, source: str) -> bool:
    """嵌套内联代码承载段（``bash -c 'python3 -c …'`` / ``eval``）· Nested inline."""
    if not source:
        return False
    shell_like = form.startswith(("shell:", "node:"))
    if not (shell_like or form in ("c", "e")):
        return False
    inner_form, _inner_source = _extract_code_exec_source(source)
    if inner_form:
        return True
    return bool(shell_like and _RE_EVAL_WORD.search(source))


def scope_probe(command: str) -> ScopeProbe:
    """只读探测命令（供审批作用域模式键派生）· Read-only probe for scope hints.

    不判权限、不改判据、不写任何状态；只把既有私有函数的结论集中成一份
    :class:`ScopeProbe`（设计 docs/design/approval-scope.md §4.2 / §5）。
    唯一的文件系统接触是既有的脚本静态扫描 :func:`_scan_script_file`
    ——「扫描完整」判据（§5.3）本来就要看它。
    """
    cmd = command or ""
    source, form = _extract_code_exec_source(cmd)
    cwd = _command_workdir(cmd)
    hits = list(_code_exec_protected_hits(cmd))
    gaps: list[str] = []
    if len(cmd) > _SCRIPT_SCAN_MAX_BYTES:
        gaps.append("command_too_long")
    if _probe_heredoc_unclosed(cmd):
        gaps.append("heredoc_unclosed")
    if form:
        if form == "unparsed" or not source:
            gaps.append("source_unavailable")
        if _probe_nested_inline(form, source):
            gaps.append("nested_inline")
        for script in _code_exec_script_targets(cmd):
            s_hits, scanned = _scan_script_file(script, cwd)
            if not scanned:
                gaps.append("script_unscanned")
            for hit in s_hits:
                if hit not in hits:
                    hits.append(hit)
    hits.sort(key=lambda h: 0 if h[1] == "file" else 1)

    verdict = "unknown"
    if source and form in _PYTHON_INLINE_FORMS:
        verdict, _basis = _classify_code_exec_detail(source)

    carrying = _probe_carrying(cmd, hits)
    return ScopeProbe(
        verb=_probe_verb(carrying),
        form=form,
        carrying=carrying,
        source=source,
        verdict=verdict,
        hits=tuple(hits),
        hit_roots=_probe_hit_roots(hits),
        unresolved_hit=_probe_hit_unresolved(cmd, hits),
        write_target=bool(_extract_write_targets(cmd)),
        sqlite3_write=_sqlite3_write_hit(cmd) is not None,
        write_sql_word=bool(_RE_WSQL_WORDS.search(cmd)),
        write_pragma=_probe_write_pragma(cmd),
        ro_uri="mode=ro" in cmd.lower(),
        select_trace=_probe_select_trace(cmd),
        scan_complete=not gaps,
        scan_gaps=tuple(gaps),
    )


# 判定档位强弱 · Verdict strength（合并两套判据时**强者胜出**）
_VERDICT_RANK = {"allow": 1, "approval": 2, "deny": 3}


def _stronger_verdict(
    primary: Optional[GuardResult], extra: Optional[GuardResult],
) -> Optional[GuardResult]:
    """合并两套判据 ⇒ **更强的一档胜出** · Merge verdicts, strongest wins.

    只收紧、绝不放松：``extra`` 弱于（或等于）``primary`` ⇒ 保留 ``primary``
    （既有判据逐字不变）；``extra=None`` ⇒ 原样返回 ``primary``。
    用途：既有「框架自我保护」判据 × v2.9「丢弃 / 销毁」判据。
    """
    if extra is None:
        return primary
    if primary is None:
        return extra
    key = lambda r: _VERDICT_RANK.get(r.decision if r.blocked else "allow", 0)  # noqa: E731
    return extra if key(extra) > key(primary) else primary


def check_command(command: str) -> GuardResult:
    """检查 terminal 命令 · Check a terminal command.

    Returns GuardResult（blocked=False 表示放行）。命中绝对拦截（自服务/自进程/
    机器级）直接 deny；自我修改按「身份 × 开发者模式 × 目标」判据（v2.5：
    docs/security/developer-mode.md —— 旧 flow 机制已废弃，无并行判据）；
    编码绕过解码后按内容分类。
    """
    if not command or not command.strip():
        return GuardResult()

    # ── 1. 编码绕过 · Encoding bypass detection ──
    if _RE_ENCODING.search(command):
        for payload in _decode_payloads(command):
            if not payload.strip():
                continue
            inner = check_command(payload)
            if inner.blocked:
                meta = _CATEGORY_META["encoding"]
                return GuardResult(
                    blocked=True,
                    category="encoding",
                    decision=inner.decision,
                    reason=f"{meta['reason']}: {inner.reason}",
                    replacement=meta["replacement"],
                    matched=payload[:120],
                    mode=_actor_mode(),
                )

    # ── 2. 绝对拦截 · Absolute deny (fail-closed) ──
    svc_match = _service_pattern().search(command)
    if svc_match:
        meta = _CATEGORY_META["self_service"]
        return GuardResult(
            blocked=True, category="self_service", decision="deny",
            reason=meta["reason"], replacement=meta["replacement"].format(service=SelfIdentity.service()),
            matched=svc_match.group(0), mode=_actor_mode(),
        )
    proc_match = _process_pattern().search(command)
    if proc_match or _kill_targets_self(command):
        meta = _CATEGORY_META["self_process"]
        return GuardResult(
            blocked=True, category="self_process", decision="deny",
            reason=meta["reason"], replacement=meta["replacement"],
            matched=proc_match.group(0) if proc_match else "kill self-pid",
            mode=_actor_mode(),
        )
    # ── 2a. kill 闸门（v3.0）· 通用形态 ⇒ **审批档**（不是 deny）──────────────
    # 次序在 deny 之后：命中框架自身进程的那一档刚在上面逐字保留（不回归）。
    # 这一档管的是「没有范围限制」的终端 kill —— 同一个 OS 用户下的任何进程都可能被
    # 误杀，所以要人点头；但「收掉一个跑飞的进程」是正当操作 ⇒ 审批通过即可执行。
    # 命中后由工具层走**既有**审批通道（terminal.py: guard → 审批 → audit_block）。
    kill_hit = _kill_generic_hit(command)
    if kill_hit:
        meta = _CATEGORY_META["self_process"]
        return GuardResult(
            blocked=True, category="self_process", decision="approval",
            reason=meta["reason_kill"], replacement=meta["replacement_kill"],
            matched=kill_hit, mode=_actor_mode(),
        )
    machine_match = _RE_MACHINE.search(command)
    if machine_match:
        meta = _CATEGORY_META["machine"]
        return GuardResult(
            blocked=True, category="machine", decision="deny",
            reason=meta["reason"], replacement=meta["replacement"],
            matched=machine_match.group(0), mode=_actor_mode(),
        )

    # ── 2b. 命令通道绕过后门（v2.1）· CLI-bypass back door ──
    # 智能体侧的周期任务登记只能走 ``cron`` 工具（边界在工具层强制）；直调
    # ``shepherd cron create/update/remove`` 会绕过门禁 → 绝对拦截（fail-closed），
    # 与流程模式无关（这不是「改框架代码」，是绕权限边界；替代路径永远存在 = 用工具）。
    bypass = _cron_cli_bypass_hit(command)
    if bypass:
        meta = _CATEGORY_META["cron_bypass"]
        return GuardResult(
            blocked=True, category="cron_bypass", decision="deny",
            reason=meta["reason"], replacement=meta["replacement"],
            matched=bypass, mode=_actor_mode(),
        )

    # ── 3. git 判据（v2.8 · v2.9 · v3.1）· push gate / local-write exemption / destructive gate ──
    # 次序即优先级：**丢弃销毁的 deny 档 > 远程推送 > 本地可回滚写 > 其他**；
    # 各条**分开判定**，不存在一条判据顺带放宽另一条
    # （真源：docs/security/developer-mode.md §三·补二 ／ docs/security/git-destructive-gate.md
    #  ／ docs/security/self-guard.md §Git 写判据）。
    destructive = _git_destructive_hit(command)
    if destructive is not None and destructive.tier == _GIT_DESTRUCTIVE_DENY:
        return _record_admin_pass(
            "terminal", command, _git_destructive_result(command, destructive)
        )
    push_gate = _git_push_gate(command)
    if push_gate is not None:
        return push_gate
    local_write = _git_local_write_guard(command)

    # ── 4. 自我修改（身份 × 目标）＋ 丢弃 / 销毁（v2.9 · 任何仓库）──
    # 三套判据**正交**：既有 = 框架自我保护（别改坏框架仓）；local_write = 仓库归属 ×
    # 可回滚性（v3.1）；销毁档 = 保护工作不丢。合并**只收紧**：既有 deny 逐字保留
    # （连探针都不跑），否则取更强的一档（deny > approval > allow；平档保留前一档）。
    # ⚠️ v3.1 修：local_write **必须走合并**，不能像 v2.8 的提交豁免那样提前 return ——
    # 否则 `git commit && git reset --hard` 这类组合会**绕过销毁档**（旧行为实测如此：
    # 提交豁免先返回 allow，销毁预检根本没跑）。
    modify = _is_self_modify_command(command)
    if modify is not None and modify.blocked and modify.decision == "deny":
        return _record_admin_pass("terminal", command, modify)
    verdict = _stronger_verdict(
        _stronger_verdict(local_write, modify),
        _git_destructive_result(command, destructive) if destructive is not None else None,
    )
    if verdict is not None:
        return _record_admin_pass("terminal", command, verdict)

    # ── 5. 放行 · Allow ──
    return GuardResult()


def check_path(path: str, tool_name: str = "write") -> GuardResult:
    """检查文件写入路径 · Check a file write/patch target path.

    v2.6 判据顺序：先**保护文件**（凭据 / 密钥 / 审计库 / 框架内置 SOUL = 铁底线，
    全员 deny），再**保护目录**（管理维度按 role：人格 SOUL 永不豁免 —— platform-admin
    走审批；profile 配置对 platform-admin 放行并留痕；L2 共享技能按角色走审批；data 等对
    platform-admin 走审批。代码维度按 developer_mode：框架 src 开发者免审批放行并留痕，
    管理员（生产模式）走审批）。
    """
    if not path:
        return GuardResult()
    file_match = _is_protected_file(path)
    if file_match:
        return _record_admin_pass(tool_name, path, _self_modify_result(
            tool_name, f"目标路径命中受保护文件 · target path hits protected file: {file_match}",
            matched=path, target=path, hit_kind="file",
        ))
    protected = _is_protected_path(path)
    if protected:
        return _record_admin_pass(tool_name, path, _self_modify_result(
            tool_name, f"目标路径命中保护目录 · target path hits protected dir: {protected}",
            matched=path, target=path, hit_kind="dir",
        ))
    return GuardResult()


# ── 审计 · Audit ────────────────────────────────────────────────────

def audit_db_path() -> str:
    """审计库路径 · Audit DB path (SHEPHERD_AUDIT_DB_PATH or default)."""
    return os.environ.get(
        "SHEPHERD_AUDIT_DB_PATH",
        os.path.expanduser("~/.shepherd/data/audit.db"),
    )


# 老库补齐列（ALTER）· Columns added later (legacy DBs are back-filled here).
# v2.2 身份列 + v2.5 `mode`（当时模式 production / developer）；
# 旧列 `flow_mode`（已废弃的流程模式机制）只在**老库**里作为历史数据保留，
# 新库不再建该列、代码也不再读写它（无并行判据 · v2.5）。
_AUDIT_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("operator_profile", "TEXT NOT NULL DEFAULT ''"),
    ("operator_role", "TEXT NOT NULL DEFAULT ''"),
    ("target_class", "TEXT NOT NULL DEFAULT ''"),
    ("mode", "TEXT NOT NULL DEFAULT ''"),
    # v3：身份证明（操作者进程所在的单元）。老库在这里被自动补列，历史行为空串。
    ("unit", "TEXT NOT NULL DEFAULT ''"),
)


def _ensure_audit_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS self_guard_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tool_name TEXT NOT NULL,
            target TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '',
            decision TEXT NOT NULL DEFAULT 'deny',
            mode TEXT NOT NULL DEFAULT '',
            matched TEXT DEFAULT '',
            operator_profile TEXT NOT NULL DEFAULT '',
            operator_role TEXT NOT NULL DEFAULT '',
            target_class TEXT NOT NULL DEFAULT '',
            created_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_self_guard_events_time
            ON self_guard_events(created_at);
        """
    )
    _ensure_audit_columns(conn)


def _ensure_audit_columns(conn: sqlite3.Connection) -> None:
    """老库补齐后加列 · Add later columns to legacy audit DBs."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(self_guard_events)").fetchall()}
    for name, decl in _AUDIT_EXTRA_COLUMNS:
        if name not in cols:
            conn.execute(f"ALTER TABLE self_guard_events ADD COLUMN {name} {decl}")


def _audit_insert(
    tool_name: str,
    target: str,
    result: GuardResult,
    decision: str,
    *,
    matched_override: str | None = None,
    reason_override: str | None = None,
) -> int:
    """写一条 self_guard_events · Insert one self_guard_events row.

    记录完整审计上下文：谁（operator_profile）× 什么身份（operator_role）+
    什么模式（mode：production / developer）× 目标分类（target_class）× 目标 ×
    原因 × 决策。身份放行（如「开发者模式」改框架源码）**必留痕**。

    0.8.0 · #213：``matched_override`` / ``reason_override`` 给 grant 复用行用
    （``matched='grant:<grant_id>'``、``reason='grant reused: <pattern_key>'``）——
    仍然是同一条插入路径，``decision`` 仍是 ``deny|allow|approval`` 闭集。
    """
    db_path = audit_db_path()
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    try:
        _ensure_audit_schema(conn)
        matched = result.matched if matched_override is None else matched_override
        reason = result.reason if reason_override is None else reason_override
        cur = conn.execute(
            """INSERT INTO self_guard_events
               (tool_name, target, category, reason, decision, mode, matched,
                operator_profile, operator_role, target_class, unit, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                tool_name,
                target[:2000],
                result.category,
                reason[:1000],
                decision or result.decision,
                result.mode or _actor_mode(),
                matched[:500],
                result.operator,
                result.operator_role,
                result.target_class,
                result.unit[:200],
                time.time(),
            ),
        )
        conn.commit()
        return cur.lastrowid or 0
    finally:
        conn.close()


def audit_block(tool_name: str, target: str, result: GuardResult) -> int:
    """记录一次拦截事件 · Record a SelfGuard block event.

    Returns: 行 id · row id.
    """
    return _audit_insert(tool_name, target, result, result.decision or "deny")


def audit_allow(
    tool_name: str,
    target: str,
    result: GuardResult,
    *,
    matched: str | None = None,
    reason: str | None = None,
) -> int:
    """记录一次「身份放行」事件 · Record an identity-granted pass-through.

    管理员改配置 / 开发者模式改框架源码必须留痕（否则「身份放行」成了无痕操作）：
    行内含 operator_profile / operator_role / mode / target_class / target。

    0.8.0 · #213：grant 复用走同一条插入路径（``decision='allow'``、
    ``matched='grant:<grant_id>'``、``reason='grant reused: <pattern_key>'``）。
    """
    return _audit_insert(
        tool_name, target, result, "allow",
        matched_override=matched, reason_override=reason,
    )


def audit_grant_event(
    *,
    matched: str,
    reason: str,
    tool_name: str = "approval.grants",
    target: str = "",
    decision: str = "allow",
) -> int:
    """写一行 grant 审计（降级 / 拒绝授予 / 撤销）· One grant audit row.

    0.8.0 · #213（设计 §7.4）：``decision`` 仍是 ``allow``（本次照批）/ 闭集三值，
    ``matched='grant_refused:<reason>'`` 或 ``grant_revoked:<grant_id>``。
    失败不抛（调用方已批的结果不得因为审计缺失而翻转）。
    """
    operator, role = _actor_identity()
    carrier = GuardResult(
        category="",
        decision=decision,
        reason=reason,
        mode=_actor_mode(),
        operator=operator,
        operator_role=role,
    )
    return _audit_insert(
        tool_name, target, carrier, decision,
        matched_override=matched, reason_override=reason,
    )


def _record_admin_pass(tool_name: str, target: str, result: GuardResult) -> GuardResult:
    """身份放行留痕 · Audit identity-granted pass-through, then return the result。

    只有「命中保护对象但被身份判据放行」（decision=allow 且带 category）才留痕；
    普通放行（未命中任何保护对象）不写库，避免审计噪音。审计失败不阻断判定。
    """
    if result.blocked or result.decision != "allow" or not result.category:
        return result
    try:
        audit_allow(tool_name, target, result)
    except Exception as exc:  # pragma: no cover - 审计失败不得改变判定
        print(f"[self_guard] ⚠️ audit pass-through failed: {exc}", flush=True)
    return result


def list_events(limit: int = 50) -> list[dict]:
    """查询拦截事件（最近在前）· List recent SelfGuard events (newest first)."""
    conn = sqlite3.connect(audit_db_path())
    try:
        _ensure_audit_schema(conn)
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT * FROM self_guard_events ORDER BY created_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


# ── 审批（需明确授权的档）· Approval (the gated tiers) ──────────────

# 引擎/适配器由 Gateway 启动时注入（对齐 story_delete 的 set_approval_deps 模式）
_engine: Any = None
_adapter: Any = None
APPROVAL_TTL_SECONDS = 600

#: 默认审批动作名（历史口径：框架 / 运行时**改动**）· Default approval action name.
_APPROVAL_ACTION_DEFAULT = "code.modify"

#: 类别 → 审批动作名 · Per-category approval action name.
#  kill 闸门（v3.0）是**另一件事**：终止一个进程不是改代码 ⇒ 单独登记。
#  卡片标题会把动作**直接显示**给人类（``approval.action_labels`` 的人话标签；
#  未登记的 action 回退原文）⇒ 名不副实（拿「代码修改」的名去要一次杀进程的
#  授权）会让人点错卡。
_APPROVAL_ACTION_BY_CATEGORY: dict[str, str] = {
    "self_process": "self.process",
}


def approval_action_name(result: GuardResult) -> str:
    """这次审批是什么动作 · The approval action name for a guard result.

    没登记的类别 ⇒ :data:`_APPROVAL_ACTION_DEFAULT`（既有判据的行为**一字不改**）。
    """
    return _APPROVAL_ACTION_BY_CATEGORY.get(result.category, _APPROVAL_ACTION_DEFAULT)


def set_approval_deps(engine: Any, adapter: Any) -> None:
    """注入审批引擎 + 适配器 · Inject approval engine + adapter (Gateway startup)."""
    global _engine, _adapter
    _engine = engine
    _adapter = adapter


def set_session(chat_id: str = "", agent_profile: str = "") -> None:
    """设置当前会话上下文（``contextvars``，**可跨线程 / 跨任务传播**）· Set session context.

    ``run_feishu`` 每条消息在独立线程调用（``set_session(chat_id, <归因身份>)``）；
    随后 ``_run_async`` 以 ``copy_context()`` 把上下文交给执行线程 ⇒ 工具执行里
    触发的审批卡能定位回当前会话（Flute-10 · F1；线程隔离语义不变，不串号）。

    想从别的线程显式继承本上下文，用 ``contextvars.copy_context()`` 后
    ``ctx.run(fn)``；**不要**把这里改回进程级全局变量。

    Args:
        chat_id: 来源会话（无会话上下文 ⇒ 空串 ⇒ 审批层回落 home channel）。
        agent_profile: 归因身份（留痕 / 审批 ``requester``）。**传入的是
            「谁声明了自己」** —— 未显式声明就传空串，由消费端如实记未知，
            不要拿运行身份的默认回落值来顶替（见 ``roles.env_profile_id``）。
    """
    _session_chat_id.set(chat_id)
    _session_agent_profile.set(agent_profile)


def session_chat_id() -> str:
    """当前会话 chat id（未设置 ⇒ 空串）· Session chat id ("" when unset)."""
    return _session_chat_id.get() or ""


def session_agent_profile() -> str:
    """当前归因身份（未设置 ⇒ 空串）· Session agent profile ("" when unset)."""
    return _session_agent_profile.get() or ""


def set_session_id(session_id: str = "") -> None:
    """设置当前运行时 session id（``contextvars``，可跨线程 / 跨任务传播）。

    0.8.0 · #213：审批作用域 ``session`` 以 ``(profile, session_id, pattern_key)``
    为键；换会话 / 会话重置 / 进程重启 ⇒ 自然 miss（设计 §3.2）。
    非会话回合（cron / CLI）显式传空串 ⇒ 不建 session grant（fail-closed）。
    """
    _session_id.set(session_id or "")


def session_id() -> str:
    """当前运行时 session id（未设置 ⇒ 空串）· Session id ("" when unset)."""
    return _session_id.get() or ""


#: 审批请求暂停（**执行作用域**，ContextVar）· No interactive approval in this scope.
#: 子智能体（subagent worker）没有可交互的人类审批通道：它触发的 P0 审批
#: **必须直接拒绝**（fail closed、可恢复失败），绝不能发卡给某个人类会话死等 ——
#: 那会让子 run 卡在 running 等待一个永远不来的点击。语义对齐「Hermes 子智能体
#: 默认 auto-deny 危险操作（不 auto-approve）」。
_APPROVAL_REQUESTS_SUPPRESSED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "shepherd_self_guard_approval_suppressed", default=False
)


def suppress_approval_requests() -> contextvars.Token:
    """在当前执行上下文里停用交互式审批请求（子智能体作用域：直接拒绝）。"""
    return _APPROVAL_REQUESTS_SUPPRESSED.set(True)


def restore_approval_requests(token: contextvars.Token) -> None:
    """还原 :func:`suppress_approval_requests`（成对使用）。"""
    _APPROVAL_REQUESTS_SUPPRESSED.reset(token)


def approval_requests_suppressed() -> bool:
    """当前执行上下文是否停用了交互式审批请求。"""
    return bool(_APPROVAL_REQUESTS_SUPPRESSED.get())


def _scope_context(hint: Any) -> dict:
    """把 :class:`approval.pattern.ScopeHint` 变成 ``context["scope"]``（设计 §3.4 ③）.

    不可记忆 / 判不出来 ⇒ ``{"eligible": False}``（卡片照今天的样子，2 按钮 ·
    ``once``）。可记忆 ⇒ 闭集字段 + ``session_id`` / ``profile`` op 值 ——
    ``approval/engine.py::resolve`` 落库前会再判一次 ``eligible``（伪造 scope 不生效）。
    """
    if hint is None:
        return {"eligible": False}
    return {
        "eligible": True,
        "pattern_key": hint.pattern_key,
        "pattern_label": hint.pattern_label,
        "category": str(hint.pattern_key).split("|", 1)[0],
        "verb": hint.verb,
        "form": hint.form,
        "target": hint.target,
        "evidence": hint.evidence,
        "session_id": hint.session_id,
        "profile": hint.profile,
    }


def _grant_covers(
    hint: Any,
    *,
    tool_name: str,
    command: str,
    action: str,
    target: str,
    requester: str,
    chat_id: str,
    context: dict,
    result: GuardResult,
) -> bool:
    """查 grant；命中 ⇒ ``record_grant_covered`` + ``audit_allow(matched='grant:<id>')``.

    0.8.0 · #213（设计 §3.4 ④⑤ / §10.1）：只在「已经走到审批这一步」的请求上调用
    （``allow`` / ``deny`` 两档永不查 grant · I2；``suppress_approval_requests()``
    作用域在调用前已直接拒，同样不查 grant）。
    - 读不到 / 库坏 / 缺表 ⇒ 当「没有 grant」照常发卡（**绝不**因为读不到而放行）。
    - 写审计行失败 ⇒ 照常放行（已经命中有效授权，审计缺失不翻转判定）。
    """
    from ..approval import grants as _grants

    try:
        grant = _grants.lookup(hint.profile, hint.pattern_key, hint.session_id)
    except Exception as exc:  # noqa: BLE001 - §10.1 读失败 ⇒ 当没有 grant
        print(f"[approval-grants] read failed — asking as usual: {exc}", flush=True)
        return False
    if grant is None:
        return False
    try:
        _engine.record_grant_covered(
            action,
            target,
            grant=grant,
            risk_level="P0",
            requester=requester,
            chat_id=chat_id,
            context=context,
        )
    except Exception as exc:  # noqa: BLE001 - 记不上账 ⇒ 照常发卡（fail-closed 到问人）
        print(f"[approval-grants] record failed — asking as usual: {exc}", flush=True)
        return False
    try:
        audit_allow(
            tool_name,
            command,
            result,
            matched=f"grant:{grant.grant_id}",
            reason=f"grant reused: {grant.pattern_key}",
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不翻转已命中授权的判定
        print(f"[self_guard] ⚠️ grant audit failed: {exc}", flush=True)
    print(
        f"[self_guard] grant reused: {grant.grant_id} ({grant.scope}) {grant.pattern_key}",
        flush=True,
    )
    return True


async def request_code_modify_approval(
    tool_name: str,
    target: str,
    result: GuardResult,
) -> bool:
    """触发 code.modify P0 审批 · Request code.modify P0 approval.

    触发条件：判据结论为 ``decision="approval"``（框架源码在生产模式 / 人格 SOUL /
    其他保护对象的授权档）—— 与「当时处于什么流程」无关（旧 flow 机制已废弃）。

    0.8.0 · #213（审批作用域 · docs/design/approval-scope.md §3.4）：
      ③ 算 scope hint（``approval.pattern.derive_scope_hint``）⇒ 写进
         ``context["scope"]``（不可记忆 ⇒ ``{"eligible": False}``）。
      ④ 可记忆 ⇒ 查 grant（session → always）；命中 ⇒ ⑤ 不等待、不发卡。
      ⑤ 命中 ⇒ ``record_grant_covered``（审批行 ``decided_by='grant:<id>'``）+ 一行
         ``self_guard_events``（``decision='allow'``、``matched='grant:<id>'``）⇒ True。
      ⑥ 没命中 ⇒ 照常发卡（按钮 / 作用域选择由适配器决定 · M3）。

    Returns: 是否批准执行（拒绝/超时 → False，fail-closed）。
    """
    from ..approval.guard import approval_guard

    if approval_requests_suppressed():
        # 子智能体作用域：不等待人类输入（可恢复失败）—— 不发卡、不轮询、直接拒。
        # 0.8.0 · #213：这里也**不查 grant**（grant 不得越过这道 fail-closed 闸门）。
        print(
            "[self_guard] approval requests suppressed in this scope — denied (fail-closed)",
            flush=True,
        )
        return False

    if _engine is None or _adapter is None:
        print("[self_guard] approval engine/adapter not configured — fail-closed", flush=True)
        return False

    chat_id = session_chat_id()
    mode = result.mode or _actor_mode()
    action = approval_action_name(result)
    requester = session_agent_profile() or "agent:unknown"
    approved = False

    context: dict[str, Any] = {
        "tool": tool_name,
        "category": result.category,
        "mode": mode,
        "operator": result.operator,
        "operator_role": result.operator_role,
        "target_class": result.target_class,
        "reason": result.reason[:300],
    }

    # ③ 模式键与可记忆判定（纯函数 + fail-closed：判不出来 ⇒ 今天的行为，两按钮）。
    hint: Any = None
    try:
        from ..approval.pattern import derive_scope_hint

        hint = derive_scope_hint(tool_name, target, result)
    except Exception as exc:  # noqa: BLE001 - 作用域逻辑抛错绝不能放行或卡死
        print(f"[self_guard] scope hint failed — once only: {exc}", flush=True)
        hint = None
    context["scope"] = _scope_context(hint)

    # ④⑤ 查 grant：命中就记账放行（不等待、不发卡）。
    if hint is not None:
        if _grant_covers(
            hint,
            tool_name=tool_name,
            command=target,
            action=action,
            target=f"{tool_name}: {target}",
            requester=requester,
            chat_id=chat_id,
            context=context,
            result=result,
        ):
            return True

    async with approval_guard(
        action=action,
        # 目标**落全长**：截断发生在写入侧就再也找不回来（审批人看不到长命令的
        # 关键尾部参数 ⇒ 只能盲批）。展示层的截断由适配器负责，且必须**明说**。
        target=f"{tool_name}: {target}",
        risk_level="P0",
        requester=requester,
        chat_id=chat_id,
        context=context,
        timeout=APPROVAL_TTL_SECONDS,
        engine=_engine,
        adapter=_adapter,
    ) as req:
        approved = req.approved()
    return approved


# ── 拦截 / 批准消息构建 · Block & approval message builder ──────────

#: 批准后的那一句 —— 批准提示与 `format_block_message(approved=True)` 共用（#572）。
#: 只维护一份：两条路各写一句迟早会分叉。
APPROVAL_NOTE_SENTENCE = (
    "✅ 已获用户批准，本次执行 · User approved, executing this time"
)


def format_approval_note(result: GuardResult) -> str:
    """构建「已获用户批准」提示（随工具结果 prepend 给模型）· Build the approval note.

    #572：``decision="approval"`` 的调用被用户批准后，工具结果**自己要说清**
    「这次是用户点头放行的」—— 只留在 ``self_guard_events`` / ``approval_requests``
    里，模型看不到，于是回答用户「没弹审批卡」（拒绝 / 超时那条路本来就有
    :func:`format_block_message`，批准这条路以前什么都不说 —— 不对称）。

    标题**不写**「🚫 SelfGuard 拦截」：本次是**放行**，不是拦截。
    调用方只把它 prepend 到工具返回文本里，不写进文件内容 / 命令输出本身。
    """
    meta = _CATEGORY_META.get(result.category, {})
    label = meta.get("label", result.category)
    lines = [
        "✅ 用户已批准本次 SelfGuard 审批请求 · SelfGuard request approved by user",
        f"📂 类别 · Category: {label}",
    ]
    if result.operator:
        lines.append(
            f"👤 身份 · Identity: {result.operator} ({result.operator_role or 'no-role'})"
        )
    lines.append(f"🤖 动作 · Action: {approval_action_name(result)}")
    lines.append(APPROVAL_NOTE_SENTENCE)
    return "\n".join(lines)


def prepend_approval_note(note: str, text: str) -> str:
    """把批准提示拼在工具结果**前面** · Prepend the approval note to a tool result.

    空 note（没走审批 / 未批准）⇒ ``text`` 原样返回（逐字不变）。
    写在这一处是为了三条工具路径（terminal / write_file / patch）共用同一条拼法。
    """
    return f"{note}\n{text}" if note else text


def format_block_message(result: GuardResult, *, approved: bool = False) -> str:
    """构建返回给 LLM 的双语拦截提示 · Build bilingual block message for LLM.

    v2.5：审批分支由 **decision（身份 × 开发者模式 × 目标判据的结论）** 决定。

    ``approved=True`` ⇒ 交回 :func:`format_approval_note`（#572）：那条路的结果是
    **放行后真的执行**，再拿「🚫 SelfGuard 拦截」当标题会误导模型与读者。
    ``approved=False`` 的输出**逐字不变**。
    """
    if approved:
        return format_approval_note(result)
    meta = _CATEGORY_META.get(result.category, {})
    label = meta.get("label", result.category)
    lines = [
        f"🚫 SelfGuard 拦截 · Blocked by SelfGuard",
        f"📂 类别 · Category: {label}",
    ]
    if result.operator:
        lines.append(
            f"👤 身份 · Identity: {result.operator} ({result.operator_role or 'no-role'})"
        )
    lines.append(f"🔒 原因 · Reason: {result.reason}")
    # 替代操作**两档都给**（v3.0）：审批档只回一句「等审批」，模型会把它读成
    # 「这条路彻底不通」⇒ 放弃正当的收尾操作。它的替代操作恰恰是**更安全的那条路**
    #（`process(action="kill", proc_id=…)`：有句柄 ⇒ 范围已限定）。
    if result.replacement:
        lines.append(f"✅ 替代操作 · Instead: {result.replacement}")
    if result.decision == "approval":
        lines.extend([
            f"⏳ 已发送审批卡等待用户决策（{approval_action_name(result)} P0）"
            f"· Approval card sent, waiting",
            f"   批准后才执行 · Execute only after approval",
        ])
    return "\n".join(lines)


# ── 查询助手 · Query helpers ────────────────────────────────────────

def summarize() -> dict[str, Any]:
    """SelfGuard 状态摘要 · SelfGuard status summary (for debugging)."""
    _actor, _role = _actor_identity()
    return {
        "operator": _actor,
        "operator_role": _role,
        "developer_mode": _actor_developer_mode(),
        "mode": _actor_mode(),                # v2.5：production / developer（唯一判据来源）
        "service": SelfIdentity.service(),
        "processes": SelfIdentity.processes(),
        "protected_dirs": SelfIdentity.protected_dirs(),
        "protected_files": SelfIdentity.protected_files(),
        "pid": SelfIdentity.current_pid(),
        "engine_configured": _engine is not None,
        "adapter_configured": _adapter is not None,
    }
