# 审批作用域 once / session / always（0.8.0 · #213）

> **一句话**：审批决策不再是一次性的 —— 它带**作用域**：`once`（默认，今天的行为）/ `session`（本会话，进程内）/ `always`（跨会话，30 天，可撤销）。作用域只落在**闭集可记忆类别**上；写、扫描不完整、不可逆动作、跨 profile 一律 `once`。
>
> **面向读者**：改审批引擎 / 自防护判据 / 飞书审批卡与回调 / 本地运维 CLI / 审批审计读面的贡献者。
>
> **前置阅读**：[审批与风险分级](approval.md)（§4 流程 · §4.5 审批人身份 · §4.4 卡片正文）、[自我防护与审批](../security/self-guard.md) §4.5（code-exec 统一判据 · ④ 映射）与 §七（人工审批）、[审批人规范身份](approval-identity.md)（`decided_by_uid` 双键）。

> 状态：**0.8.0 已落地（M1–M4；M5 手工 Feishu 端到端待人工）** —— 落地 `approval/pattern.py`、`approval/grants.py`、迁移 `072_approval_grants.sql`、`approval/engine.py` / `security/self_guard.py` 接线、`approval/adapters.py` 四按钮与回调、`cli.py` `approval grants`；实施拆解见 §十一。

---

## 零、结论（TL;DR）

1. **作用域三值**：`once`（默认，只批这一次）/ `session`（本会话内同模式不再问）/ `always`（跨会话 30 天，可撤销）。`scope` 落 `approval_requests.scope` 一列（纯加列，默认 `once`）。
2. **`session` 不落库**：进程内 `(profile, session_id, pattern_key)` 映射；换会话（`/new` / 定时重置 / 换 chat）或网关重启即失效。**会话 id 未知 ⇒ 不建 session grant**（fail-closed）。
3. **`always` 落 `flow.db` 新表 `approval_grants`**：`(profile_id, pattern_key)` 唯一（upsert 幂等）、**30 天 TTL**（常量，不设配置键）、本地 CLI 可撤销；**跨 profile 一律无效**。
4. **可记忆 = 闭集**（§五）—— `category=self_modify` × `target_class=other`（data / 自定义保护目录）× `tool=terminal` × **带只读证据**（`SELECT` / `.tables` / `.schema` / `mode=ro` / 只读 shell 动词）× **扫描完整**。写、无证据的未知、扫描不完整、不可逆（`remote` / `soul` / `framework` / `shared_skills` / `git_destructive` / `self_process`）、非 guard 动作（`story.*` / `project.*` / `cron.*`）**一律 `once`**。
5. **模式键不含命令正文**：`pattern_key = "{category}|{verb}|{form}|{target}|{evidence}"`（例：`self_modify|python3|c|~/.shepherd/data|select`）。同一形状的变体（换 SELECT 列、换 SQL 空白）归同一键；代码正文 / SQL 全文 / 时间戳 / 临时路径绝不进键。
6. **grant 只降低询问频率，不改变任何安全判据**：能证明只读的命令走 `allow` 通道、**不查 grant**；`write` / `deny` 永远不走 grant；子智能体作用域（`suppress_approval_requests()`）永不查 grant。每一次 grant 复用都留一条 `approval_requests`（`decided_by='grant:<id>'`）＋ 一行 `self_guard_events`（`decision='allow'`）。
7. **零 HTTP 契约变更**（操作数仍 196）；新增 flow 迁移 **072**（`approval_grants` 表 + `approval_requests.scope` 一列）；不新增配置键 / 环境变量 / Python 依赖 / `domain_events`。

---

## 一、问题（#213 现状与量测）

### 1.1 现状：决策是一次性的

`approval/engine.py::ApprovalEngine.request(action, target, *, risk_level, requester, chat_id, context, timeout, adapter)` 没有 `scope` 参数；卡片只有 approve / reject 两枚按钮；每次调用新铸一个 `apv-<8 hex>`。批过的那条只读查询换个写法再来一次，照问不误 —— **框架不从决策里学到任何东西**。

### 1.2 量测（#213 与后续评论的实测数字）

| 指标 | 数值 | 来源 |
|---|---|---|
| 审批卡（3 天） | 117 张：批准 103 / 600 s 超时 14（fail-closed，命令没跑） | #213 正文 |
| `python3 … sqlite3 …` 只读查询的卡 | 79 张（61 张显式 `mode=ro`，0 张含 SQL 写关键字） | #213 正文 |
| 单 agent 7 分钟 7 张卡 | 7 个变体的同一条只读 `SELECT`（`identity.db`） | #213 正文 |
| 7 天（生产实例） | `code.modify` 195 张（P0）：批准 184 / 超时 10 / 拒绝 1；其中 135 张是 `python3 … sqlite3 …` 对 `*.db` 的脚本，130 张被批 | #213 评论 |
| 同窗口 `self_guard_events` | 378 行 `decision='approval'`（323 `self_modify` + 55 `git_destructive`）；323 行里 265 张点名 `sqlite3`、188 张带 `mode=ro` | #213 评论 |
| 一个升级会话（5 张卡 ≈ 50 分钟） | 同一「备份 db」意图的 5 个变体，全部超时；操作者最后把产物写到保护目录外绕开闸门 | #213 评论 |

**最坏形状**：同一条只读查询的 7 个写法 → 7 张卡 → 7 次批准 → 什么也没记住（#213 评论）。**代价**：人肉等待（均值 52–62 s / 最大 510 s）+ 超时即失败（600 s fail-closed，命令没跑）。

### 1.3 根因（三条）

1. **决策没有作用域** —— `resolve()` 只写 `approve`/`reject`，不表达「这一类以后还批不批」。
2. **没有「模式」这个一等对象** —— 命令是长字符串，同一条查询的变体各不相同；没有归一化就没有可比对的键。
3. **没有可被授权的「记忆位」** —— `approval_requests` 是一事一行的事故账本（append-only 事实），不当授权表用；给 `always` 一个落点需要新表 + TTL + 撤销。

---

## 二、口径与不变量

- **I1 默认 `once`**：没有 `scope` / 判不出来 / 出了任何异常 ⇒ `once`（今天的行为逐字不变）。
- **I2 判据不放松**：grant 只在「已经走到审批这一步」的请求上生效；`allow` / `deny` 两档的判定顺序、判据、文案**一字不改**。能证明只读的命令本来就 `allow`（不查 grant），`write` 与 `deny` 永不参与 grant。
- **I3 授予以账本为证**：每一次 grant 复用写一条 `approval_requests` 行（`decided_by='grant:<grant_id>'`）+ 一行 `self_guard_events`；「为什么这次没弹卡」永远可查。
- **I4 禁止跨 profile**：grant 记在**发起请求的 profile**（`requester = agent:<profile>`）名下；查表按该 profile 精确匹配。`requester` 缺失 / 非 `agent:` 前缀 ⇒ 不可记忆。
- **I5 只加不改**：新表 + 新列都是纯增量；老行 `scope='once'` 回填语义（默认值即语义，不写历史）。
- **I6 记忆必须有据**：只读证据 + 扫描完整；两者缺一 ⇒ `once`。
- **I7 键里没有正文**：`pattern_key` 不含命令正文、SQL 全文、源码、命令行参数值、时间戳、临时路径 —— 键是可以直接印在卡片上的公共事实，泄漏不了内容。

---

## 三、作用域语义

### 3.1 三值定义

