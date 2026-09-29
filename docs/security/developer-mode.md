# 开发者模式与自我防护豁免 · Developer Mode & Self-Guard Exemption

> 本文档是「**`developer_mode` ⇒ 框架源码豁免**」×「**`role` ⇒ 管理权限**」
> 两个**正交维度**的**唯一真源**。

---

## 一、背景与问题

- **现状**：代理修改**框架源码**（`src/`）⇒ 即使是管理员角色，**仍走 P0 审批**
  ⇒ ⇒ **授权卡发不出去时，管理员无法推进框架修复**（实测阻塞）
- **旧机制**：曾按**流程**判定一个模式（BUSINESS / DEVELOPMENT）
  ⇒ ⇒ 🔴 **该机制不再需要**：**由「管理员角色 ＋ 开发者模式」取代** ——
  **语义显式、可审计、可配置**

---

## 二、两个正交维度

### 2.1 管理员角色（沿用既有）

- 取自 **`profile.yaml` 顶层 `role` 字段**（既有机制，**不新增**）
- **管理员** = `platform-admin`
- 未声明 / 未知 / 文件缺失 ⇒ **`standard`**（既有兜底，不变）

### 2.2 开发者模式（**新增**）

- **显式配置**（**profile 级**）：

```yaml
# profile.yaml
developer_mode: true    # 开发者模式
                        # false / 缺省 ⇒ 生产模式
```

- 🔴 **不按流程推断**、🔴 **不看运行时上下文** —— **只看这个显式开关**
- ⇒ 理由：**豁免是安全决策 ⇒ 必须显式、可审计、可预期**
- **默认**：**缺省 ⇒ 生产模式**（fail-closed）

---

## 三、豁免规则（**框架源码 `src/` 层面**）

> 🔴 **解耦后（2026-09-25）**：本节档位**只看 `developer_mode`**，与 `role` **无关**。
> 管理类操作（profile 配置 / data 等保护目录 / 实例 SOUL / L2 共享技能）**只看 `role`**，
> 与 `developer_mode` 无关 —— 裁定与理由见 §三·补。

### 档 1 · 开发者模式 ⇒ **免审批**

- **框架源码（`src/`）的读写 ⇒ 直接放行**（**不再要求 `platform-admin`**）
- 🔴 **仍必须留痕**：**谁 × 什么身份（角色 ＋ 开发者模式）× 改了哪个文件**

### 档 2 · 管理员（生产模式）⇒ **需明确授权**

- **`role: platform-admin` 且无 `developer_mode`** ⇒ **可改**，但**必须走授权**（授权卡）
- ⇒ ⇒ **这是当前被阻塞的路径**（授权卡发不出去 ⇒ 需另行修复）

### 档 3 · 两者皆无 ⇒ **拒绝**

- **既无 `developer_mode`、又非 `platform-admin`** ⇒ **框架源码拒绝**（fail-closed）
- ⇒ 反面同样成立：**`role` 单独不构成代码放行**，**`developer_mode` 单独不构成管理放行**

---

## 三·补 · 🔴 解耦裁定（2026-09-25）

> **用户裁定**：「**开发者允许去改框架代码，但其他管理的事情别让开发者去做**。
> 将功能耦合解开 ⇒ 一个体系内的**多个不同角色都可以改进代码**，但**管理仍要更收束**。」

### 判据（解耦后）

- **改框架源码（`src/`）** ⇒ 🔴 **只看 `developer_mode`**
  - **`developer_mode: true` ⇒ 免审批放行**（**仍需管理员角色吗？不需要** ✅）
  - **缺省 / `false` ⇒ 拒绝**（fail-closed）
- **管理类操作** ⇒ **只看 `role`**（`platform-admin` / `skill-admin`）
  - **改 profile 配置** ／ **data 等保护目录** ／ **实例 SOUL** ／ **L2 共享技能**
  - ⇒ 🔴 **与 `developer_mode` 无关** —— **开发者不等于管理员**

### 两个维度**正交**（互不推导）

- **`developer_mode: true`** ⇒ **只回答「能不能改框架代码」** ⇒ **不获得任何管理权限**
- **`role: platform-admin`** ⇒ **只回答「能不能做管理操作」** ⇒ **不代表能改框架代码**（须 `developer_mode`）

### 典型角色配置

- **管理员 ＋ 开发者**：`role: platform-admin` ＋ `developer_mode: true`
  ⇒ **改代码 ＋ 管理**（两个维度都有）
- **纯开发者**：`developer_mode: true`（**无** `role`）⇒ **只能改框架代码**，**不能管理**
- **普通实例**：两者皆无 ⇒ **只读**（生产模式）
- **其他角色**（如 `skill-admin`）：`role` 只决定**管理**范围，代码仍需 `developer_mode`

### 理由

