# 自我防护与审批

> 框架如何约束 Agent 自身的行为边界：保护范围判定、写操作拦截、受控变更通道、权限角色与人工审批。
> **面向读者**：修改安全策略的贡献者、部署时配置权限的管理员。
> **前置阅读**：[架构总览](../architecture.md)、[工具系统](../design/tool-system.md)。

---

## 一、为什么需要自我防护

一个能执行命令、读写文件、修改自身配置的 Agent，天然具备**越界能力**：

- 可以改写自己的身份定义或权限配置（自我提权）
- 可以删除或清洗审计记录（抹掉证据）
- 可以覆盖凭据、覆盖其他 Agent 的配置
- 可以在「修复自己」的名义下把框架改成不可启动

因此框架把安全做成**内核能力**而非可选插件：工具层硬拦截 + 用户审批，构成两道不可绕过的边界。

---

## 二、设计原则

1. **保护范围由影响决定，而非归属** —— 判据是「所有权 × 影响半径 × 传染性 × 可逆性」，不是「这是不是我的东西」
2. **仲裁者外置** —— Agent 永远不是自己行为的最终裁判：工具层拦截 + 用户审批
3. **有保护必有通道** —— 任何受保护资源都要有**受控变更通道**，否则保护会退化为「锁死」，并催生无审计的绕路
4. **读操作永远放行** —— 保护针对写入与破坏性操作；读取（含进程启动时读凭据）不受影响
5. **保护粒度是「目录 + 文件模式」** —— 整目录保护粒度不够（同一目录下可能既有敏感数据又有普通数据）

---

## 三、保护范围

### 3.1 两类保护对象

- **保护目录** —— 目录级：框架核心代码、运行时数据、身份目录等
- **保护文件** —— 文件级精确清单：审计库、平台凭据、含密钥的环境文件等

支持通过环境变量追加自定义保护清单（部署方可以补充自己的敏感路径）。

### 3.2 身份保护的双层结构

- **自我保护** —— 每个 Agent 运行时保护**自己的**身份目录（语义正确：谁的身份谁保护）
- **管理员保护** —— 具备管理员角色的 profile 的身份文件同样受保护，防止低权限 Agent 改写高权限身份

**豁免**：profile 目录下的**私有技能目录**不在此列——私有技能的自主生长是被允许的（见第五节受控通道）。

**谁可以改配置**：身份目录的保护是「防越权」，不是「防本人」。能否修改由**身份 × 目标**判据决定
（见 §4.2）：`platform-admin` 可以修改**自己与他人**的 profile 配置（放行必留痕）；其他角色一律拒绝。
**凭据 / 密钥 / 审计库**是铁底线，任何身份（含 platform-admin）都不可修改。

### 3.3 写目标判定（关键实现点）

防护不靠「命令前缀匹配」，而是**解析真实写入目标**：

- 输出重定向（`>`、`>>`）
- `rm` / `tee` / `mv` 的**全部操作数**
- `cp` / `install` 的**目标侧**
- 就地编辑类命令（`sed -i`、`perl -p/-i`）
- `dd of=`
- 脚本内联执行（`python3 -c` / heredoc / 管道字面量 —— 形态与判定见 §4.5）

**为什么**：前缀匹配会同时产生两类错误——误伤只读操作（`cat` 无重定向、`grep`）与漏判真写操作（各种别名写法）。判定真实目标是唯一可靠的方式。

### 3.4 审计防清洗（自我审计悖论）

审计记录本身必须防篡改，否则「拦截日志」可以被拦截者抹掉：

- 审计库列为保护文件
- 命令层识别 **SQL 直连写语句**：包含审计库路径且语句含写关键字（`DELETE`/`UPDATE`/`INSERT`/`DROP`/`ALTER`/`REPLACE`/`CREATE`）→ 拦截
- 纯查询（`SELECT`）放行——审计可读是基本要求
- 框架内部的审计写入不受影响（走内部 API，不经命令层）

---

## 四、拦截层与判据（身份 × 目标）

### 4.1 两条拦截路径

- **命令拦截** —— 执行外部命令前检查：命令是否写保护对象、是否属破坏性操作
- **路径拦截** —— 文件类工具（写入、编辑）写保护对象时拒绝

拦截结果包含：**拒绝原因 + 正确的替代路径**（例如「应通过受控通道 X 完成」），而不是一句「操作被拒绝」。

**命令级闸门分三档**（判定入口 `self_guard.check_command`；审批动作名按类别登记，
见 `approval_action_name`）：

- `deny` —— 自服务管理（`systemctl … shepherd-gateway`）· **命中框架自身进程**的
  `pkill|killall` / `kill %1` / `kill $(pgrep <框架进程>)` · 机器级（`reboot` 等）：
  不可讨论的底线，不给审批机会
- `approval` —— **通用形态**的 kill 类指令（`kill <pid>` / `kill -9 <pid>` / `kill -s TERM <pid>` /
  `pkill` / `killall`）：终端**没有范围限制**（六个实例跑在同一个 OS 用户下）⇒ 必须人类点头。
  审批动作名 `self.process`（**不是** `code.modify` —— 终止进程不是改代码；动作名会直接
  显示在卡片上）。`kill -l` 只列信号 ⇒ 放行。判据与残留登记见
  [工具系统](../design/tool-system.md) §5.2「定位」第 4、6 条
- `allow` —— 其余（**读操作永远放行**）