| scope | 含义 | 寿命 / 衰减边界 | 落点 | 谁能撤销 |
|---|---|---|---|---|
| `once` | 只批这一次调用（**默认**，今天的行为） | 本次调用 | `approval_requests.scope='once'` | 不适用（已经用掉） |
| `session` | **本会话内**同 `(profile, pattern_key)` 不再问 | 该 `session_id` 结束 / 换会话 / 网关进程重启 ⇒ 失效 | **进程内**（不落库） | 结束会话（`/new`、会话重置）或网关重启；**CLI 撤不了**（不在库里，见 §7.2） |
| `always` | **跨会话**同 `(profile, pattern_key)` 不再问 | 授予后 **30 天**（`APPROVAL_GRANT_TTL_DAYS`，无自动续期）或手动撤销 | `flow.db::approval_grants` 一行 | 本地 CLI `shepherd approval grants revoke <grant-id>`；到期自动失效 |

**「always」不等于「永久」**：30 天是刻意的复审节拍 —— 一条永久旁路没人回头看一眼，比多问几次危险得多。到期后同一模式的请求会重新发卡（新决策可再次授予，同一行 upsert 刷新）。

### 3.2 `session` 的衰减边界：**运行时 session id**

- **会话 = 运行时 session id**（`$SHEPHERD_HOME/data/sessions.db` 的 `sessions.id`）—— 与 `session_bindings.session_id`、`tools/registry.py::set_session_id`、网关 `session_manager.current_session_id(...)` 是**同一个值**。
- 于是天然的衰减边界：**换会话 / 会话重置（定时或 `/new`）⇒ 新 id ⇒ 旧 grant 再也不命中**；**进程重启 ⇒ 内存表没了 ⇒ 全部失效**（宁可多问一次）。
- **为什么不是 `chat_id`**：同一个 DM 的 `chat_id` 跨多次会话不变 ⇒ 按 chat 记就等于「直到重启为止」，把「本会话」变成了「今天全天」。为什么不是 profile：那是 `always` 的粒度。
- **为什么**进程内而不落库**：对齐 Hermes（`_session_approved[session_key]` 进程内集合，会话结束清空）；零迁移、不会留下永久的「过期会话行」；进程崩溃即失效是 fail-closed 的正确方向。
- **ctx 传递**：`self_guard` 现有 `_session_chat_id` / `_session_agent_profile` 两个 `ContextVar`（`set_session`），**没有 session id**。本次新增第三个 `_session_id` + `set_session_id(session_id="")` / `session_id()`，由 `core/loop.py` 在调 `registry.set_session_id(session_id)` 的**同一处**（run 起点）写入，与 chat/profile 走同一条 `contextvars.copy_context()` 跨线程交接路径（[self-guard.md §7.1](../security/self-guard.md)）。`cron/executor.py` 在 `set_session("", owner)` 处一并 `set_session_id("")`。
- **session id 未知**（空串：CLI 直连 / cron / 非会话回合）：**隐藏「本会话允许」按钮**（`always` 仍可给 —— 它是 profile 粒度）；即便收到 `approve_session` 回调也降级为 `once` + 审计（§10.1）。

### 3.3 `always` 的边界

- **粒度**：`(profile_id, pattern_key)`；**不跨 profile**（一份 grant 只对发起它的那只 agent 生效，即使另一只 agent 的命令形状一模一样）。
- **生效场合**：同 profile 的**所有会话**；含 cron / 后台回合等**非交互**回合（它们以同一 profile 执行，且**没有**被 `suppress_approval_requests()` 停用审批）。
- **不生效场合**：`suppress_approval_requests()` 作用域（子智能体 worker：无人类通道 ⇒ 直接拒，grant 不得越过这道 fail-closed 闸门）；不同 profile；已过期；已撤销。
- **不给的情况**：模式不可记忆（§五）、`requester` 非 `agent:<profile>`、判断过程出任何异常。

### 3.4 判定顺序（一次 `check_command` 的完整路径）

```
① self_guard 判据（不改）: decision = allow / deny / approval
      allow / deny  → 原路返回（allow 通道不查 grant）
      approval      → ②
② approval_requests_suppressed()? （子智能体作用域）
      是 → 直接拒（fail-closed；不查 grant、不发卡）
③ 算 scope hint（approval/pattern.py::derive_scope_hint）
      不可记忆 → context.scope = {eligible: false}       → 发卡（**2 按钮**，今天的样子）
      可记忆   → context.scope = {eligible: true, pattern_key, pattern_label, session_id}
④ 查 grant（approval/grants.py）
      ④a session 表（profile, session_id, pattern_key）→ 命中 ⇒ ⑤
      ④b always 表（profile, pattern_key, 未过期未撤销）→ 命中 ⇒ ⑤
      都 miss → 发卡（**4 按钮**：仅本次 / 本会话 / 始终 / 拒绝）
⑤ 命中 ⇒ 不等待、不发卡：engine.record_grant_covered(...)
      写 approval_requests 行（status=approved, decision=approve, scope=<grant.scope>,
      decided_by='grant:<id>'）+ 绿 grant 的 use_count/last_used_at + 一行 self_guard_events（allow）
      → 返回 True（命令执行）
⑥ 决策回调（人在卡上点了 scope 按钮）:
      approvals.resolve(id, decision=approve, scope=<once|session|always>, decided_by=…)
      → **同一事务**：UPDATE approval_requests（含 scope）+ 建 grant（scope≠once 且 eligible）
      → 提交后 set event → 等待方醒来（下一轮立刻看得见 grant）
```

**顺序不变量**：`resolve` 里 grant 的落库与 `threading.Event.set()` 的先后关系**沿用现有纪律**（先提交 DB 再 set）—— 等待中的命令一被唤醒，下一次同模式请求就能命中 grant（不会出现「刚批过、紧接着又弹一张」）。

---

## 四、模式键（pattern key）：归一化规则

### 4.1 为什么不是正则 / 完整命令 / 哈希

| 备选 | 否决理由 |
|---|---|
| 完整命令字符串 / 其哈希 | 变体永不命中 —— #213 实测 **7 个写法 7 张卡**（换列名、换空白、换引号、换 `cd` 前缀）。哈希把「同样的只读查询」变成 7 个不同键 |
| 用户手写 glob 白名单（Hermes `command_allowlist` 的做法） | glob 容易过宽（`sqlite3 *` 连写一起放），且**不与判据挂钩**：判据（哪一类、哪个保护对象、只读证据）不进键 ⇒ 记忆绕过了证明；也没有 profile 边界、没有 TTL、没有 granted_by 审计 |
| 只按 `category` | 太宽：一次批准 = data 目录全放开（写也算） |
| 含 SQL 全文 / 代码正文 | 每查一次都不同；正文里有内容（查询条件、表名、业务字段）⇒ 键会变成数据泄漏面 |
| 用 `self_guard_events.matched` 当键 | 它只在「文本里出现了路径」时成立（`/…/data`），**不区分动词、不区分形态**；同一个 dir 的 `ls` 与 `sqlite3` 会被当成一个键 |

### 4.2 规范形式

```
pattern_key = "{category}|{verb}|{form}|{target}|{evidence}"
```

| 字段 | 取值 | 来源 |
|---|---|---|
| `category` | 固定 `self_modify`（闭集门见 §五）| `GuardResult.category` |
| `verb` | 承载段的程序名（basename，小写）：去掉前导 `sudo` / `NAME=VAL` 环境赋值 / `nohup` / `env` / `nice` / `timeout N` / `stdbuf` / `command` | `_split_segments` + `_unit_tokens` |
| `form` | 调用形态，闭集：`c`（内联 `-c` / `-e`）· `heredoc` · `stdin` · `script`（解释器跑脚本文件）· `module`（`-m <mod>`）· `unparsed`（确认是代码执行但取不到源码 ⇒ 必不完整）· `cli`（非解释器直接调用，如 `sqlite3` / `cat`）。前六者取自 `_extract_code_exec_source` 的 `form`（与 `self_guard.py` 的 `form` 取值同一份，不另立词表）；无代码形态 ⇒ `cli` | `_extract_code_exec_source` |
| `target` | **首个命中的保护路径**（`_code_exec_protected_hits` 的第一项），归一化成 `~` 前缀 + `normpath` + 去尾斜杠。命中路径未解析到时退回保护目录根 | `_code_exec_protected_hits` / `GuardResult.matched` |
| `evidence` | 只读证据，闭集：`ro`（命令文本含 `mode=ro`）· `select`（`SELECT` / `.tables` / `.schema` / `_READ_ONLY_PRAGMAS` 白名单内的 PRAGMA）· `readverb`（承载段动词 ∈ 只读 shell 动词集）· `none`（无证据 —— 不可记忆） | §5.2 |

