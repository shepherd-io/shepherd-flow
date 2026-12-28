# 群 → 项目绑定 · Group → project binding

> 对应代码：`src/shepherd/gateway/project_binding.py`、`src/shepherd/gateway/tools/project_admin.py`、
> `src/shepherd/migrations-runtime/029_project_groups.sql`、`src/shepherd/core/loop.py`（注册）、
> `src/shepherd/gateway/run_feishu.py`（每消息注入上下文）
> 对应验收：`tests/test_project_binding.py`
> 阶段：项目归属 + 知识库推进序列的 C2（只加表、可解析、可审计；不改群聊消息处理主路径）

## 一、要解决的问题

会话与记忆回答的是「**谁**在**哪儿**说话」，回答不了「**这个群在为哪个项目干活**」。
项目是数据隔离的命名空间（项目删档、权限、统计都挂在它上面），所以归属必须：

1. **落库** —— 进程重启不丢；
2. **可解析** —— 一条群消息进来，网关能立刻回答 `chat_id → project_id`；
3. **可审计** —— 谁、何时、把哪个群绑到了哪个项目，事后查得到。

## 二、数据模型（runtime.db，纯增量）

```text
project_groups(
    chat_id    TEXT PRIMARY KEY,      -- 飞书群 id；PK ⇒ 一群一项目（v1）
    project_id TEXT NOT NULL,         -- 指向 flow.db.projects.id
    bound_by   TEXT NOT NULL,         -- 操作人 human:<open_id>；**不允许为空**
    bound_at   TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    note       TEXT NOT NULL DEFAULT ''
)
INDEX idx_project_groups_project ON project_groups(project_id)
```

三条不变式：

1. **一群一项目** —— `chat_id` 是主键，重复绑定不会长出第二行。将来放开多项目只需把
   主键改成联合唯一（`chat_id, project_id`），读侧口径不变。
2. **不允许匿名绑定** —— `bound_by` 为空直接 `ValueError`。审计里出现「谁绑的：空」
   等于没有审计；宁可拒绝，也不写一条查不到责任人的行。
3. **跨库关系不在 DDL 里造假外键** —— `project_id` 指向 `flow.db`，SQLite 做不到
   跨库外键；项目存在性由**工具层**校验（绑定不存在的项目 ⇒ `project_not_found`）。

## 三、读写口径（`gateway/project_binding.py`）

| 函数 | 语义 |
|---|---|
| `resolve(chat_id)` | → `project_id` 或 `None`。未绑定 / 表不存在 / 库打不开 / 库损坏**一律返回 `None`，绝不抛异常** |
| `get_binding(chat_id)` | → `Binding` 或 `None`（同上，不抛） |
| `bind(chat_id, project_id, bound_by=…, note=…)` | 幂等 upsert：未绑定 ⇒ `bound`；同一项目 ⇒ `already_bound`（**一个字都不改**）；换项目 ⇒ `rebound`（原地更新，仍是一行） |
| `unbind(chat_id)` | 真删掉了行才返回 `True`；未绑定 / 库错 ⇒ `False` |
| `audit_event(...)` | 写 `audit.db.decision_audit`（见 §五） |
| `ensure_schema(path=None)` | 运维 / 部署显式建表（幂等）；写入路径本来就会自愈 |

**为什么解析不抛异常**：网关在**每条群消息**上都会问「这个群属于哪个项目」。
解析路径抛异常 = 一个坏库把整群消息打死；而未绑定是**正常状态**（新群、单聊、
还没归属），不是故障。fail-closed 在这里的含义是「当作没绑定继续跑」，不是「拦消息」。

## 四、工具层：`bind_project`（`gateway/tools/project_admin.py`）

人类用自然语言说「把本群绑到 shepherd 项目」，智能体据此调用工具 —— **不设群内指令**
（指令要处理权限、拼写、误触发）。

```
bind_project(action=bind|unbind, chat_id?, project_id?, note?)
```

- `chat_id` 省略 ⇒ 用**当前消息上下文**的群（人类说「本群」的情形）；
- `project_id` 接受**项目 id 或项目名**（`project_list` 可查）；
- `action=unbind` 时，若传了 `project_id` 必须与当前绑定一致（防「解绑错了项目」）。

### 4.1 权限（工具层，fail-closed）

| 判据 | 结论 |
|---|---|
| 认不出发言人（无 `open_id` / `user_id`） | `denied / unauthenticated` —— **不匿名绑定** |
| 项目 owner（`projects.created_by` 对账，或 `project_members` 角色 owner） | 允许 |
| `deployment.feishu.allowed_users` 白名单命中（含 `*`） | 允许 |
| 其余 | `denied / forbidden`，不落库 |