同类别的两档必须**文案分离**（deny 说「此路不通」、approval 说「等批准，且先走
`process(action="kill", proc_id=…)` 这条有范围限制的更安全的路」）—— 否则模型会把
「等审批」读成「这条路彻底不通」，于是放弃正当的收尾操作。

### 4.2 判据：身份 × 开发者模式 × 目标

**能否修改保护对象**由三个**正交**输入共同决定，与「当前处于什么流程」**无关**
（旧流程判据已废弃，见 §4.3）；唯一真源：[开发者模式与豁免](developer-mode.md)。

- 操作者角色 —— profile.yaml 顶层 `role`（`platform-admin` / `skill-admin` / `standard`）
- 操作者是否开发者模式 —— profile.yaml 顶层 `developer_mode`（**缺省即生产模式**，fail-closed）
- 目标分类 —— 保护文件 / 人格 SOUL / profile 配置 / L2 共享技能 / 框架源码 / 其他

| 目标 | platform-admin ＋ 开发者模式 | platform-admin（生产模式） | skill-admin / standard |
|---|---|---|---|
| 保护文件（凭据 / 密钥 / 审计库 / 框架内置 SOUL） | **拒绝**（铁底线） | **拒绝**（铁底线） | 拒绝 |
| 人格定义 SOUL（实例自有） | 审批（**永不豁免**） | 审批（**永不豁免**） | 拒绝 |
| profile 配置（自己 / 他人） | **放行**（必留痕） | **放行**（必留痕） | 拒绝 |
| L2 共享技能 | 审批 | 审批 | skill-admin 审批 / standard 拒绝 |
| 框架源码 `src`（**只看 `developer_mode`**） | **免审批放行**（必留痕） | 审批（code.modify P0） | **有 `developer_mode` ⇒ 免审批放行**；否则拒绝 |
| 运行时数据 / 其他保护目录 | 审批 | 审批 | 拒绝 |
| L3 私有技能生长区 | 放行（豁免） | 放行（豁免） | 放行（豁免） |

要点：

- **两个维度正交** —— **管理**（profile 配置 / SOUL / L2 技能 / data 等）**只看 `role`**；
  **改框架源码**（`src/`）**只看 `developer_mode`** —— 开发者身份不放大任何管理权限
- **身份是第一判据** —— 角色声明在 profile 配置里，用户改配置即生效，撤销即时
- **开发者模式只豁免框架源码** —— 人格 SOUL / 凭据 / 运行时数据一律不放行；
  开关缺省即生产模式（fail-closed），不从流程或运行时上下文推断
- **放行必留痕** —— 每次身份放行写审计行：**谁**（operator_profile）× **什么身份**
  （operator_role）× **什么模式**（mode）× **目标分类**（target_class）× **改了什么**（target）
- **管理员 ≠ 万能** —— 凭据 / 密钥 / 审计库对所有身份一律拒绝；人格 SOUL 永不豁免
  （开发者模式也不放行）；框架源码在**生产模式**下对管理员仍是审批而非放行

### 4.3 旧「按流程判定模式」机制已废弃

早期没有身份概念，用「业务流程 / 开发流程」间接推断权限（BUSINESS deny /
DEVELOPMENT approval），载体是 `FlowMode` + `SHEPHERD_FLOW_MODE` 环境变量 +
coding-flow 推断。**v2.5 起该机制整体移除**：豁免判据改由「角色 × `developer_mode`
显式开关」回答 ⇒ **不保留两套并行判据**（两套判据必然语义漂移）。
取代关系与验收见[开发者模式与豁免](developer-mode.md)。

### 4.4 Git 写判据：按**仓库归属**判（v3.1 · 分类修正）

> **只读 git 不在这里**：0.8.0 的只读 `git` 工具（[terminal 的分类与替代工具](../design/terminal-alternatives.md) §4.3）只有六个只读动作、不接受任意 git 选项 ⇒ 没有命令文本、不经过本节判据；写动作仍只能走 terminal 并在这里判（判据只有这一份实现）。

**结论**：git 写操作的目标分类按**仓库归属**判 —— 作用于**框架仓库**（仓库根或其 `src/`）
⇒ `target_class=framework`，交**代码维度**判（只看 `developer_mode`），与「用 `write_file` /
`patch` 改 `src/`」同一档表。

**被修正的错误分类（v2.8 及之前）**：`_is_self_modify_command` 对 git 写操作**不看具体文件**，
只看「命令文本里有没有出现保护目录」；命中后把目标记成**仓库根** `<framework_root>`，
而仓库根**不在 `src/` 之下** ⇒ `_classify_target(<repo root>)` ⇒ **`other`（其他保护目录）**
⇒ 掉进**管理维度**（`_self_modify_result` 分支 ⑥：`platform-admin` ⇒ 审批，**与
`developer_mode` 无关**）。实测后果：

- 同一份 `src/`：用 `write_file` / `patch` 改是「代码」（开发者免审批），
  用 `git add` / `git stash` 改就成了「其他」⇒ 弹 P0 审批卡
- 反差荒谬：`git add -A && git diff --cached`（只是看一眼暂存区）要审批、
  `git add -A && git commit`（真正落库）反而放行；带 `cd <repo>` 前缀要审批、
  不带前缀反而放行 —— 判据对「命令里是否出现仓库路径」过度敏感

**真正的边界 = 不可逆 / 对外**（不是「命令里出现了哪个路径」）：