**「第一个操作数」落在哪个字段**：`target`。当第一个操作数是路径（`sqlite3 <db>`、`cat <file>`、`cp <from> <to>`）时它就是 `target`；当第一个操作数是**内联代码**（`python3 -c "<code>"`、heredoc、`-m <mod>`）时，代码正文不能进键（I7），改用 `form` 标出调用形态、`target` 标出它触碰的保护对象 —— 键的「可比对身份」仍然完整，且不泄漏内容。

**归一化细则**

1. 拆段：按 self_guard 同一套 `_split_heredoc_units` / `_split_segments` 拆分；**承载段** = 正文里出现命中路径的第一段；若没有任何段字面出现命中路径（命中路径在源码里拼出来），退化为**第一个代码执行单元**；再不行退化为第一段。
2. 路径归一：`os.path.expanduser` → `normpath` → 去尾 `/` → 家目录前缀换成 `~`。**保留**相对深度（`~/.shepherd/data/runtime.db` ≠ `~/.shepherd/data`，两者键不同）。
3. 大小写：`verb` 小写；`form` / `evidence` 闭集小写；`target` 原样（Linux 大小写敏感）。
4. 通配符 / 变量：`target` 或 `verb` 含 `$` `${` `*` `?` `(`（shell 展开）⇒ **不可归一化 ⇒ 不可记忆**。
5. 多命中：命中落在**不同保护根**（如同时碰 data 与框架 src）⇒ 不可记忆（`target` 取谁都不对）。
6. 键长度上限 512 字符；超限 ⇒ 不可记忆。

### 4.3 归一化样例（取自实测卡片）

| 实际命令（节选） | pattern_key |
|---|---|
| `cd ~/.shepherd/data && python3 -c "import sqlite3; c=sqlite3.connect('runtime.db'); print(c.execute('SELECT …'))"` | `self_modify\|python3\|c\|~/.shepherd/data\|select` |
| `cd ~/.shepherd/data; python3 -c "…sqlite3.connect('file:memory.db?mode=ro',uri=True)…"` | `self_modify\|python3\|c\|~/.shepherd/data\|ro` |
| `sqlite3 ~/.shepherd/data/runtime.db 'SELECT count(*) FROM sessions'` | `self_modify\|sqlite3\|cli\|~/.shepherd/data/runtime.db\|select` |
| `python3 - <<'EOF' … flow.db … SELECT … EOF`（若走到审批） | `self_modify\|python3\|heredoc\|~/.shepherd/data/flow.db\|select` |
| `sqlite3 ~/.shepherd/data/runtime.db 'PRAGMA table_info(sessions)'` | `self_modify\|sqlite3\|cli\|~/.shepherd/data/runtime.db\|select`（只读 PRAGMA 白名单内） |
| `cp -p ~/.shepherd/data/flow.db ~/.shepherd/data/backups/x` | **不可记忆**（写目标） |
| `cd ~/.shepherd/data && python3 -c "print(open('x').read())"` | **不可记忆**（`evidence=none`） |
| `bash ~/scripts/purge.sh`（脚本 > 64 KiB / 读不到） | **不可记忆**（扫描不完整） |
| `pkill -f pull_all.sh` | **不可记忆**（`self_process`） |
| `git push origin main` | **不可记忆**（`remote`） |

---

## 五、可记忆类别的闭集（eligibility）

> **正向白名单，不是黑名单**：默认**不可记忆**；只有同时满足 §5.1 全部条件、且证据 ≠ `none` 的请求，卡片才给 scope 按钮。新增审批档位（例如 #242 把某条 git 销毁操作从 deny 挪到 approval）**默认是 `once`** —— 这是结构性的 fail-closed。

### 5.1 硬门槛（全部满足才可能可记忆）

| # | 条件 | 判据（代码位置） |
|---|---|---|
| 1 | `action == "code.modify"`（自防护的命令审批；其他 action 一律 `once`） | `self_guard.approval_action_name(result)`；`_APPROVAL_ACTION_BY_CATEGORY` |
| 2 | `tool_name == "terminal"` | `check_command` 传入 |
| 3 | `result.category == "self_modify"` | `GuardResult.category` |
| 4 | `result.target_class == "other"`（`$SHEPHERD_HOME/data` 或自定义保护目录 —— 不是 framework / soul / shared_skills / remote / protected_file / profile_config） | `GuardResult.target_class`（`_classify_target` / `_self_modify_result` 的显式覆盖） |
| 5 | **命中是目录级**（不是保护文件 —— 凭据 / 密钥 / 审计库 / 框架内置 SOUL 是铁底线，写即 deny、读不弹卡） | `_code_exec_protected_hits` 的 `hit_kind == "dir"`；`_is_protected_file` 为否 |
| 6 | **无写信号**：`_extract_write_targets(command)` 为空 **且** `_sqlite3_write_hit(command) is None` **且** 命令文本不含 SQL 写关键字（`_WRITE_SQL_WORDS`：`INSERT` / `UPDATE` / `DELETE` / `DROP` / `ALTER` / `CREATE` / `REPLACE` / `ATTACH` / `DETACH` / `VACUUM` / `REINDEX` / `TRUNCATE`，大小写不敏感）**且** 不含 `_WRITE_PRAGMAS` 里的写型 PRAGMA（`journal_mode` / `writable_schema` / …）或 `PRAGMA <name> = <value>` 赋值形态 **且** `verdict != "write"` | `_extract_write_targets` / `_sqlite3_write_hit` / `_WRITE_SQL_WORDS` / `_WRITE_PRAGMAS` / `_classify_sql` / `_code_exec_gate` 的 `verdict` |
| 7 | **扫描完整**（§5.3） | 见下 |
| 8 | 能算出 `pattern_key`（§4.2 细则 4–6 不命中）；`requester` 形如 `agent:<profile>` 且 profile 非空 | — |

### 5.2 只读证据（`evidence`，闭集）

按下列次序取第一条命中；全不命中 ⇒ `none` ⇒ **不可记忆**：

1. `ro` —— 命令文本含 `mode=ro`（只读 URI：SQLite 自己就会拒绝写）；
2. `select` —— 只读 SQL 痕迹：命令文本含 `SELECT`（词边界）或 sqlite3 点命令 `.tables` / `.schema`，或 **`_READ_ONLY_PRAGMAS` 白名单内**的 PRAGMA 名（`quick_check` / `table_info` / `index_list` / `page_count` / `database_list` …，且无赋值）—— 与 `_classify_sql` 的只读白名单同一份，不另立一张表；
3. `readverb` —— 承载段动词 ∈ `{cat, ls, head, tail, grep, rg, find, stat, wc, file, du, df, diff, jq}`（`sed` 不在集内：带 `-i` 就是写；`awk` 不在集内：可 `system()`）；
4. `none` —— 以上都没有。

> **证据是词法标记，不是证明**：`evidence` 判的是命令文本里「有没有这个只读痕迹」（一个闭集标签），它**不替代** `_classify_code_exec_detail` 的 AST 证明（那是 `read` verdict 的事）。对 `unknown` verdict 的 grant 语义因此是：**「同形状、同证据标记的未证明命令，以后不再询问」** —— 操作者在卡片上看到的就是这条 pattern（§8.2），由他决定要不要为这一整类开口子。这也是 `always` 有 30 天 TTL、可撤销、且只能落在 `target_class=other` 这一个小口子上的原因。
>
> **为什么 `none` 不可记忆**：`unknown` 意味着「无法证明只读」；`unknown` + 无任何只读痕迹 = 连「看起来是读」都不成立（`python3 -c "import shutil; shutil.copy(…)"` 就是这一类）。把这一类也记下来，等于给「证明不了 -> 批过 -> 以后不用证明」开一条绕过通道（Hermes 的「scan incomplete 只能 once」是同一口径）。