- **解耦**：改代码的能力**不再绑定**管理员身份 ⇒ **体系内多个角色都能改代码** ✅
- **收束**：管理权限**仍由 `role` 严格控制** ⇒ 不被「开发者」身份放大 ✅

---

## 三·补二 · git 本地提交 × 远程推送（2026-09-25）

> **用户裁定**：
> 「**Git 提交应该是一个开发者的一个豁免的一个权利**。」
> 「**推送远程肯定要人类确认才能推送，这个是不能豁免，这个必须得发授权**。」

### 为什么需要这一节

- **问题**：`git commit` 是**仓库级写**（目标不是一个 `src/` 文件）⇒ 既有判据按
  **保护目录**把仓库根归到「其他保护目录」档 ⇒ **开发者模式也拿不到代码维度的豁免**
- **后果**：授权卡发不出去时 ⇒ `commit` 直接超时、**HEAD 不动**（实测两次）
- ⇒ **本地提交与远程推送必须分开判**：一个是**可回滚**的本地动作，
  一个是**不可逆**的对外发布

### ① 本地提交（`git commit`）⇒ 代码维度（纳入开发者豁免）

- 判据**只看** `developer_mode`（`role` 不参与）—— 与 §三 的档 1 / 档 2 / 档 3 同表：
  - **`developer_mode: true`（不限角色）⇒ 免审批放行** ＋ **留痕**
    （谁 × `role` × `developer_mode` × **仓库** × **命令摘要**）
  - **管理员（生产模式）⇒ 审批**；**两者皆无 ⇒ 拒绝**（fail-closed）
- **理由**：本地提交**可回滚**（`reset` / `rebase` 都可）⇒ 是**开发者的基本权利**
- **适用边界**（三种情形回落到原判据，**不放宽**）：
  1. 命令里**没有框架仓库** ⇒ 其他仓库的提交不归框架自我保护管辖（行为不变）
  2. 命令里有 `git push` ⇒ 由推送闸门处理（更强）
  3. 命令文本命中**保护文件**（框架内置 SOUL / 凭据 / 密钥 / 审计库）⇒ 铁底线优先

### ② 远程推送（`git push`）⇒ 任何身份一律审批，**绝不豁免**

- **无论什么身份**（含 `developer_mode: true` ＋ `platform-admin`）⇒ **一律走审批**
- **不依赖**命令里是否出现保护路径 —— 推送本身就是仓库级远程动作
- **理由**：对外发布动作**不可逆** ⇒ **必须人类确认**（审批通道 = 人类授权）
- 🔴 **不得因 ① 的豁免而顺带放宽推送**：组合命令（`git commit -m x && git push`）里
  **推送优先** ⇒ 判据是 `approval`
- 新增目标分类 **`remote`**（审计 `target_class`）⇒ 审计行一眼可辨「远程发布闸门」

### ③ 其余 git 写动词 ⇒ 维持既有行为

- `checkout` / `reset` / `rebase` / `merge` / `stash` / `am` ⇒ **逐字不变**
- （它们的检测面与只读形态判定见 `docs/security/self-guard.md`）

---

## 四、🔴 永不豁免（**任何档都不放行**）

以下内容**不在开发者模式的豁免范围**，**即便同时具备开发者模式与管理员身份**也需明确授权：

1. **人格定义（SOUL）** —— 含**框架内置 SOUL**（随代码分发、**不在实例目录下**）与**实例自有 SOUL**
   - ⇒ 理由：**人格是身份定义** ⇒ 改它等于**换人** ⇒ **必须明确授权**
2. **凭据 / 密钥 / 审计库** —— **铁底线**（既有规则，**任何身份不可碰**）

---

## 五、旧机制的处理

- **废弃**「按流程判定模式」的旧机制（BUSINESS / DEVELOPMENT）
  ⇒ ⇒ **它不再参与任何豁免决策**
- **取代关系**：
  - 「是否开发者」⇒ **`developer_mode` 显式开关**
  - 「是否管理员」⇒ **`role` 字段**（既有）
- ⇒ 🔴 **不得保留两套并行判据**（避免语义漂移）

---

## 六、验收标准

1. **开发者模式（不限角色）** ⇒ **框架源码直接放行 ＋ 留痕**（贴证据）
2. 🔴 **开发者模式（无管理员角色）⇒ 管理类操作仍被拒**：
   改 profile 配置 / 实例 SOUL / `data` 等其他保护目录 ⇒ **一律不放行**
   —— 证明**管理权限没有被开发者身份放大**