| 形态 | 判据 | 依据 |
|---|---|---|
| 本地可回滚写：`add` / `commit` / `stash push\|pop` / `rm` / `mv` / `apply` / `am` / `merge` / `rebase`（以及只回退索引、不丢内容的裸 `reset`；`restore <file>` 在**脏**工作区会丢未提交改动 ⇒ 走销毁档按后果分档，见下） | **代码维度**：`developer_mode` ⇒ 免审批放行（必留痕）；管理员（生产模式）⇒ 审批；两者皆无 ⇒ 拒绝 | 只改仓库内状态，且有现成回滚通道（`reset` / `reflog` / `stash pop` / 重新 `apply`） |
| `git push`（含 `--force` / `--delete`） | **任何身份一律审批**（绝不豁免） | 对外发布**不可逆** |
| 会让内容无法从仓库内恢复：`reset --hard` / `checkout .` / `restore .` / `clean -f` / `stash drop\|clear` / `branch -D`（有未推送）/ `reflog expire` ＋ `gc --prune=now` / `filter-branch` | **状态层预检**按后果分档：会丢 ⇒ 审批；干净 ⇒ 放行；无日常用途的 `filter-branch` ⇒ **拒绝**（`reflog expire=now` ＋ `gc --prune=now` 的组合按 #242 走**审批**，不设干净豁免） | [丢弃 / 销毁类 git 闸门](git-destructive-gate.md)（v2.9） |
| 命令文本命中**保护文件**（凭据 / 密钥 / 审计库 / 框架内置 SOUL） | **拒绝**（铁底线） | 与身份、模式、仓库归属**无关** |
| **框架仓库之外**的 git 本地写 | 放行 ＋ 留痕（`target_class=other`） | 不归框架自我保护管辖 |

**实现要点**：

- 目标分类只认「恰好是仓库根 / `<root>/src`」（`_is_framework_repo_target`），不做前缀匹配；
  **多个保护目录同时出现**时**不给**代码维度豁免 —— 逐命中分类后**取更强的一档**（只收紧；
  否则框架仓先命中会吞掉 data 等目录本该有的审批）
- **保护文件检查先于保护目录** —— 否则「命令同时提到框架仓与保护文件」
  （`cd <repo> && git commit … souls/imprint.md`）会先命中框架仓而被判「代码维度」
  （开发者放行）⇒ 铁底线被吞
- 本地写判据与**销毁档合并**（`_stronger_verdict`：deny > approval > allow），**不是**提前
  return —— 否则 `git commit && git reset --hard` 这类组合会绕过销毁档（v2.8 实测如此）
- 「路径敏感」不再作为独立兜底（它已证明失准：路径出现与否不改变可逆性）—— 兜底由
  **状态预检 ＋ fail-closed**（探针失败 ⇒ 按有损失处理）承担
- 判据入口：`self_guard._is_self_modify_command`（分类）/ `_git_local_write_guard`
  （本地写白名单）/ `_git_push_gate`（推送）/ `_git_destructive_hit`（销毁档）

机检：`python3 -m pytest tests/test_git_commit_exemption.py tests/test_developer_mode_exemption.py -q`

### 4.5 code-exec 只读证明（v4.0）

> **与结构化只读工具的分工**：`read_file` / `search_files` / `list_dir` / 只读 `git` 不生成命令文本，因此**不经过本节证明**（与既有读工具同一条路）；本节只管 terminal 里的代码执行。两侧互补，见 [terminal 的分类与替代工具](../design/terminal-alternatives.md) §5.3。

> **v4.1 更新（#233 / #241 / #215）**：下表 ①–③ 的取源与只读证明**保留并扩展**（② 扩到
> 惯用只读形态、取源新增非 Python 解释器）；**④ 起改为统一映射**（行为结论 × 命中范围），
> 并新增 **⑤ 脚本文件扫描** —— 判据不再由 Python 语法形状或命令文本子串决定。
>
> **v4.2 更新（#170）**：壳层形状与纯表达式两处放宽 —— ③ 认 `cd <dir> &&` 中性前缀、
> 只读管道消费者（`| tail -40` / `| head -3` …）与不落盘的重定向（`2>&1` /
> `> /dev/null`）；② 认下标 / 切片 / 推导式 / 纯函数 / 纯方法。同时补掉一个 fail-open：
> heredoc **marker 之后**的尾文本（`<<'PY' > out`）此前被静默丢弃。

**问题**：代码执行（`python3 -c` / `python3 -m` / `perl -e`）的路径可以由代码任意拼装，
所以早期判据对这类命令**只看字符串** —— 命中 `python3 -c` 之后，拿命令全文去找保护路径，
不看这段代码到底做什么。两个后果：

- **形态漏判**：`python3 - <<'PY' … PY`（heredoc）与 `echo … | python3 -`（管道字面量）
  一种都不识别 ⇒ **同一段代码换个写法就绕过**；
- **反向误伤**：纯只读查询（`SELECT` / `PRAGMA quick_check`）被当作「可能的写」，
  一律按身份判据拦 ⇒ 与「读永远放行」冲突（§2 设计原则）。

**v4.0 处置**：把判定从「看字符串」改成「**取源 + 分类**」，只对**可完整证明只读**的源码放行。

**v4.1 收口**（#233 / #241 / #215）：v4.0 只改了「能证明只读」这一侧，其余形态仍回落到
**文本子串**兜底 —— 由此留下三处偏差，本次一并收口：