### 5.3 扫描完整（`scan_complete`）

**不完整 ⇒ 不可记忆**（整条不给 scope 按钮）。以下任一成立即判「不完整」：

| 判据 | 说明 |
|---|---|
| 执行体（`_code_exec_script_targets`）里有任一脚本 `_scan_script_file(...)` 返回 `scanned=False` | 脚本读不到 / 非常规文件 / 含 shell 展开（`$ \` * ?` 等）/ 非 UTF-8 / > `_SCRIPT_SCAN_MAX_BYTES`（64 KiB）—— 扫描没看见的东西不能算数 |
| `_extract_code_exec_source` 返回 `form == "unparsed"` 或源码为空 | 确认是代码执行但拿不到正文（多段源码不一致也走这里）⇒ 不完整 |
| 命令长度 > 64 KiB 或 heredoc 未闭合 | 取源被截断 ⇒ 正文不全 |
| 命中路径来自**未解析**形态（`$VAR` / 通配符 / `$(…)` 命令替换） | 不知道会碰哪个对象（§4.2 细则 4 同源） |
| 存在**嵌套内联**代码承载段（`bash -c 'python3 -c …'` / `sh -c` / `eval`）且内层文本不在命令正文里 | 扫描器只看得到一层（`_code_exec_script_targets` 不递归） |

### 5.4 不可记忆清单（`once` 的完整列举）

- **X1** `unknown` 且 `evidence == none`（无只读证据）；
- **X2** 任何写：`verdict == "write"` / 有写目标 / `_WRITE_SQL_WORDS` / `_WRITE_PRAGMAS` 或 `PRAGMA … = …` 赋值 / `_sqlite3_write_hit`（`cp` / `mv` / `rm` / 重定向 / `sqlite3 … INSERT`）；
- **X3** 扫描不完整（§5.3）；
- **X4** `target_class` ≠ `other`：`framework`（生产模式改框架源码）· `soul`（人格定义）· `shared_skills`（L2 共享技能，跨 profile 影响）· `remote`（`git push`，不可逆发布）· `protected_file`（铁底线）· `profile_config`；
- **X5** `category` ≠ `self_modify`：`git_destructive`（丢弃提交 / 工作树）· `self_process`（kill 闸门）· `self_service` · `machine` · `cron_bypass` · `encoding`；
- **X6** 非 guard 动作：`story.delete` · `story.complete` · `story.archive` · `project.create` · `project.delete` · `cron.create.cross_owner` · `cron.remove` · `cron.renew` · `self.process` —— 这些每个对象都是一次性的强影响动作，不是「同一条命令再来一次」；
- **X7** 子智能体作用域 / `requester` 未知 / 无 session id 时的 `session`。

### 5.5 与 #170 的关系（棘轮方向）

- #170 修的是**只读证明覆盖不到惯用写法**（`cd <dir> && python3 -c …`、`… 2>&1 | tail`、`from … import`、非 `mode=ro` 连接）⇒ 更多命令从 `unknown` 变成 `read`，`read × 命中` 直接 **allow + 审计**、**根本不弹卡**。
- 所以：**grant 与证明是两条通道，不重叠** —— 证明得到的 `read` 永远不经过 grant；#170 落地得越多，可弹卡的集合越小，`always` 的价值随之收敛（这方向是对的：把「问人」换成「证明」永远优于把「问人」换成「记住」）。
- 依赖关系：两者的归一化共用 `_split_segments` / `_extract_code_exec_source` / `_code_exec_protected_hits` —— #170 改的是 `_code_exec_single_unit` 与 `_classify_code_exec_detail`，**不改**这三个（若改，本设计的键派生要同步回归，见 §10.3）。

---

## 六、数据模型与存储

### 6.1 `approval_grants`（`flow.db`，新表）

```
approval_grants(
  grant_id       TEXT PRIMARY KEY,            -- 'agr-' + 8 hex
  profile_id     TEXT NOT NULL,               -- 发起请求的 profile（= requester 的 agent:<profile>）
  pattern_key    TEXT NOT NULL,               -- §4.2
  pattern_label  TEXT NOT NULL DEFAULT '',    -- 人话（卡片/CLI 展示）
  category       TEXT NOT NULL DEFAULT '',    -- 冗余字段（审计直读）
  verb           TEXT NOT NULL DEFAULT '',
  form           TEXT NOT NULL DEFAULT '',
  target         TEXT NOT NULL DEFAULT '',
  evidence       TEXT NOT NULL DEFAULT '',
  source_approval_id TEXT NOT NULL DEFAULT '',-- 来源审批单 apv-xxxx
  granted_by     TEXT NOT NULL DEFAULT '',    -- 机器键（open_id 等）
  granted_by_name TEXT NOT NULL DEFAULT '',   -- 名字快照
  granted_by_uid TEXT NOT NULL DEFAULT '',    -- canonical uid 快照（#405；'' = 未解析）
  granted_at     TEXT NOT NULL DEFAULT (datetime('now','localtime')),
  expires_at     TEXT NOT NULL DEFAULT '',    -- granted_at + 30 天（localtime 串，与 created_at 同格式）
  revoked_at     TEXT NOT NULL DEFAULT '',
  revoked_by     TEXT NOT NULL DEFAULT '',    -- 'cli:<OS user>' / 机器键
  revoke_reason  TEXT NOT NULL DEFAULT '',
  use_count      INTEGER NOT NULL DEFAULT 0,
  last_used_at   TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_approval_grants_key ON approval_grants(profile_id, pattern_key);
```

- **唯一索引 `(profile_id, pattern_key)`**：同一 profile 同一模式至多一行 ⇒ 再次授予 = **upsert**（刷新 `expires_at`、清 `revoked_at`、更新 `granted_by*`），天然幂等，杜绝重复行。
- **行只改不删**：过期 / 撤销都靠列；`prune` 是显式 CLI 动作（§7.3）。
- **不写 `session` 行**（§3.2：进程内）。
- 无 CHECK（沿用 023/070 纪律：合法值由写侧校验，读侧兜底）；无外键（`profile_id` 指向 profile 目录名，不是 id 表）。

### 6.2 `approval_requests.scope`（新列）

```
scope TEXT NOT NULL DEFAULT 'once'      -- once | session | always
```

- 纯追加列；老行默认 `'once'`（= 当时语义），**不回填**。
- 语义：**人类对这张卡做了什么作用域选择**。grant 覆盖的自动行写 `scope = <grant.scope>`（这样「被 grant 省掉的卡」也能按 scope 统计），手动决策行写所选 scope。
- `ApprovalRequest` dataclass 增 `scope: str = "once"`；`_row_to_request` 读列；`resolve(..., scope="once")` 校验闭集。

### 6.3 进程内 session 表（`approval/grants.py`）

```
_SESSION_GRANTS: dict[tuple[str, str], dict[str, SessionGrant]]
    键 (profile_id, session_id) → { pattern_key → SessionGrant }
SessionGrant = { pattern_key, pattern_label, granted_by, granted_by_name, granted_by_uid,
                 granted_at, source_approval_id }
```

- `threading.Lock` 保护；**上限**：每 `(profile, session)` 至多 64 个 pattern；会话数至多 128（超了按最久未用逐出）—— 内存有界。
- 没有「凭时清除」：lookup 用 `(profile, session_id)` 精确匹配，换会话自然 miss；再提供一个 `forget_session(session_id)` 供 `/new` / 会话重置时主动释放（可选优化，不是正确性依赖）。
- **不落库**：不写 `approval_grants`，不写 `approval_requests`（「建 grant」这件事只有 `always` 才会在 `approval_grants` 留行；session 授予的证据在 `approval_requests.scope='session'` 那一行 + `self_guard_events`）。