- 身份由**网关注入**（`run_feishu._process_message` 每条消息前调
  `set_project_admin_context(...)`），**不取模型自述**。
- 白名单与**审批卡操作白名单同一个配置源**（`deployment.feishu.allowed_users`），
  不另造开关；空集 ⇒ **只有 owner**（不是「所有人」）。
- 本仓没有原生多用户 ACL，权限只能做在工具层（设计 §八）。

### 4.2 返回值

`status` ∈ `ok` / `denied` / `rejected` / `error`。成功时 `result` ∈
`bound` / `already_bound` / `rebound` / `unbound` / `not_bound`，
并回执 `project_name`、`bound_by`、`bound_at` —— 智能体据此向人类复述
「哪个群、哪个项目、只在这里生效」。

## 五、审计（复用既有通道）

每次**真实变更**（`bound` / `rebound` / `unbound`）写一条 `audit.db.decision_audit`：

- `decision_type = 'project_binding'`
- `session_id = chat_id`
- `summary`：`bind chat=oc_xxx project=prj-y by=human:ou_z outcome=bound note=…`
- `context_snapshot`：同内容的 JSON（结构化检索）
- `created_at`：发生时间

重复绑定是 no-op ⇒ **不产生审计噪音**；被拒绝的调用由工具层记
`outcome=denied`（防越权留痕）。审计写失败只 `warning`，**绝不阻断绑定** ——
但数据变更已提交，这一点在代码注释里写明（审计是旁路，不是事务的一部分）。

## 六、DDL 双写纪律

`runtime.db` **不在启动时跑 MigrationRunner**（`scripts/install.sh` 的 doctor 说明：
runtime / flow / audit 自带 schema，由各模块自愈）。所以：

1. 运行时 DDL 在 `project_binding.SCHEMA_SQL`（写入路径 `CREATE TABLE IF NOT EXISTS` 自愈）；
2. `migrations-runtime/029_project_groups.sql` 是同一份 DDL 的**可审阅契约与 repair 基线**，
   文件头声明 `-- carrier-db: runtime`（跑错库整文件跳过 + WARN，ADR 2026-11-26）；
3. `tests/test_project_binding.py` 把两处 DDL **去注释压空白后逐字比对**，并把迁移
   在空库上重放两次证明幂等。

> ⚠️ **编号重号是刻意的**：默认目录 `migrations/` 已有 `029_acceptance_superseded.sql`，
> 运行时目录的 029 是另一条独立迁移。两个目录是**不同载体库的账本**，编号各自递增；
> 因此「运行时迁移没混进 flow.db」这条断言按**迁移名**判，不按版本号
> （`tests/test_migration.py::TestCarrierScope`）。

## 七、与其它卡的关系

- **C1** 负责「这个项目里谁干什么」（`project_agent_roles` / `project_kb`，flow.db）；
  本卡负责「消息从哪儿来属于哪个项目」（runtime.db）。两者都不做路径沙箱。
- **C3** 消费本卡的 `resolve(chat_id)`：群聊会话键改为 `profile × project × topic`。
  未绑定 ⇒ `None` ⇒ 回落现有键，**不拦消息**。
- **团队规范 `AGENTS.md` 的项目层 / 仓库层**也把「群话题 → 项目绑定」当作项目上下文来源之一
  （**回落**：有会话焦点 Story 时以 Story 的项目为准，与路径工具同一解析入口）——
  见 [团队规范 AGENTS.md](agents-md.md) §六。本卡不要求群里先有 Story 才能注入项目规范。
- 本卡**不改群聊消息处理主路径**：只加一份上下文注入（与 `set_project_context`
  同位置、同形状）和一个新工具；路由 / 排队 / 会话创建逻辑一字未动。

## 八、验证

```bash
pytest tests/test_project_binding.py -q
```

- 绑定 / 解绑 / 解析；未绑定 ⇒ `None`；坏库 ⇒ `None`（不抛）；
- 重复绑定幂等（`bound_by` / `bound_at` / `note` 均不变）；换绑原地更新；
- 匿名绑定 / 参数缺失 ⇒ `ValueError`，一行不写；
- 审计三条（bind / rebound / unbind）逐条可查，no-op 不产生记录；
- 工具权限：无身份 / 非 owner / 非白名单 ⇒ `denied` 且不落库；owner 与白名单放行；
- 029 迁移可重放且与运行时自愈 DDL 逐字一致。