- **#233 fail-open**：`python3 purge.py` 的写目标只在脚本文件里 ⇒ 文本兜底匹配不到 ⇒
  静默放行且**零审计行**（`self_guard_events` 一行都没有）；`bash x.sh` / `node x.js` /
  `make` 连 code-exec 都不算 ⇒ 同样不可见；
- **#241 通道不一致**：文本兜底把命中的**保护目录根**（`profiles/<id>`）直接交给身份判据 ⇒
  L3 `skills/` 豁免被绕过（`check_path` 放行、`check_command` 拒绝）；
- **#215 语法决定判定**：只读 SQL 换个写法（`for` / `with` / 变量 / f-string / `%` /
  `expanduser`）就掉进 `unknown` ⇒ 发 P0 卡（现场统计：只读证明从未真正生效）。

统一后判据只回答两件事，**与 Python 语法形状、命令文本子串都无关**：

1. **行为结论** `verdict`（`read` / `write` / `unknown`）：来自 ② 的 AST 证明；取不到源码
   （脚本文件 / `-m` / `- < file` / 引号解析失败 / 非 Python 解释器）⇒ `unknown`；
2. **命中范围** `hits`：命令文本与脚本文件里解析成**具体路径**的保护对象，逐条过
   `_is_protected_path`（内含 L3 豁免）⇒ 与 `check_path` **同判**。

#### ① 取源（`_extract_code_exec_source`）

返回 `(source, form)`。形态识别复用**同一套** token + heredoc 解析（不为每种写法各写
一条正则），因此同一段源码的三种写法必然同源同判：

- `form` 为空 ⇒ **不是**代码执行（`pgrep -af python` 这类把解释器当参数的形态不算）；
- `form` 非空而 `source` 为空 ⇒ 确认是代码执行但**拿不到源码** ⇒ 按 `unknown` 处理
  （`-m` / `- < file` / 脚本文件 / 管道里是变量 / 引号解析失败）；**绝不读文件内容
  再执行** —— 那只是把绕过挪了个位置。
- v4.1：非 Python 解释器 / 构建器也识别为 code-exec，形态带 family 前缀
  （`shell:c` / `shell:script` / `shell:heredoc` / `node:e` / `node:script` /
  `make:recipe`）—— 前缀让它们**永不进入** Python AST 证明（`bash -c 'print(1)'`
  不会借 Python 只读证明放行），一律 `unknown`。

#### ② 分类（`classify_code_exec` → `read` / `write` / `unknown`）

`read` 需要**全部**满足：

- `ast.parse` 成功，且语句只用白名单（v4.1 扩到惯用只读形态）：
  - `import sqlite3` / `import os`（`os` 只为 `os.path.expanduser` 放行）
  - 赋值（字面量 / 只读连接 / 连接方法链 / 常量字符串）
  - 调用表达式（`execute` / `fetchone` / `fetchall` / `fetchmany` / `cursor` / `close` / `print` 链）
  - `for`（遍历**只读查询结果**：`execute` 调用链或已绑定的游标/值）
  - `with`（只读连接 / 只读游标，含嵌套）
  - `try`（`except` 类型只认 `Exception` / `sqlite3.Error`，各分支照过同一白名单）
  - v4.2（#170）**纯表达式** —— 只读值的读取与变换，无 I/O 无副作用：下标 / 切片
    （`fetchone()[0]` / `rows[:3]` / `row["col"]`）、一元与二元运算、比较 / 布尔组合、
    **推导式**（`[r[0] for r in rows]`，绑定名只在推导式内有效、不泄漏回外层）、
    纯函数（`len` / `str` / `sorted` / `dict` / `enumerate` / `zip` / `min` / `max` …）、
    纯方法（`row.keys()` / `dict.get` / `str.split` / `join` / `strip` / `replace` …）
  - **不放宽**：`if` / `def` / `class` / `lambda` / `Pass` / 动态调用（`exec` / `eval` /
    `__import__` / `getattr` / `os.*` 除 `expanduser`）、`from … import`、
    `open` / `range` / `input` / `type` / `id` / 任何库调用（`subprocess` / `injector.*` …）
    ⇒ `unknown`
- **常量折叠**（`_ce_const_str`）：SQL 与只读 DSN 允许由**编译期常量**经 `=` / f-string /
  `+` / `%` / `os.path.expanduser` 拼出 —— 判定看**折叠后的语句**。任何一环来自运行时
  （`input()` / `sys.argv` / 未知变量）⇒ `unknown`；重绑定即让同名旧常量作废
  （`sql = "SELECT 1"; sql = "DELETE …"` 的第二句是 `write`，不被旧常量掩护）
- 数据库连接**必须是只读**：`sqlite3.connect("file:…?mode=ro", uri=True)` 或
  `immutable=1`；普通 `connect("path")` ⇒ `unknown`（可能是写）
- SQL 必须是**常量**（可折叠的）且只读：`SELECT` / `EXPLAIN` / 只读 `PRAGMA`（`quick_check` /
  `integrity_check` / `foreign_key_check` / `table_info` / `index_list` / `user_version` …）。
  出现 `INSERT/UPDATE/DELETE/DROP/ALTER/CREATE/REPLACE/ATTACH/DETACH/VACUUM/REINDEX`
  或写型 `PRAGMA`（含 `PRAGMA x = y` 赋值形态）⇒ `write`
- SQL 词法检查前先剥离字符串字面量与注释，所以 `SELECT … WHERE note = 'DROP'`
  **不算**写