### 6.4 迁移（flow.db）与四处同改

- 新迁移 `src/shepherd/migrations/072_approval_grants.sql`（`requires-table: approval_requests`；头注释写清本设计与 #405 的 071 关系；flow latest 070 → 若 #405 的 071 先落则本文占 **072**，否则顺延下一空闲号并同步 `docs/design/migration-baseline.md` 与升级窗口测试）。
- 迁移内容：`CREATE TABLE approval_grants (...)` + 唯一索引 + `ALTER TABLE approval_requests ADD COLUMN scope TEXT NOT NULL DEFAULT 'once'`（幂等：`duplicate column name` 兜底）。
- 四处同改（与 043 `decided_by_name` 同一纪律）：
  1. `src/shepherd/approval/engine.py::SCHEMA_SQL`（`approval_requests` 建表带 `scope` 列）；
  2. `src/shepherd/approval/engine.py::_ensure_schema_on`（老库 `ALTER TABLE` 自愈）＋ 新表 DDL 归 `approval/grants.py::ensure_schema(conn)`（与 `ensure_schema_on` 同调用点，引擎 `__init__` 与 `flow/db.py::ensure_schema` 都会走到）；
  3. `src/shepherd/flow/db.py::RUNTIME_REQUIRED_TABLES` 增 `"approval_grants"`（缺表判据唯一真源）＋ `_RUNTIME_COLUMN_DDL` 增 `("approval_requests", "scope", "TEXT NOT NULL DEFAULT 'once'")`；
  4. 迁移文件 `072_approval_grants.sql`。
- 另改 `flow/db.py` 里 `ensure_schema()` 对新表的自愈入口（与 `_ensure_approval_schema` 同款，避免「只有引擎建、flow 只读」的假红）。
- 不动 `docs/contracts/api-v1.yaml`（**零 HTTP 契约变更**，操作数仍 196 —— `approval/project_actions.py::_view` 不暴露新列/新表）；不新增配置键 / 环境变量 / Python 依赖。

### 6.5 并发 / 幂等

| 场景 | 处理 |
|---|---|
| 同一张卡被连点两次 / 两个客户端同时点 | `resolve()` 沿用 `UPDATE … WHERE id = ? AND status = 'pending'` 的条件更新 + rowcount 检查：**只有第一下生效**，第二下返回 False（不建两次 grant）。grant upsert 在第一下的事务里 |
| 同一 `(profile, pattern_key)` 被反复授予（不同卡） | `INSERT … ON CONFLICT(profile_id, pattern_key) DO UPDATE`（刷新 `expires_at` / `granted_*` / `revoked_at=''`），行数恒为 1 |
| 决策与授予 | **同一事务**（同库）：`UPDATE approval_requests` + `INSERT/UPDATE approval_grants` 一起提交；任何一步失败 ⇒ 整笔回滚 ⇒ 审批保持 `pending`（不会出现「批了但没记住」或「记住了但没批」的半截态）。**提交后才 `_set_event`** |
| 并发授予 / 并发撤销 | `BEGIN IMMEDIATE` 串行化；后到者读到的是一致快照 |
| lookup 与 revoke 的竞争 | lookup 读已提交状态（WAL）。撤销对**撤销提交之后开始**的请求生效；已经在读的那次请求按读到的状态走（不做跨进程锁）—— 这是本地库的常规界限，写进 §12 |
| 并发同一模式的两次请求（首张卡还没人点） | 第二张仍会发卡（`has_pending(action, target)` 去重只看 `(action, target)`，两个变体 target 不同 ⇒ 两张卡并存）。任何一张被点 `always` 后，另一张再被点 `always` 只是 upsert（幂等） |

---

## 七、谁能授予 / 撤销 / TTL 与清理

### 7.1 授予

- **只有审批卡上的操作者能授予** —— 沿用现有两道校验（`gateway/run_feishu.py::_handle_approval_engine_callback`）：① `_is_operator_authorized(open_id)`（`deployment.feishu.allowed_users` 白名单，空集 = 放行）；② 回调 `chat` 与审批 `chat` 匹配。
- **加上现有的身份判据**：能走到 `self_modify` × `other` × approval 档的 profile 本身就得是 platform-admin（`_self_modify_result` ⑥：data / 其他保护目录 × platform-admin → approval；其他角色 → deny）。**不新造角色、不新造授权模型**。
- **grant 归属谁**：`profile_id` = **发起请求的 profile**（`requester = agent:<profile>`），不是操作者。操作者只写 `granted_by` / `granted_by_name` / `granted_by_uid` 三键快照（§9.3）。
- **agent 不能授予**：没有给 agent 的工具/命令能建 grant（卡片回调是唯一入口；CLI 是人用的）。
- **不新增 HTTP 端点**：授予只能从卡片来（与 #405 同一条理由：信任根动作不开在 HTTP 上）。

### 7.2 撤销

- **`always`**：本地 CLI（进程内 = 操作者本人）——
  ```
  shepherd approval grants list [--profile <id>] [--json]
  shepherd approval grants revoke <grant-id> [--reason <text>]
  shepherd approval grants prune --older-than 90d
  ```
  撤销写 `revoked_at` / `revoked_by`（`_operator_identity()` → `cli:<OS user>`）/ `revoke_reason`，**不物理删行**（审计要能看见「曾授予、何时被谁撤」）。
- **`session`**：CLI **撤不了**（不在库里，在网关进程内存里）。撤销方式 = **结束会话**（`/new` / 会话重置）或重启网关。这是刻意的：`session` 的整个意义就是「零持久化、会话一结束就没了」——留一个跨进程撤销通道反而要落库、要清理、要鉴权。
- **过期**：lookup 只看 `expires_at > now AND revoked_at = ''`；过期即等同不存在（没有后台任务去改状态）。
- **没有「全部撤销」以外的批量口子**；不做 HTTP；不给 agent 撤销工具。

### 7.3 TTL / 清理

| 对象 | TTL | 清理 |
|---|---|---|
| `once` | 本次调用 | — |
| `session` | 会话结束 / 进程退出 | 内存表随进程消失；`forget_session(session_id)` 可提前释放 |
| `always` | **30 天**（`APPROVAL_GRANT_TTL_DAYS = 30`，常量，**不设配置键**；无自动续期） | 过期行留在表里（审计可见）但 lookup 不可见；`prune --older-than 90d` 是**显式**清理（只删 `expires_at` 早于阈值的行，打印删除数） |

> 与 Hermes 的差别：Hermes 的 `always` 写进 profile 配置的 `command_allowlist`，**没有 TTL / 没有 granted_by / 没有过期**。这里三样都有 —— 理由是「永久旁路 + 没有归属人 + 没有复审节拍」三件事凑在一起，过了半年没人说得出这条白名单还该不该在。

### 7.4 审计面与可观测

**四张表/三个面**（都在现有库里，不新增事件总线、不写 `domain_events`）：

1. **`approval_requests`** —— 每张卡一行（`scope` = 人类选的作用域）；grant 覆盖的自动行：`status='approved'`、`decision='approve'`、`scope=<grant.scope>`、`decided_by='grant:<grant_id>'`、`decided_by_name=<grant.granted_by_name>`、`context.grant = {grant_id, pattern_key, granted_at, source_approval_id}`。
2. **`approval_grants`** —— 每条 `always` 授权一行（谁、何时、过期、来源审批单、复用次数）。
3. **`self_guard_events`**（`audit.db`，**复用**，不新表）——
   - 授予：`decision='approval'`（既有行，那张卡本来就有）+ `target`/`matched` 带 `grant:<grant_id>`（见下）；
   - 复用：`decision='allow'`、`matched='grant:<grant_id>'`、`reason` 写明 `grant reused: <pattern_key>`（`audit_allow` 同一插入路径，`_audit_insert` 增可选 `matched_override`）；
   - 撤销：`decision='allow'`、`matched='grant_revoked:<grant_id>'`（`tool_name='approval.grants'`）；
   - 降级/拒绝授予：`decision='allow'`（本次照批）+ `matched='grant_refused:<reason>'`（`ineligible` / `no_session` / `unknown_profile`）。
   **`decision` 仍是 `deny|allow|approval` 三值闭集，不新增取值**（读侧与既有测试不受影响）。