3. **管理员（生产模式）** ⇒ **框架源码需授权**（不得直接放行）
4. **两者皆无** ⇒ **框架源码拒绝**
5. **SOUL（内置 ＋ 实例）** ⇒ **任何档都需明确授权**（不得被开发者模式放行）
6. **凭据 / 密钥 / 审计库** ⇒ **任何身份拒绝**（不得被开发者模式放行）
7. **缺省即生产模式**（fail-closed）
8. **旧机制不再参与判定**（无并行判据）
9. **留痕字段齐**（谁 × `role` × `developer_mode` × 目标文件）
10. **不回归**：非源码路径（如 profile 配置、技能区）**行为逐字不变**
11. 🔴 **`developer_mode: true`（不限角色）⇒ 框架仓库的本地可回滚写免审批 ＋ 留痕**（贴证据）
12. 🔴🔴 **`git push` ⇒ 任何身份都需授权**（含 `developer_mode: true` ＋ `platform-admin`）
    —— 且**不得**因 11 而顺带放宽（组合命令里推送优先）
13. 🔴 **`developer_mode` 缺省 ⇒ 本地可回滚写 ⇒ 走审批**（生产模式管理员；两者皆无 ⇒ 拒绝）
14. 🔴 **git 判据的契约变更（v3.1）** —— 上一条 v2.8 的「其余 git 写动词（`checkout` /
    `reset` / `rebase` / `merge` / `stash` / `am`）行为逐字不变」已被**判据一致性裁决**取代：
    本地可回滚写（`add` / `commit` / `stash push|pop` / `rm` / `mv` / `apply` / `am` /
    `merge` / `rebase`）与框架源码 `src/` **同档表**（真源：
    [自我防护与审批](self-guard.md) §4.4）。**不放宽**的仍不放宽：
    ① `git push` 任何身份一律审批 ② 保护文件铁底线 ③ 丢弃 / 销毁形态由状态层预检按后果
    分档（会丢 ⇒ 审批；不可逆 ⇒ 拒绝）；`pytest tests/` 一次性全量通过

---

## 七、实现落点（v2.5 落地）

> 判据、开关解析、提示词边界与旧机制移除的代码位置；部署迁移见本节末。

- **判据** —— `src/shepherd/security/self_guard.py`
  - `_self_modify_result`：判据表（档 1 / 档 2 / 档 3 ＋ 永不豁免）；
    **档 1 只看 `developer_mode`**（`role` 不参与）—— 见 §三·补 解耦裁定
  - `_is_profile_soul_path` / `_TARGET_SOUL`：**实例自有 SOUL** 分类（框架内置 SOUL 走
    `protected_files` 铁底线）
  - `_actor_developer_mode` / `_actor_mode`：把开关读成 `mode`（production / developer）
  - `_git_push_gate` / `_git_local_write_guard`（v2.8 的 `_git_commit_guard` → v3.1 扩为
    **一类**本地可回滚写）：git 判据扩展 —— **远程推送 ⇒ 任何身份
    一律审批**（`check_command` 里排在自我修改判据之前，推送优先于本地写）；
    **框架仓库本地可回滚写**（`add` / `commit` / `stash push|pop` / `rm` / `mv` / `apply` /
    `am` / `merge` / `rebase`）**⇒ 代码维度**（显式 `tclass=_TARGET_FRAMEWORK`，走档 1 / 2 / 3）。
    共用辅助：`_git_invocations` / `_git_subcommands`（子命令识别）、
    `_framework_repo_in` / `_is_framework_repo_target`（命令里的框架仓库线索与归属判定）
  - `_TARGET_REMOTE`：远程发布目标分类（审计 `target_class`）；`replacement_remote_approval`
    为对应的提示文案
  - `_self_modify_result(tclass=...)`：显式目标分类覆盖（路径分类表达不出判据维度时用）
  - 审计列：`mode`（production / developer）＋ operator / role / target_class
    （**放行必留痕**，含档 1 的免审批放行）
- **开关解析** —— `src/shepherd/security/roles.py::get_profile_developer_mode`
  （现读现取；缺省 / 非布尔真 / 文件缺失 ⇒ 生产模式）
- **消费者** —— `src/shepherd/tools/{terminal,write_file,patch_tool}.py`
  （拦截与审批分支由判据结论 `decision` 驱动，不因本改动变形）
- **提示词边界** —— `src/shepherd/gateway/core.py::ContextAssembler._get_mode` →
  `src/shepherd/context/builder.py`：边界文案由**同一个开关**驱动，且与判据表一致
  （不再宣称「开发模式可以修改自己的 Soul」）
- **旧机制移除** —— `FlowMode` / `set_flow_mode` / `get_flow_mode` / `reset_flow_mode` /
  `determine_flow_mode` 整体删除；`SHEPHERD_FLOW_MODE` 环境变量与 kanban dispatcher 的
  注入一并移除（不再有任何按流程推断的判据）

### 部署迁移（需由用户 / 部署方执行）

- `profiles/<id>/profile.yaml`：旧键 `mode: development` ⇒ 新键 **`developer_mode: true`**
  - ⚠️ 旧键**不再被读取**（保留脚本 / 配置里的旧键不会有任何效果）
- `shared.yaml` 顶层 `mode:` 键同样不再被读取：开发者模式是**每 profile 显式声明**，
  没有实例级默认（缺省即生产模式）