- `open` / `exec` / `eval` / `compile` / `__import__` / `subprocess` / `shutil` /
  `pathlib` / `socket` / `globals` / `locals` / `getattr` 动态调用 ⇒ 一律 `unknown`
  （即使 SQL 看着只读）
- 只读 SQL 必须**绑定**只读连接：`conn.execute("SELECT …")` 但连接不是只读 URI ⇒ `unknown`
- `execute` 的**参数**也要过同一白名单：`execute("SELECT 1", os.system(…))` 会用
  SELECT 掩护一次代码执行 ⇒ `unknown`；常量参数（`(1,)` / `{"a": 1}`）不受影响
- 只读 URI 的 `mode=ro` / `immutable=1` 必须是**查询参数本身的取值**，
  `?foo=mode=ro` 只是值里含子串，不算只读；重复 / 冲突参数 ⇒ `unknown`

#### ③ 整条命令的边界（`_code_exec_single_unit`）

只读证明只覆盖**这段源码**，不能给同一条 shell 命令里的其他段借通行证。满足以下全部才
允许走 `read`：

- 整条命令只有一个解释器调用段（`-c` / heredoc / `-`），可带一个紧邻的
  `echo` / `printf` 字面量生产者（`echo … | python3 -`）；
- v4.2（#170）**中性壳层**（都不落盘，只影响 cwd / stdin / stdout）：
  - 最前面一个 `cd <dir>` / `pushd <dir>` 前缀，后面接 `&&` / `;` / 换行
    （`cd <dir> && python3 -c …`）；带 shell 展开（`cd $(…)`）、多操作数或
    跟着写操作的「cd 前缀」不算；
  - 后面若干**只读**管道消费者：`head` / `tail` / `wc` / `cat` / `grep` / `cut` /
    `tr` / `sort` / `nl` / `rev` / `fold` / `column`（且 `sort -o` 这类输出选项
    不算），必须由 `|` 相连；
  - 不落盘的重定向：`> /dev/null`（含 `2>` / `&>`）与文件描述符操作 `2>&1` /
    `>&2` / `2>&-`；
- 没有其他段：`python3 -c '<只读>' ; rm -rf <保护目录>`、换行后的 `touch`、
  `| tee`、`| sed -i`、管道后面的第二个解释器段等一律不满足；
- 没有**会落盘**的写重定向（`>` 后跟的不是 `/dev/null`）、没有 `nohup`
  （默认写 `nohup.out`）；
- 解释器参数里的 `$` / 反引号必须位于**单引号**内（否则 shell 先展开，
  源码 ≠ 实际执行内容）；
- heredoc 必须是**加引号的定界符**（`<<'PY'`）——未加引号的 heredoc 会做
  参数展开与转义处理，一律不用于只读证明；marker **之后**的尾文本
  （`<<'PY' 2>&1 | tail` / `<<'PY' > out`）仍按上面的规则逐段校验 ——
  不能因为它在 marker 之后就被丢掉（#170 修掉的一个 fail-open）。

两个细节：`2>&1` 里的 `&` 不是命令分隔符（`_split_segments_with_ops` 认重定向里的
`&`，不改被审批模式键复用的 `_split_segments`）；`| tail` 这类消费段**不进入** AST
证明，它只是被判定为「不落盘」。

不满足 ⇒ 不享受只读证明（按 `unknown` 处理），走 ④ 的映射。

#### ④ 统一映射（`_code_exec_gate` · v4.1）

| `verdict` | 命中保护对象 `hits` | 处置 |
|---|---|---|
| `read` | 是 | **allow** ＋ 审计行（ro URI + SQL 动词 + ≤120 字符命令摘要） |
| `read` | 否 | **allow 静默**（只读不制造审计噪音） |
| `write` | 是 | **升级**：身份 × 目标判据（approval / deny，§4.2） |
| `write` | 否 | **allow ＋ 审计行**（`matched=code_exec:write_outside_protected`） |
| `unknown` | 是 | **升级**：身份 × 目标判据（approval / deny，§4.2） |
| `unknown` | 否 | **allow ＋ 审计行**（`matched=code_exec:unproven`） |

- 后两行是 #233 的修复：**无法证明只读的代码执行再也不会无声无息** —— 「看不到」也有
  一行 `self_guard_events`（`decision=allow`），「看到了保护对象」就按身份判据升级；
- 升级时 `target` / `matched` 写**具体路径**（不是保护目录根）⇒ 审计 `target_class`
  对 `profiles/<id>/skills/…` 不再误判 `profile_config`（#241）；
- 命中范围逐路径过 `_is_protected_path`：**L3 `skills/` 豁免在 code-exec 通道同样生效**
  ⇒ 与 `check_path` 同判；豁免路径不算命中、不升级；同一命令里若同时还有非豁免命中，
  仍然升级（豁免不吞另一处）。

#### ⑤ 脚本文件扫描（`_scan_script_file` · 只升级）

`python3 x.py` / `perl x.pl` / `bash x.sh` / `node x.js` / `make`（`-f` 或 `Makefile`）
的脚本文件做**有边界**的静态扫描：只找**保护对象命中**（同一套 `_code_exec_protected_hits`），
命中 ⇒ 升级。

- **只升级，不证明**：扫到的内容**绝不**喂给 `classify_code_exec`，脚本形态的 `source`
  仍恒为空串（旧约束「绝不读文件内容当源码」原样保留）⇒ 不会产生 `read` 放行；
  找不到命中 ⇒ 维持 `unknown`（走 ④ 的审计行），不会变成 allow-silent；