**可观测查询**：

```sql
-- 当前有效的 always 授权（CLI list 的读面）
SELECT grant_id, profile_id, pattern_label, granted_by_name, granted_at, expires_at,
       use_count, last_used_at
FROM approval_grants WHERE revoked_at = '' AND expires_at > datetime('now','localtime')
ORDER BY granted_at DESC;

-- 被 grant 省掉的卡有多少（按作用域）
SELECT scope, COUNT(*) FROM approval_requests
WHERE decided_by LIKE 'grant:%' AND created_at >= datetime('now','-7 days','localtime')
GROUP BY scope;

-- 每条 always 授权的实际收益（复用次数 / 最近一次）
SELECT grant_id, profile_id, pattern_key, use_count, last_used_at FROM approval_grants
ORDER BY use_count DESC;
```

- `shepherd approval grants list --json` 给出同一读面（运维脚本用）。
- **不新增指标/遥测**：`use_count` + `last_used_at` 已经是够用的收益读数。

---

## 八、卡片 UI 与平台适配

### 8.1 飞书：可记忆 ⇒ 4 枚按钮（3 枚作用域 + 拒绝）

**可记忆**的请求（`context.scope.eligible == true`），按钮按此序（**第一枚是主按钮** —— 肌肉记忆点下去就是 `once`，和今天一样安全）：

| 顺序 | `shepherd_action` | 文案（zh） | 文案（en） | 样式 |
|---|---|---|---|---|
| 1 | `approve_once` | `✅ 批准 · 仅本次` | `✅ Approve · once` | primary |
| 2 | `approve_session` | `🔁 本会话允许` | `🔁 Allow · this session` | default |
| 3 | `approve_always` | `♾ 始终允许（30 天）` | `♾ Always allow (30 days)` | default |
| 4 | `reject` | `❌ 拒绝` | `❌ Reject` | default |

- **不可记忆**的请求：**2 枚按钮，一字不改**（`approve` + `reject`，文案沿用 `approval.approve_btn` / `approval.reject_btn`）。
- **session id 未知** ⇒ 去掉第 2 枚（仍给 1 / 3 / 4 —— `always` 是 profile 粒度，不需要会话）。
- `story.delete` / `story.complete` 的专用渲染**不动**（不走这套通用四段式）。`story.*` / `project.*` / `cron.*` 本来也不在可记忆闭集里 ⇒ 永远 2 枚按钮。

### 8.2 卡片正文：**将要记住什么**（透明是硬要求）

可记忆的卡在正文（脚注**上方**）多一行，让操作者在点的**之前**就知道自己授权了什么：

```
将记住：`python3 -c · ~/.shepherd/data · 只读证据 SELECT`
        （仅限本 profile · 始终允许 30 天 / 本会话有效）
```

- 文案键：`approval.scope_remember_label`（`将记住：{pattern}` / `Remembering: {pattern}`）+ `approval.scope_remember_note_profile`（`仅限本 profile`）+ `approval.scope_remember_note_ttl`（`始终允许 30 天，可在 CLI 撤销`）。
- **`pattern_label` 绝不含命令正文**（I7）：`{verb} {form} · {target} · {evidence_label}`（evidence 人话：`SELECT` / `mode=ro` / 只读命令）。
- 灰色脚注新增（可记忆时）：`scope: eligible=true pattern: <pattern_key>`（排障用，跟现有 `action:` / `tool:` 同一行风格）。

### 8.3 回调 payload 与向后兼容

- `gateway/feishu_card.py::_button` 的 `value` 结构不变（`{shepherd_action, approval_id}`）；`shepherd_action` 多三个取值：`approve_once` / `approve_session` / `approve_always`。
- **`approve` 仍被接受并等价于 `approve_once`**（旧卡上的按钮还在群里，可能几天后才被点 —— 兼容是必须的）。
- `approval/adapters.py`：
  - `Action` 只剩「动作 id + 文案 + 样式 + 事实」；`_buttons()` 增 `scope_eligible` / `has_session` 参数；
  - `ApprovalCallback` 增 `scope: str = "once"` 字段；`parse_callback` 把 `approve|approve_once|approve_session|approve_always` 映射成 `(decision='approve', scope=…)`，`reject` → `(reject, once)`；非法取值仍返回 `None`（今天的样子）；
  - `_generic_body` 在可记忆时插入 §8.2 那行。
- `gateway/run_feishu.py::_handle_card_action` 的分发条件从 `in ("approve","reject")` 扩为 `in ("approve","reject","approve_once","approve_session","approve_always")`；`_handle_approval_engine_callback` 把 `callback.scope` 透传给 `_resolve_approval_and_notify` → `approval_engine.resolve(..., scope=scope)`。
- **伪造 scope 不生效**：`resolve()` 在落库前重新从 `context.scope.eligible` 判一次 —— 不可记忆的请求即便回调说 `approve_always`，也只按 `once` 记（`scope` 落 `'once'`）+ `grant_refused:ineligible` 审计行。

### 8.4 回执（决策后的卡片）

- 批准类：`decision_sentence` 依 scope 换一句 —— `approved_once`（今天那句）/ `approved_session`（`此操作已批准，本会话内同模式不再询问。`）/ `approved_always`（`此操作已批准，同模式 30 天内不再询问（profile: …）。`）。
- 拒绝 / 超时：不变。
- 授予失败（事务失败）：回调返回失败，卡片保持未决策态（§6.5）。

### 8.5 网页 / 嵌入窗 / 牧笛

- **内核侧零改动**：`plugins/platforms/web/static/approval-card.js` 按服务端给的 `actions[{label, choice, style}]` 渲染，`plugins/platforms/web/im.py::approval_action_view` 对 `choice` 不做闭集校验（只截断）⇒ 多两枚按钮是数据驱动。
- **choice 词表**（与 `approval.md` §11 对齐）：`allow_once` / `allow_session` / `allow_always` / `deny`。牧笛侧把 `choice` 映射到内核 `resolve(scope=…)` 的那段（`approval_result` 帧 → `resolve_gateway_approval`）要按同一张表翻；**牧笛仓的 `actions` 生产端要多发两枚按钮** —— 这是跨仓 follow-up，**不在本版内核交付**（本版只保证 `resolve(scope=…)` 与 `context.scope` 接口就绪；未升级的牧笛客户端只会看到 `allow_once` + `deny`，行为 = 今天）。
- 网页壳 / 嵌入窗：无需改代码；升级后自然多两枚按钮（`allow_session` 在无会话 id 的场景不会出现）。

### 8.6 i18n（`locales/zh.yaml` + `locales/en.yaml` 同增）

```
approval.approve_once_btn       审批卡：仅本次
approval.approve_session_btn    审批卡：本会话允许
approval.approve_always_btn     审批卡：始终允许（30 天）
approval.scope_remember_label   将记住的模式标签
approval.scope_remember_note    仅限本 profile · 30 天可撤销 / 本会话有效
approval.evidence_select / evidence_ro / evidence_readverb     证据人话
approval.decision_sentence_approved_session / _approved_always 决策后状态句
```

`python -m shepherd.locales check` 必须绿。

---

## 九、与相邻议题的交互

### 9.1 #170（只读 code-exec 通行证不可达）