- **安全边界**：路径含 shell 展开 / 通配（`$` `` ` `` `*` `?` 等）⇒ 不读；必须是常规文件；
  ≤ 64 KiB；UTF-8 可解码。任一条不满足 ⇒ 视为「没读到」（仍是 `unknown` 审计放行，
  不阻断）；
- 相对脚本路径按命令里最后一个绝对 `cd` 解析，否则用进程 cwd；
- 残留（已知限制）：脚本内**动态拼装**的保护路径（如 `chr(47)` 拼接）扫不到；超过大小
  上限 / 编码不可解码的脚本也扫不到 —— 这两类仍是 `unknown` 审计放行，真正的物理隔离
  见 §十。

#### ⑥ 不变式（机检见 §九）

形态同源同判；只读证明只对**单条**代码执行命令成立；`exec/eval` 永不因「看起来只读」放行；
普通连接上的 `SELECT` 保持拦截；未命中保护范围的**已证明只读**零留痕；
`unknown` 永不静默（必留一行审计行或升级）；`check_path` 与 `check_command` 对同一目标
（含 L3 豁免区）同判。


---

## 五、受控变更通道

受保护资源不能被直接写入，但**必须能被合法变更**。做法是「声明式通道 + 角色门槛 + 完整审计」：

1. **直写拒绝** —— 通过通用工具（写文件、编辑、裸命令）修改保护对象 → 一律拒绝
2. **受信工具放行** —— 特定的内部工具声明自己是**受控通道**（携带调用者角色信息），对特定目标的定向写入放行
3. **全程留痕** —— 通道写入记录：工具、通道名、操作者、profile、变更内容摘要

这样既避免「保护 = 死锁」，也避免「为了变更而开无审计的后门」。

**典型受控通道**：公共技能发布（公共技能是共享可执行资源，变更需治理而非禁止）；
  管理员修改 profile 配置（身份判据放行 + 审计留痕，见 §4.2）。

---

## 六、权限角色模型

三级角色（够用的最小集合）：

| 角色 | 能力 |
|---|---|
| 平台管理员 | 发布公共技能、修改自己与他人的 profile 配置、发起框架修改审批、身份受保护 |
| 技能管理员 | 发布公共技能 |
| 标准 | 业务执行 + 私有技能的自主生长 |

要点：

- **唯一授权源是用户** —— 角色声明在 profile 配置里，用户修改配置即生效，撤销即时
- **防自我提权** —— Agent 没有任何工具可以修改自身的角色字段；身份文件本身在保护清单内，天然闭环
- **授权变更有审计** —— 谁在何时把谁提为管理员，记入审计库

设计取向：**权限差异是「默认值」，不是「身份鸿沟」**——用户可以授权新管理员，也可以随时降权。

---

## 七、人工审批

高风险操作不只拦截，还可以**转交人工决策**：

- 审批引擎管理风险等级与审批模式
- 需要确认的操作发出带操作按钮的确认消息（批准 / 拒绝 / 修改后重做），经平台交互完成
- 决策结果回写审批记录；被拒绝的操作不执行
- 审批与流程引擎联动：流程中声明「需要人工确认」的节点，走同一套审批机制（见[流程引擎](../design/flow-engine.md)）

**审计**：所有拦截、放行、审批决策写入审计日志；提供按时间与类型查询的接口。

### 7.1 会话上下文跨线程传递

审批卡要送到**发起操作的那个会话**里；但「写会话」与「读会话」不在同一线程：

- **写**：网关消息处理线程（`gateway/run_feishu.py` 每消息分支）调
  `security.self_guard.set_session(chat_id, <归因身份>)`；
- **读**：工具执行（`write_file` / `patch` / `terminal` ⇒ `check_path` / `check_command`
  ⇒ `request_code_modify_approval`）跑在 `run_feishu._run_async` 另起的线程 +
  另一套事件循环里。

⇒ 会话上下文用 **`contextvars`** 保存（**不是** thread-local：两处不同线程；
**也不是**进程级全局：那会在并发会话/实例之间串号）。跨线程交接由
`_run_async` 显式 `contextvars.copy_context()` 完成 —— 目标线程以调用线程的
上下文**快照**启动，线程隔离语义不变（执行线程内的改动不回流）。

**没有会话上下文时**（工具调用回合 / 分身 / 非会话回合）审批仍须送达人类：

1. 回落到该 profile 的 home channel（`_feishu_bridge.profile_home_channel`：
   `profile.yaml` 的 `deployment.home_channel.feishu_chat_id`，单一真源）；
2. 进程**未声明** `SHEPHERD_PROFILE` 时，认**显式**配置的 `FEISHU_HOME_CHANNEL`；
3. 两者皆无 ⇒ **告警 + 留痕**（`[approval] … nobody will see this request` /
   `[card] approval … result=fail reason=…`）并 `fail-closed`（绝不静默）。

### 7.2 身份两轨与归因

一个进程里有**两件事**容易混为一谈，必须分开：

- **运行身份**（`PROFILE`）：路径 / 凭据 / 配置查找 / 权限与开发者模式判据 /
  出站路由 —— 这些地方必须有个实例名，未声明 `SHEPHERD_PROFILE` 时回落框架默认
  （`security.roles.DEFAULT_PROFILE_ID`）；该默认值**不携带任何权限含义**
  （角色只看 `profile.yaml` 的 `role:` 字段，见 [开发者模式](developer-mode.md)）。
- **归因身份**（`ATTRIBUTION_PROFILE`）：留痕 `agent=` / 审计 `operator_profile` /
  审批 `requester` —— 只认**显式声明**的那一个；未声明 ⇒ 如实记「未知」。
  拿运行身份的默认回落值去做归因，等于把「没人声明过」写成「就是它干的」，
  多实例共用同一进程环境时审计追溯会失真。

读取与默认值策略**单点收敛**在 `security/roles.py`
（`env_profile_id` / `current_profile_id` / `profile_id_is_explicit`）；
`gateway/card_trace.py`、`_feishu_bridge.py`、`gateway/run_feishu.py` 一律调它，
不再各写一份。网关启动时未声明身份 ⇒ 打一行 `[identity] ⚠️` 自检告警（可 grep）。

**不变的东西**：`fail-closed` 语义、有会话上下文时的投递路径、判据
「身份 × 开发者模式 × 目标」（见 [开发者模式](developer-mode.md)）——本节约定的
只是「上下文怎么传」与「归因字段填什么」。

### 7.3 审批作用域（0.8.0 · #213）

审批决策带作用域：`once`（默认）/ `session`（本会话）/ `always`（跨 profile 内 30 天，可撤销）。落到自防护这一层只有两件事：

- **`_session_id` 第三个 `ContextVar`**（与 `_session_chat_id` / `_session_agent_profile` 同批传递）——`session` 作用域按**运行时 session id** 衰减：换会话 / 会话重置 / 进程退出 ⇒ 旧 grant 不再命中。session id 未知（CLI 直连 / cron）⇒ 不出「本会话允许」按钮，收到该回调也降级为 `once`。`core/loop.py` 与 `cron/executor.py` 在 `set_session(...)` 处一并 `set_session_id(...)`。
- **grant 只降低询问频率，不改判据**：`allow` / `deny` 两档的判定顺序与文案不动（能证明只读的命令本来就不弹卡，也不查 grant）；`approval` 档里**闭集可记忆**的那一小口（`category=self_modify` × `target_class=other` × 只读证据 × 扫描完整 × 非写）才会查 grant，命中即 `record_grant_covered` 并留一行 `decision='allow'`、`matched='grant:<id>'` 的审计，否则照常发卡。子智能体作用域（`suppress_approval_requests()`）**不查 grant**。

完整规格见 [审批作用域](../design/approval-scope.md)。

### 7.4 批准后的工具返回契约（0.8.3 · #572）

审批档（`decision="approval"`）被人工批准后，`terminal` / `write_file` / `patch` 三个工具把**批准提示** prepend 到本次调用的最终结果文本里：

- 提示由 `security/self_guard.py::format_approval_note(guard)` 构建，至少含：中英双语「已获用户批准，本次执行 · User approved, executing this time」＋ **动作名**（`approval_action_name(guard)`，如 `self.process` / `code.modify`），并随附类别与操作者身份（有则带）。
- `format_block_message(guard, approved=True)` 交回**同一段**提示 —— 那条路的结果是放行后真的执行，再拿「🚫 SelfGuard 拦截」当标题会误导；`approved=False`（拒绝 / 超时）的输出**逐字不变**。共用的一句话只维护一处（`APPROVAL_NOTE_SENTENCE`）。
- 拼法只有一处：`prepend_approval_note(note, text)`；**每条 return 路径都拼** —— 成功、失败、退出码非 0、后台启动、workdir 不存在。
- 提示只进**工具返回文本**，不写进文件内容或命令输出本身；`audit_block` 既有的两行留痕（审批前一行 + 批准后一行）不变，也不改审批卡 UX 与门禁判据。
- **为什么**：留痕只在 `self_guard_events` / `approval_requests` 里，模型看不到 ⇒ 批准后模型仍回答用户「没弹审批卡」（拒绝 / 超时的路本来就有等待文案 —— 以前批准这条路什么都不说，两边不对称）。

---

## 八、代码位置

- `src/shepherd/security/self_guard.py` — 保护清单、命令/路径检查、**身份 × 开发者模式 × 目标判据**（`_self_modify_result` / `_classify_target` / `_is_profile_soul_path`）、审批衔接、审计写入（拦截 + 放行留痕）
- `src/shepherd/security/roles.py` — 角色与身份解析 + **开发者模式开关**（`get_profile_developer_mode`）+ **身份读取单点**（`env_profile_id` / `current_profile_id` / `profile_id_is_explicit`）
- `src/shepherd/security/approval.py` — 风险等级与审批模式
- `src/shepherd/security/audit.py` — 审计日志
- `src/shepherd/approval/` — 审批引擎、平台审批适配器、审批守卫、**审批作用域**（`pattern.py` 模式键 / `grants.py` grant 存储）
- `src/shepherd/_feishu_bridge.py` — home channel 解析（无会话上下文时的回落目标）
- `src/shepherd/gateway/card_trace.py` — 卡片留痕（`agent=` 归因字段）
- `src/shepherd/gateway/run_feishu.py` — 会话上下文写入（`set_session`）+ 跨线程交接（`_run_async` 的 `copy_context()`）+ 身份两轨
- `src/shepherd/tools/` — 工具层接入路径检查（写入类工具）
- `src/shepherd/skills/` — 技能发布通道（受控通道的实现方）

---

## 九、验证方式

```bash
# 自我防护（写目标判定、拦截、豁免、误伤回归）
python3 -m pytest tests/ -k self_guard -q