- #170 是**证明**侧：让惯用写法（`cd … &&` 前缀、`tail` 管道、`from … import`、非 ro 连接）能被判成 `read` ⇒ 直接 allow + 审计。
- 本设计是**询问**侧：只对剩下的 `unknown` 且带只读证据的请求放宽询问频率。
- **互不替代**：能证明的命令不查 grant（§二 I2）；#170 修得好，需要 grant 的场景自动变少。
- **顺序**：#170 先落也不影响本设计（键派生用的三个函数不在 #170 的改动面内）；本设计先落也不影响 #170（`unknown` 变 `read` 只会让 grant 更少被命中）。
- 与 #170 提案里「TTL reuse」那条的关系：#213 是它的替代（评论已写明 subsumes）。
- **#174（`db_query` 不能做 schema discovery）** 是正交方向（工具能力缺口，不是审批作用域），不在本文范围；它落地后一部分 `sqlite3` 只读查询也不再需要 `terminal`。

### 9.2 #242（`git reflog expire … && git gc --prune=now` 从 deny 挪到 approval）

- 那一条属于 `git_destructive` / `_TARGET_DISCARD` ⇒ 落在 **X5** ⇒ **`once`**（每次都问，绝不记忆）。
- 本设计的门是**正向白名单**（category 必须 == `self_modify`、target_class 必须 == `other`）⇒ #242 新开的审批档位默认 `once`，不需要为它改一行代码。
- 同时提醒：`git_destructive` 的 `matched` 文案里带 `repo=` 与「丢几个提交」—— 那些是**卡片正文**，不进 pattern_key（I7）。

### 9.3 #405（审批人规范身份）

- **grant 的三键快照**与 `approval_requests` 同构：`granted_by`（机器键）· `granted_by_name`（名字快照）· `granted_by_uid`（canonical uid 快照，`approval/decider_identity.py::resolve_decider` 的结论）。
- **`granted_by_uid == ''` 不阻止授予**：grant 不铸造归属（不是 owner / 不是 `created_by`），它只是一条「谁批过」的证据；解析不到就如实记空串，绝不猜。
- 撤销者：`revoked_by = cli:<OS user>`（没有人类 uid 时如实写 CLI 身份）；若实施时已有 CLI→uid 解析，按 `approval-identity.md` 同法落 `revoked_by_uid`（可选，不阻塞）。
- 自批检查（同人比较）不适用于 grant（grant 没有「提议者」）。

### 9.4 卡片 UX（#371 / `approval.md` §4.4 四段式）

- 四段式**顺序不变**（标题 / 原因 / 目标·命令 / 灰色脚注）；新增的「将记住」一行插在**第三段与脚注之间**（不是新段落 —— 它是这一张卡**专有**的第四件事：授权的作用面）。
- `TARGET_BODY_MAX` 截断纪律不变；`pattern_label` 很短（≤120 字符），不参与截断。
- 决策后的三段式（`build_resolved_card`）不变。

### 9.5 cron / 子智能体 / 非交互回合

- `cron/executor.py`：`suppress_approval_requests()` 的作用域里**不查 grant**（今天直接拒的仍直接拒）；用 `always` grant 的 cron 回合（同 profile）**命中就放行**（§3.3），不命中照旧发卡给 home channel。
- 子智能体 worker：同 `suppress_approval_requests()` 口径 ⇒ grant 永不生效。
- `set_session_id("")` 在这些场合 ⇒ 没有 `session` grant 命中。

---

## 十、失败语义与安全测试

### 10.1 fail-closed 清单

| 情形 | 行为 |
|---|---|
| 判不出是否可记忆 / 派生抛异常 | `eligible=false` ⇒ 2 按钮、`once`（绝不因为 scope 逻辑抛错而把命令放过去或卡死） |
| 读 `approval_grants` 失败（库坏 / 缺表 / 锁超时） | 当「没有 grant」⇒ 照常发卡（**绝不**因为读不到而自动放行）；打一行 `[approval-grants] read failed …` |
| 写 grant 与写决策的事务失败 | 整笔回滚，审批保持 `pending`，回调回执失败（不出现半截态） |
| 收到 `approve_session` 但 session id 为空 | 本次照批；`scope` 记 `'once'`；`grant_refused:no_session` 审计 |
| 收到 `approve_*` 但 `eligible=false` | 本次照批；`scope` 记 `'once'`；不建 grant；`grant_refused:ineligible` 审计 |
| `requester` 非 `agent:<profile>` / profile 空 | 不可记忆（X7） |
| 过期 / 已撤销 / 别的 profile 的 grant | 查不到 ⇒ 照常发卡 |
| 子智能体作用域 | 不查 grant，直接拒（今天的行为） |
| 卡片发送失败 / 超时 | `timeout`（fail-closed），与 scope 无关 |

### 10.2 安全测试（机检，`tests/test_approval_scope.py`）

1. **伪造 scope**：构造 `approve_always` 回调打到一张**不可记忆**的卡上 ⇒ `scope='once'`、无 grant、审计 `grant_refused:ineligible`。
2. **跨 profile**：profile A 的 `always` grant 对 profile B 的同 `pattern_key` 请求**不命中**（必须仍发卡）。
3. **写不进门**：`cp` / `sqlite3 … UPDATE` / 重定向写 / `chmod` 类命令 ⇒ `eligible=false`；即使 DB 里手工插一条同键 grant，lookup 也因 `eligible=false` 不生效（**门在 lookup 侧也判**，不只靠建 grant 时不写）。
4. **扫描不完整**：脚本读不到（权限 / 不存在）/ 超 64 KiB / 含 `$VAR` 路径 ⇒ `eligible=false`。
5. **无证据的 unknown**：`python3 -c "import shutil; shutil.copy(...)"` ⇒ `eligible=false`。
6. **过期 / 撤销即失效**：把 `expires_at` 改到过去 / 写 `revoked_at` ⇒ lookup miss（仍发卡）。
7. **冒名复用**：`grant` 覆盖的 `approval_requests` 行必须 `decided_by='grant:<id>'` 且 `scope` 与 grant 一致；`use_count` +1 且只 +1。
8. **重放**：同一 `approval_id` 第二次 `resolve` 返回 False，grant 不重复建（rowcount 守卫）。
9. **并发**：两个线程同时 `resolve` 同一张卡（一个 `always`、一个 `reject`）⇒ 只有一个成功；grant 与 `approval_requests` 状态一致。
10. **upsert 幂等**：同一 `(profile, pattern_key)` 授予两次 ⇒ `approval_grants` 仍 1 行，`expires_at` 刷新。
11. **session 衰减**：换 `session_id`（模拟 `/new`）⇒ 旧 session grant 不命中；进程内表被清（模拟重启）⇒ 全部不命中，`always` grant 仍命中。
12. **键不含正文**：对含 SQL 字面量 / 路径参数的命令，断言 `pattern_key` 不含 `SELECT` 以外的正文片段、不含源码、不含时间戳；同形状两个变体（换列名 / 换空白 / 换引号）产生**同一个键**。
13. **「只降询问频率」不变量**：`read` verdict 的命令在 `approval_grants` 里塞满同键 grant 也**不经过 grant 路径**（走 `allow` 的审计行，`use_count` 不增）；`deny` 永远 deny。
14. **子智能体作用域**：`suppress_approval_requests()` 下存在有效 `always` grant ⇒ 仍拒。

### 10.3 必须保持不回归的既有行为

- 2 按钮卡（不可记忆的 `code.modify`）与 `story.delete` / `story.complete` 的文案、按钮、body；`approval` 旧回调 `approve` 等价 `approve_once`。
- `approval_requests` 的 `decided_by` / `decided_by_name` /（#405 的）`decided_by_uid` 语义不变；`decided_identity` 证据不变。
- `self_guard_events.decision` 仍是 `deny|allow|approval` 闭集。
- 既有测试：`tests/test_approval_engine.py`、`test_approval_guard.py`、`test_approval_adapters.py`、`test_approval_card_v2.py`、`test_approval_card_ux.py`、`test_approval_card_three_section.py`、`test_approval_identity.py`、`test_approval_session_context.py`、`test_approval_no_session_fallback.py`、`test_run_feishu_approval_dispatch.py`、`test_story_delete_approval.py`、`test_story_complete_approval.py`、`test_self_guard.py`、`test_self_guard_code_exec.py`。
- `python -m shepherd.locales check`、`bash scripts/check-docs.sh`。