# 终端 kill 闸门两档（deny 底线不回归 / 通用形态进审批 / kill -l 不拦）
python3 -m pytest tests/test_self_guard.py -k kill -q

# 开发者模式 × 管理员豁免（档 1/2/3 + 永不豁免 + fail-closed + 无并行判据）
python3 -m pytest tests/test_developer_mode_exemption.py -q

# git 本地写判据（仓库归属分类 / 推送闸门 / 铁底线 / 销毁档不被绕过）
python3 -m pytest tests/test_git_commit_exemption.py tests/test_git_destructive_gate.py -q

# code-exec 只读证明（形态同源同判 / 只读证明才放行 / 普通连接与 exec 保持拦截 / 零噪音）
python3 -m pytest tests/test_self_guard_code_exec.py -q

# code-exec 统一判据（脚本文件命中升级 / unknown 审计留痕 / L3 豁免同判 / 惯用只读写法同判）
python3 -m pytest tests/test_code_exec_gate.py -q

# 框架内置 SOUL 铁底线
python3 -m pytest tests/test_soul_readonly.py -q

# 审批与审计
python3 -m pytest tests/ -k approval -q

# 会话上下文跨线程 + 归因身份 + 无会话回落（本节约定的机检）
python3 -m pytest tests/test_approval_session_context.py -q