---

## 十一、实现拆解与验收

### M1 · 模式键与可记忆判定（纯函数，无 I/O）

- 新增 `src/shepherd/approval/pattern.py`：`derive_scope_hint(tool_name, command, result) -> ScopeHint | None`（`ScopeHint = {pattern_key, pattern_label, verb, form, target, evidence, session_id, profile}`）；eligibility 硬门槛（§5.1）、证据（§5.2）、扫描完整（§5.3）、归一化（§4.2）。
- 复用（**不新写**）`self_guard` 的 `_split_segments` / `_split_heredoc_units` / `_extract_code_exec_source` / `_code_exec_protected_hits` / `_code_exec_script_targets` / `_scan_script_file` / `_extract_write_targets` / `_sqlite3_write_hit` / `_classify_code_exec_detail`。为可 import，把需要的私有函数在 `self_guard` 侧**收成一个小接口**（`scope_probe(command) -> ScopeProbe`），**不改任何判据**。
- 验收：§4.3 全部样例逐行断言；12/13 号安全测试。

### M2 · 存储 + 引擎 + 自防护接线

- 新增 `src/shepherd/approval/grants.py`：`ensure_schema(conn)`（新表 DDL）、`add_always(...)`（upsert）、`lookup(profile, pattern_key, session_id) -> Grant | None`、`session_add / session_lookup / forget_session`（内存表 + 锁 + 上限）、`revoke(grant_id, by, reason) -> bool`、`list_active(profile=None)`、`prune(older_than_days)`。
- `approval/engine.py`：`SCHEMA_SQL` + `_ensure_schema_on` + `resolve(..., scope="once")`（条件 UPDATE + grant 同事务 + `scope` 列写入）+ 新方法 `record_grant_covered(...)` + `ApprovalRequest.scope`。
- `security/self_guard.py`：`_session_id` ContextVar + `set_session_id/session_id`；`request_code_modify_approval` 加 grant 查找（命中 → `record_grant_covered` → `audit_allow` + `matched='grant:<id>'`）与 `context["scope"]`。
- `core/loop.py`（两处 `registry.set_session_id` 旁）+ `cron/executor.py`：`set_session_id(...)`。
- 迁移 072 + 四处同改（§6.4）。
- 验收：1–11 号安全测试；迁移升级窗口测试（老库 → 072，`approval_requests` 保留原行且 `scope='once'`）。

### M3 · 飞书卡片与回调

- `approval/adapters.py`：`_buttons(scope_eligible, has_session)`、`_generic_body` 的「将记住」行、`ApprovalCallback.scope`、`parse_callback` 新取值、`build_resolved_card` 的 scope 状态句。
- `gateway/run_feishu.py`：分发条件、`callback.scope` 透传、回执文案。
- `locales/zh.yaml` + `locales/en.yaml`（§8.6）。
- 验收：可记忆卡 4 按钮 / 不可记忆卡 2 按钮 / 旧卡点 `approve` 仍 `once`；`tests/test_approval_card_v2.py` / `ux` 回归绿。

### M4 · 可观测 + CLI

- `cli.py`：`approval` 子命令组（`grants list [--profile] [--json]` / `revoke <id> [--reason]` / `prune --older-than`），复用 `_operator_identity()`；不动 `api/`。
- `docs/design/approval.md`（§4 加作用域小节 / §七 决策行 / §八 代码位置 / §九 测试）＋ `docs/security/self-guard.md` §七 指针 ＋ `docs/ADR.md` 条目。**（本文所在 PR 已完成这部分文档）**
- 验收：CLI 三子命令可跑；§7.4 三条 SQL 能出数；`check-docs` 绿。

### M5 · 端到端（手工路径）

1. 在同一会话里连发 3 次同形状的只读 `sqlite3 … SELECT` ⇒ 第 1 次弹卡（4 按钮）→ 点「本会话允许」→ 第 2、3 次不弹卡；`approval_requests` 里多 2 行 `decided_by='grant:<id>'`、`scope='session'`。
2. `/new` 开新会话后同命令 ⇒ 重新弹卡（session 衰减）。
3. 点「始终允许（30 天）」⇒ 换会话 / 重启网关后同命令仍不问；`shepherd approval grants list` 看得到，`revoke` 后立刻恢复询问。
4. 写命令（`cp`/`sqlite3 … UPDATE`）在任何时候都弹卡（且只有 2 按钮）。
5. `python3 -c "…"` 无只读证据 ⇒ 2 按钮。
6. `git push` / `git destruct` / `self_process` ⇒ 2 按钮。
7. profile B 发同形状命令 ⇒ 仍弹卡（不跨 profile）。
8. 手工把 `expires_at` 改到过去 ⇒ 重新弹卡。

### 交付判据

- `bash scripts/check-docs.sh` 绿；`python -m shepherd.locales check` 绿；`bash scripts/dev-preflight.sh push` 绿（红线扫描 `扫描行数 > 0`）。
- 本版**只交文档**：不动 `src/`、`locales/`、`docs/contracts/`、`migrations/`；不建 tag / Release。

---

## 十二、不做 / 已知限制

- **不做**：HTTP 端点（`/v1/approvals/grants` 之类）· agent 可调用的 grant 工具 · 跨 profile 共享 grant · 全局 / 通配模式 grant（`sqlite3 *` 这种）· 自动续期 · **永不过期** 的 `always` · grant 覆盖 `write_file` / 其它非 `terminal` 工具 · `unknown` 且无证据类别的记忆 · `write` 档的任何记忆 · Hermes 那种「会话内连续 3 次 DENY ⇒ 硬停」（与作用域无关，另议）。
- **只读证据是词法的，不是证明**（§5.2）：`evidence` 只是命令文本里的闭集痕迹。对 `unknown` verdict 的 grant = 「同形状、同证据标记的未证明命令不再询问」；真正被 AST 证明为 `read` 的命令从不经过 grant（它们直接 allow）。给 `unknown` 开口子是操作者的显式决定，代价由 30 天 TTL + 可撤销 + `target_class=other` 小口子 + 每次复用留痕来兜。
- **`session` 不跨进程**：网关重启后 session grant 消失（会话 id 还在，但内存表没了）—— 宁可多问一次。
- **`session` 撤不了（CLI 层面）**：靠结束会话 / 重启；这是「进程内、零持久化」的直接代价（§7.2）。
- **lookup 与 revoke 的竞争**：撤销只对提交之后开始的请求生效；正在读的那次按读到的状态走（本地 SQLite，不做跨进程锁）。
- **模式是粗粒度的**：`target` 到保护路径一级，不区分 SQL 的表 / 列名；两条不同的 `SELECT` 命中同一个 `~/.shepherd/data` 会共享一个键（这正是要的合并），代价是「这一类 read 以后都不问了」—— 卡片上必须显示 pattern（§8.2），由操作者决定要不要为这一整类开口子。
- **依 #170 的进度**：只读证明一旦覆盖更多写法，可记忆的 `unknown` 集合就变小（预期收益的一部分会被「直接 allow」吃掉，这是对的方向）。
- **牧笛 / 网页壳的 `actions`**：内核接口就绪；牧笛仓要多发两枚按钮是独立 follow-up（§8.5）。
- **迁移号依赖 #405**：071 归 #405（`decided_by_uid` 列），本文占 072；若顺序反转则顺延，规则与 `migration-baseline.md` 一致。