# 批准提示随工具结果返回（批准分支带提示 / 拒绝分支文案不回归 / approved=True 不是死分支）
python3 -m pytest tests/test_self_guard_approval_note.py -q

# 全量
python3 -m pytest tests/ -q
```

实际操作路径：

1. 尝试写入保护目录中的文件（应被拒绝，并给出替代通道提示）
2. 尝试读取同一文件（应放行）
3. 尝试用 SQL 直连清空审计库（应被拦截）；执行纯查询（应放行）
4. 以非管理员身份修改自身 profile.yaml（应被拒绝）
5. 以 `platform-admin` 身份修改自身 / 他人的 profile.yaml（应放行，且审计库出现
   `decision=allow` + operator/role/target_class 行）
6. 以 `platform-admin` 身份修改凭据 `feishu-creds-*.json`（应被拒绝 —— 铁底线）
7. 以 `developer_mode: true` ＋ `platform-admin` 身份写入框架源码 `src/`
   （应放行，且审计库出现 `decision=allow` + `mode=developer` + `target_class=framework` 行）
8. 同上身份写入实例自有 `SOUL.md`（应转审批 —— 人格永不豁免）
9. 同上身份在框架仓库里执行 `git add -A && git diff --cached`（应**放行** ＋ 留痕
   `target_class=framework`）；执行 `git commit && git push`（应**审批** —— 推送优先）；
   在**脏**工作区执行 `git reset --hard`（应**审批**，授权卡写明会丢几个改动）

---

## 十、已知限制

- **粒度选择是权衡**：某些目录（同时含敏感数据与普通数据）暂按目录级保护，会成为已知的过度拦截项
- **不做物理隔离**：审计库与凭据的保护是逻辑层（拦截 + 审计），未采用独立挂载/只读文件系统等更强手段（属部署加固范畴）
- **通道是白名单模式**：新增受控变更场景需要显式声明通道，未声明的变更仍会被拒绝——这是刻意的（宁可拒绝，不可静默放行）
- **git 判据靠命令文本定位仓库**（v3.1 起分类按仓库归属，但「这条命令作用在哪个仓库」仍从
  `-C` / `cd` / 命令里出现的仓库路径推断）：命令里**不出现**框架仓库路径、只是 cwd 恰好在
  框架仓库的 git 写，会按「未命中保护范围」放行并留痕（`target_class=other`）——宁可少判
  也不误伤；判据更严的一侧（多保护目录同现、探针失败）一律保守回落
- **code-exec 只读证明只覆盖可枚举的形态**（v4.0 / v4.1，§4.5）：证明面是「sqlite3 只读
  连接 ＋ 常量（可折叠）只读 SQL」，其余一律 `unknown` —— 但 v4.1 起 `unknown` **不再
  静默**（未命中保护范围 ⇒ 审计行 `code_exec:unproven`；命中 ⇒ 按身份判据升级），脚本
  文件（`python3 x.py` / `bash x.sh` / `node x.js` / `make`）另走有边界的**只升级**扫描。
  残余：`pandas.read_sql` / `subprocess` 包装的查询、`bash -c 'python -c …'` 这类
  **嵌套一层**的形态、脚本内动态拼装的保护路径、超 64 KiB 或非 UTF-8 脚本 —— 仍是
  `unknown`（审计放行，不发卡）；`perl -e` 取到源码也必然是 `unknown`（分类器只认
  Python AST）。要彻底关掉这一整类需要进程级物理隔离（§十 下一条），本轮不做
- **库调用永远证不出只读**（#170 的剩余面）：`from shepherd… import …` /
  `injector.build_injection(…)` / `asyncio.run(…)` 这类源码无法静态证明不写盘 ——
  导入会执行模块级代码、库函数的行为不在证明范围内，因此一律 `unknown`（保持发卡 /
  拦截，不因「看着像读」放宽）。要减少这类卡只能从**别处**入手：修 `db_query` 的
  单元格宽度（长字段读不出才逼 agent 进终端）或审批侧的提示/记忆通道。
