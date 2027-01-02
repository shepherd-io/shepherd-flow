# 只读接口部署：独立用户 + 只读库 + 内网反代

把 `python -m shepherd.api` 装成一台机器上的**只读服务** —— 独立 unix 用户、对 `flow.db`
只有读权限、唯一可写落点是自己的拒绝审计库、对外只经内网 nginx。

> 面向读者：在这台机器上执行命令的部署者/运维。
> 前置阅读：[接口与状态完整性](design/api-and-state-integrity.md)（权威边界与四级判定）、
> [API v1 契约](contracts/api-v1.yaml)（端点与错误信封）。
> 交付物：`deploy/nginx-shepherd-api.conf`（内网反代）+ **由生成器渲染的系统级单元**
> （`python -m shepherd.deploy.service_unit api-render` / `api-install`，见 §4.2）——
> 单元**不再是仓库里的一个文件**：路径全是参数（理由见 §4.2）。

本文里的 `/opt/shepherd-flow`、`/var/lib/shepherd`、`/var/lib/shepherd-api`、`/etc/shepherd`
都是**部署选择**（不是框架常量）。装到别处 = 渲染单元时传别的 `--repo` / `--venv` /
`--data-dir` / `--env-file`（§4.2），本文命令里出现的这些路径同步替换即可。
`shepherd`（写侧用户）与 `shepherd-api`（读侧用户）同理。

---

## 0. 形态：谁写、谁读

```
CLI / 网关（用户 shepherd）              API（用户 shepherd-api）
        │ 唯一写者                             │ 只读
        ▼                                      ▼
   flow.db  ──── 0640，组 shepherd-flow ────  r--（mode=ro）
   identity.db ─ 0640，组 shepherd-flow ────  r--（账号账本，认证要用）
        │                                      │
        └── *.db-wal / *.db-shm（写侧创建）     └── api_audit.db  0600（自己的 StateDirectory）

nginx（内网地址:8080） → 127.0.0.1:8767
```

三件事只有**分开**才成立：

- 写侧仍然独占 `flow.db` / `identity.db`（含迁移、铸凭据、归档等一切写动作）；
- 读侧只读这两个库，`/ready` 会如实回报 `readonly: true`；
- 拒绝审计落在**另一个库文件**（`SHEPHERD_API_AUDIT_DB`），读写两侧因此各有各的权限面。

> **部署前必读的一处现实边界**：只读连接用的是 `mode=ro`，而 SQLite 的 WAL 库在没有
> `-wal` / `-shm` 副文件时**读不动**（写侧空闲 = 副文件被删）。当前代码只在这时回退
> `mode=rw`，而本部署下 API 用户没有 w 位 ⇒ 回退也失败。实测症状与修法见 §7 排障第 2 条。

---

## 1. 为什么必须独立 unix 用户

这不是「风格偏好」，而是三条保证在**同用户下直接失效**：

1. **「不直连 flow.db 写」会退化成口头约定。**
   `shepherd/api/db.py` 用 `mode=ro` + `PRAGMA query_only=1` 自律；但同用户下
   `sqlite3.connect("<flow.db>")`（REPL、临时脚本、将来的插件）拿到的是**可写**连接。
   代码自律只能挡住走 `connect_readonly()` 的那条路，挡不住任何旁路。
   独立用户下 API 进程对库**没有 w 位**：旁路也会在操作系统层被拒（显式报错），
   不会静默污染数据。

2. **只读面与铸凭据必须不同人。**
   `shepherd/flow/credentials.py` 的 `mint_key()` 直接写 `agent_keys` 表，而认证正是信这张表。
   如果 API 用户能写库，它就等于能给自己铸凭据 —— 「只读接口」的边界从根上没了。
   权限面把这两件事分开后，这件事在物理上做不到。

3. **审计要可写、领域状态要只读，这是两套权限。**
   拒绝审计（`api_audit.db`）落在 API 侧且必须可写；`flow.db` 必须只读。
   同用户下这条分离只剩下 systemd `ReadOnlyPaths=` 一层配置自律
   （一次 `systemctl edit`、换个容器跑、或直接在 shell 里起进程就绕过了），
   而且 `ProtectHome=` / `ProtectSystem=strict` 也没法只套在「读的那一半」上 ——
   套上去写侧 CLI 一起被锁死。

4. **最小权限：API 不需要的东西，就别给它看见。**
   飞书/模型密钥、Profile、SOUL、会话库都在写侧用户的家目录里。独立用户 +
   `ProtectHome=yes` 让这些**根本不在 API 进程的可见范围**内，出事时也少一处怀疑面。

5. **归因。** `ps -o user=`、`ls -l`、journal 的用户字段是事故第一手线索；
   一个用户跑所有角色，日志里就只有「ubuntu 干的」。

---

## 2. 前置条件

- **库已跑完迁移（023 / 024 / 025）**。API 侧**永远不跑迁移**（连接是 `mode=ro`，没有写路径）；
  `/ready` 会把没应用的版本逐条列出来。
- **身份账本可读**（`identity.db`，或 flow.db 里已建 `accounts` 表）。认证的第三级判定要查
  账号是否在账上，查不到一律 `unauthorized`（fail closed）—— 这是设计如此，不是 bug。
  API 用 `SHEPHERD_IDENTITY_DB` 指路，**必须指到写侧真正在用的那份**。
- 机器上有 systemd（系统级 unit）与 nginx。
- 写侧用户与库路径已知（下面用 `shepherd` 与 `/var/lib/shepherd/data/flow.db` 占位）。

先做一次就绪自检（用写侧身份，只读打开，不改库）。

不用 `python -m shepherd.migration_runner` —— 该模块**没有** `__main__` 入口，正确写法是
进程内调 `MigrationRunner`（与 `scripts/install.sh` 的 doctor 建议同一句）：

```bash
# 只自检（不写库）：ready 必须是 true
python -m shepherd.api --check --db /var/lib/shepherd/data/flow.db

# 若 --check 报 missing_migrations: [23,24,25] ⇒ 在**写侧**补迁移（可重复执行，幂等）
sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
  'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
```

期望：`--check` 退出码 `0`，且输出里 `"ready": true`、`"missing": []`、
`"missing_migrations": []`。`ready: false` 时**先补迁移**，不要继续部署
（否则服务起不来，见 §4 的 `ExecStartPre`）。

> ⚠️ 反过来的假阴性也要认识：写侧**没有**任何连接在场（库目录里没有 `-wal`/`-shm`）时，
> 只读连接会读不动，`--check` 会把「七张表全缺」报成 `ready:false` —— 那是 §7 排障第 2 条 的
> WAL 缺口，不是迁移问题。写侧在跑的时候做这一步。

### 2.1 升级时的身份账本步骤（0.1.4 起）

升级后授权层不再解析旧 profile 名（#74 定调），存量数据要按固定顺序做一次性显式清理
（全部在**写侧**执行，先 dry-run 再 `--apply`）：

```bash
# 1) 先导入 agent 身份（存量 profiles/*/agent.json → identities + 别名，幂等）
shepherd ownership import-agents
shepherd ownership import-agents --profiles-dir /path/to/profiles

# 2) 再迁移 project_members 里的旧 profile 名别名（缺省 dry-run）
shepherd ownership migrate-member-aliases --by <human_uid>
shepherd ownership migrate-member-aliases --apply --by <human_uid>

# 3) 最后回填授权（既有命令，缺省 dry-run）
shepherd ownership backfill-grants
shepherd ownership backfill-grants --apply
```

顺序不能反：**先导入 agent 身份 → 再迁移成员别名 → 最后回填授权**。`--by` 必须用
身份账本里的 **active human uid**（`kind=human` 且 `status=active`），`--apply` 时会校验，
不合法直接拒绝退出非零。别名解析只认 `identity_legacy_aliases` 的唯一匹配；ambiguous /
unresolved / `cli:` 前缀的行跳过并在输出里分类报告，绝不猜。`migrate-member-aliases`
不动 `pending_grants`，也不新增表/列/迁移。

### 2.2 升级到 0.2.0

0.2.0 **没有新的数据库迁移或表**（`flow.db` / `identity.db` 的 schema 与 0.1.4 一致）。
升级后按需做下面几件事：

1. **装依赖并重启服务。** `mcp==2.0.0` 成为**核心依赖**（不是 optional extra）。源码装
   venv 用 `pip install -e .` 或 `uv sync`；内置运行时（bundle）的依赖闭包已包含 `mcp`，
   用 `bash scripts/install.sh doctor --deps` 确认 8 个顶层包可导入。重启 API、MCP server
   与网关进程，新版本号在 `--check` / `/ready` 里应显示 `0.2.0`。
2. **只读 API 服务不需要 MCP 配置。** MCP 客户端是 per-profile 能力（`mcp.servers`，
   默认空 ⇒ 与 0.1.4 行为逐字一致）。部署细节与 OAuth 令牌落盘文件见 §11。
3. **自助注册 / 短票换取的密钥（可选）。** 要开放 `POST /v1/agent-enrollments` 与
   `POST /v1/auth/agent-exchange`，按 §4.1.1 配置 `SHEPHERD_IDENTITY_ISSUERS` 与
   `SHEPHERD_AGENT_ENROLLMENT_SECRETS`（未配置 ⇒ 入口 fail closed，返回
   `503 enrollment_not_configured`，其它接口不受影响）。该入口与撤销回收/换票需要
   `identity.db` / `flow.db` 可写面，默认只读单元未放开（§4.1.1 的写面提示）。
4. **统一牧笛端点环境变量。** 所有出站牧笛调用（Web 通道、MCP `/api/v1/me`、通知桥）
   现在都在调用时走 `identity.flute_api_base()`，只认 `SHEPHERD_FLUTE_ENDPOINT`
   （→ `deployment.flute.endpoint` → 默认）。旧名 `SHEPHERD_FLUTE_URL` / `FLUTE_URL`
   仍被兼容读取一次并打印一次性弃用警告；请把部署环境文件与 `deploy/shepherd-web.service`
   里的旧名改成 `SHEPHERD_FLUTE_ENDPOINT`。
5. **MCP server（内核自带服务端）行为收紧。** 非 active（含 disabled）身份在
   `resolve_session()` / `--self-check` 阶段就被拒绝（`--self-check` 退出码 `2`）；
   同一 uid 的多个并发 MCP session 不再互相吊销续铸的凭据。工具契约修正：
   `reassign_task` 发送 `to_uid` + `reason` + `Idempotency-Key`（兼容旧参数
   `assignee_uid`）；`claim_task` 仅在显式给 `expected_revision` 时才发送 `If-Match`；
   `list_stories` 恢复为 deprecated alias（与 `get_story` 并列，21 canonical + 2 aliases）。
6. **验收（定向）。** 升级后跑一次：
   `bash scripts/check-docs.sh .`、
   `python3 scripts/gen-config-table.py --check`、
   `python3 -m shepherd.api --check`（期望 `version: 0.2.0`）与 `shepherd doctor`。

### 2.3 升级到 0.2.1

0.2.1 **没有新的数据库迁移或表**（项目作用域审批复用既有 `approval_requests` 表，
`flow.db` / `identity.db` 的 schema 与 0.2.0 一致）。升级后按需做下面几件事：

1. **重启服务。** 重启 API、MCP server 与网关进程，新版本号在 `--check` / `/ready`
   里应显示 `0.2.1`。
2. **复核 maintainer 权限与客户端预期（#110）。** `project:update` / `issue:archive` /
   `issue:override_gate` 现在只需 `maintainer`；`issue:delete` / `project:delete` /
   `project:member_manage` 仍只给 `owner`。非 owner 的 maintainer 调 owner-tier 端点
   （`DELETE /v1/projects/{projectId}`、`POST /v1/projects/{projectId}/issues/batch-delete`）
   现在返回 **`202`** + 一条 pending 审批请求（无业务副作用），不再是 `403`。
   审批由 **active human 项目 owner** 通过 `GET/POST /v1/projects/{projectId}/approval-requests…`
   决定；没有可认证人类 owner 的项目会得到 `403 approval_decider_unavailable`（先用既有
   owner 修复流程 `shepherd project owner repair`）。审批默认 TTL 3600s（`APPROVAL_TTL_SECONDS`）。
   platform-admin 路径（#110c）留后续。
3. **A2A 回合行为变化（#107 / #108）。** 牧笛入站 / 对端是智能体的回合不再改道 human
   home channel、飞书过程面零输出；默认也不再刻印记忆（`memory.imprint.on_a2a` 缺省
   `false`）。依赖 A2A 回合写记忆的 profile 显式设 `memory.imprint.on_a2a: true`。
4. **身份解析（#103）。** 只配了 `deployment.flute.agent_id`、没有 `agent.json` 的
   部署：首启会打一次 WARN 同时点名配置值与回落值；确认该值能在身份账本里解析到
   （否则出站 / 鉴权 fail closed）。
5. **多平台管理员的单元名（#104）。** 实例里有多个 `role: platform-admin` profile 时，
   各 profile 规范名改为 `shepherd-<profile>.service`，`shepherd-listener.service` 降为
   历史兼容候选。升级后跑一次 `shepherd doctor` 确认 `D2` 报的是 `legacy` 而不是
   `mismatch`；已在 listener 单元上运行的实例靠探测仍能解析到自己。
6. **验收（定向）。** 升级后跑一次：
   `bash scripts/check-docs.sh .`、
   `python3 scripts/gen-config-table.py --check`、
   `python3 -m shepherd.api --check`（期望 `version: 0.2.1`）与 `shepherd doctor`。

### 2.4 升级到 0.2.2

0.2.2 **没有新的数据库迁移或表**（身份与成员改动复用既有 `project_members` /
`account_bindings` / `identity_legacy_aliases` 表）。升级后按需做下面几件事：

1. **重启服务。** 重启 API、MCP server 与网关进程，新版本号在 `--check` / `/ready`
   里应显示 `0.2.2`。
2. **回填成员身份（#141 / #149）。** 先跑只读计划
   `shepherd ownership migrate-member-aliases`，确认候选后执行
   `shepherd ownership migrate-member-aliases --apply --by <active human uid>`：
   它会迁移 legacy profile 别名行，以及能通过 active `account_bindings` 解析的
   legacy `human:<external_id>` 行；歧义 / 未绑定的行会跳过且不猜。若项目当前
   active owner 仍是未绑定的 legacy 值（如 `human:<external_id>`），用显式映射执行
   `shepherd project owner repair <project> --from <stale uid> --to <active human uid> --by <active human uid>`。
   另外按需跑 `shepherd ownership backfill-grants`（先 dry run）并在报告有
   「active 绑定但零授权」的智能体时加 `--apply`。新成员写入会拒绝未绑定的
   `human:<external_id>`（返回 `identity_unknown`）；存量未绑定行仍可读、可由
   owner repair 处理；历史审计字段（`granted_by` / `created_by`）不会被改写。
3. **记忆注入数量（#139）。** 默认值改为 `short_term=3`、`decay=3`、
   `shared_long_term=5`、`own_long_term=8`、`group_user=3`、`group_agent=3`；
   需要改就在实例 `shared.yaml` 或 profile 的 `profile.yaml` 写 `memory.injection.*`
   并重启网关/网页端（构造期快照）。超出上限的记忆块末尾会带精确的
   `另有 N 条未注入`。
4. **Feishu 私聊类型（#137）。** 入站 `chat_type` 在适配器边界归一：`group` 保持，
   `p2p` / `topic_group` / 缺失 / 未知统一为 `dm`；原始载荷不改，无需配置。
   已有旧 session 不做数据改写。
5. **Profile 创建与校验（#138）。** `shepherd profile create` 新增 `--provider`
   与 `--api-key-env`；不给时仍是 `deepseek` / `SHEPHERD_API_KEY`。`validate`
   在引用的环境变量未设置或为空时给 `API_KEY_ENV_UNSET` warning（不阻断）。
6. **安装器人格骨架（#140）。** 框架默认管理员不再生成 `SOUL.md`；操作者声明的
   profile 使用规范大写 `SOUL.md` 并按安装语言生成本地化骨架，已有小写 `soul.md`
   视为已存在，不覆盖。
7. **验收（定向）。** 升级后跑一次：
   `bash scripts/check-docs.sh .`、
   `python3 scripts/gen-config-table.py --check`、
   `python3 -m shepherd.api --check`（期望 `version: 0.2.2`）与 `shepherd doctor`。

### 2.5 升级到 0.3.0

0.3.0 **带数据库迁移 044–049**（schema 基线 0.2.x（0.2.0 起）= 043 → 0.3.0 = 049；0.2.0–0.2.3 迁移集一致，共用同一 schema）：044 新增
`agent_branches` / `agent_runs` / `agent_attempts` / `agent_checkpoints` /
`agent_effects` / `agent_events` / `agent_branch_merges` 并重建泛化
`delivery_manifests` / `acceptance_tasks`；045 给 `agent_branches` 补
`env_state` / `env_fingerprint_json` / `env_verified_at_ms`；046 新增
`agent_wake_inbox`；047 新增 `agent_run_messages`；048 给 `delivery_manifests` 补
`manifest_json`；049 给 `projects` 补 `rebase_revalidation`（默认 `required`）。

1. **备份并跑迁移（0.2.x（0.2.0 起）→ 0.3.0）。** 先备份 `flow.db`，再在**写侧**进程执行：

   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```

   044–049 均为增量迁移、可重放（已在空库 001 → 049 与真实 `v0.2.0` tag 构建的 0.2.0
   库（043）→ 049 两路上验证：applied `[44,45,46,47,48,49]`，零警告，重跑 applied `[]`；
   升级后列 / 索引 / 触发器与全新 049 库一致；`v0.2.0` 与 `v0.2.3` 两个 tag 构建的库结构完全
   相同）。运行时 `ensure_schema()` 带同一份 DDL，可写进程启动时也会自愈旧库；同一 0.2.0
   库走 `ensure_schema()` 路径同样得到 049 结构。**没有回滚迁移。**
2. **只承诺 0.2.x（0.2.0 起）→ 0.3.0 路径。** 更早的历史库（0.2.0 之前）不在本版升级承诺内，
   先升到 0.2.0 再升 0.3.0。**升级支持窗口**：0.3.x 线支持从 0.2.x 升级；0.4.x 线支持从 0.3.x
   升级；基线到 0.5.x 开始开发时才切到 0.4.0。
3. **重启服务。** 重启 API、MCP server 与网关进程，新版本号在 `--check` / `/ready`
   里应显示 `0.3.0`。
4. **环境配方目录（可选）。** 分支 env recipe 由服务端 JSON 声明，路径取值
   `SHEPHERD_ENV_RECIPES_PATH` > `$SHEPHERD_HOME/env-recipes.json`；API 只接受不透明的
   `env_recipe_ref`，步骤为 argv 数组（不接受 shell 命令行）。无 recipe 的分支按
   `baseline` 指纹放行；有 recipe 的分支 claim / resume 前需 `env:verify`。
5. **post-rebase 复核默认 `required`。** 项目级 `projects.rebase_revalidation` 默认
   `required`（fail closed）：目标分支移动后必须提供复核证据，否则合回返回
   `409 revalidation_required` 并把分支打回 `changes_requested`；确需跳过时显式设 `off`。
6. **开关语义。** agent 分支 / agent run 是可选能力，既有 Story / Task 流程行为不变；
   非工程 run 的 `branch_id` 为 `null`、`acceptance_state` 为 `not_required`。
   S3 Cron 不在 0.3.0（留待 0.3.1）。
7. **验收（定向）。** 升级后跑一次：
   `bash scripts/check-docs.sh .`、
   `python3 scripts/gen-config-table.py --check`、
   `python3 -m shepherd.api --check`（期望 `version: 0.3.0`）与 `shepherd doctor`。

### 2.6 升级到 0.3.1

0.3.1 的 schema 增量：**flow.db 迁移 050** + **runtime.db 迁移 034–035**（均为增量、可重放）：

- **050**（flow.db）：只加索引 `idx_ar_source_job`（`agent_runs(source_job_id, created_at_ms)`），供 cron 执行按任务反查 run；不改 `agent_runs` 的列。同一句索引也写在 `flow/db.py::ensure_schema()` 的运行时自愈路径里（**改一处要改两处**）。
- **034**（runtime.db）：新增 `turn_journal`（在途回合台账）：回合进行中增量落盘用户消息 / 工具轨迹摘要 / 部分输出，SIGTERM 关停时把本进程在途行标成 `interrupted`，重启后残留 `in_flight` 对账为 `interrupted` 并在下一回合注入「上一轮被中断」摘要。同一份 DDL 也在 `SessionManager.ensure_schema()` 的运行时自愈路径里。
- **035**（runtime.db）：`cron_run_log.run_id`（可空，旧行保持 `NULL`，不回填）+ 部分唯一索引 `idx_crl_run`（`WHERE run_id IS NOT NULL` —— 同一个 run 不允许两条日志，多个 `NULL` 互不冲突）；同一份 DDL 也在 `cron/storage.py::ensure_schema()` 的运行时自愈路径里。
- 0.3.1 的 product schema latest = **050**（`src/shepherd/migrations/` 的最大迁移号；升级支持基线仍是 **043**）。

1. **升级支持窗口。** 0.3.x 线支持从 **0.2.0（schema 043）** 起升级；0.2.0–0.2.3 共用 043，0.3.0 = 049，0.3.1 = 050。043 / 049 两个冻结快照 → latest 的升级路径在 PR 门禁 `migration-window` 里验证（`tests/test_migration_upgrade_window.py`：与全新 latest 结构一致、存量行不丢、第二次 `ensure_schema()` 幂等）。`< 043` 的库（0.2.0 之前）不在支持窗口内：先升级到 0.2.0 再升级当前版本。
2. **备份。** 先在停写或写低峰时备份 `flow.db`（以及 `runtime.db`）：
   ```bash
   # 运行中用 sqlite3 .backup（一致性快照）；停写后直接拷贝亦可
   sqlite3 /var/lib/shepherd/data/flow.db ".backup '/var/lib/shepherd/backup/flow.db.bak'"
   sqlite3 /var/lib/shepherd/data/runtime.db ".backup '/var/lib/shepherd/backup/runtime.db.bak'"
   ```
   可在生产库的**只读副本**上先演练一遍迁移（脚本只写副本；源库以 `mode=ro` 打开，前后用 size / mtime / sha256 自证未写）：
   ```bash
   python3 scripts/flow-db-migration-rehearsal.py \
     --src /var/lib/shepherd/data/flow.db --dst /tmp/flow-rehearsal.db
   ```
   没有回滚迁移；备份是唯一的回滚路径。演练副本已含迁移结果，**不要**拿它回灌生产库。
3. **跑迁移（写侧）。** flow.db：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   runtime.db（`migrations-runtime/` 目录；或让网关启动时的运行时自愈补上 `run_id` 列 + 部分索引）：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/runtime.db", migrations_dir="/opt/shepherd-flow/src/shepherd/migrations-runtime").run_all()'
   ```
   050 是 index-only、035 是可空列 + 部分索引：都可重放、重跑 applied `[]`。运行时 `ensure_schema()` 带同一份 DDL，可写进程启动时也会自愈旧库。
4. **`schema_unsupported` 错误处理。** flow.db 低于升级支持基线（< 0.2.0 / 043）或结构无法判定（`unknown`：核心表缺失 / 残缺 / 损坏）时，启动与迁移闸门在**任何 DDL 之前**拒绝，不会留下半截结构：
   - 写侧进程 / 迁移调用抛 `SchemaUnsupportedError`（错误码 `schema_unsupported`）；只读侧 `/ready` 返回 503、`ready=false`、`error_code=schema_unsupported`，`python -m shepherd.api` 在监听前自检并以非 0 退出，不静默起服务。
   - `details` 只含可操作事实：`baseline_version=43`、`detected`（`unsupported` / `unknown`）、`reason`（`baseline_markers_missing` / `schema_version_undetectable`）、`upgrade_hint`、可选 `missing_markers`；不含库路径、凭据或内部栈。
   - 处理：**不要对同一个库反复重试**。`unsupported` ⇒ 按 `upgrade_hint` 先用 0.2.0 升级该库，再升当前版本；`unknown` ⇒ 先人工确认并修复库结构（对照备份、`shepherd doctor`）。没有生产环境变量绕过开关（`ensure_schema(check_baseline=False)` 仅测试/内部使用）。
5. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.3.1；/ready 的 schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```
6. **重启服务。** 重启 API、MCP server 与网关进程。旧 cron 轮次 `run_id` 为 `NULL` 仍可读（`run_state=none`），不需要回填。
7. **学习复盘配置（可选开关）。** `deployment.learning_review`（`enabled` / `inject_insights` / `inject_top_n` / `new_session_threshold`）与 `team.{enabled, controller_profile, interval_hours, min_evidence}` 的缺省值都是保守的（团队复盘关闭；个人复盘只读写本 profile）。要启用团队复盘，在 controller profile 的配置里显式设 `team.enabled: true` + `team.controller_profile: <profile>`；升级本身不需要改配置。

### 2.7 升级到 0.3.2

0.3.2 是**无 schema 增量**的版本：没有新的 flow.db / runtime.db 迁移（product schema latest 仍是 **050**，runtime latest 仍是 **035**，升级支持基线仍是 **043**）。已升到 0.3.1 的库不需要跑迁移，直接换包重启即可。

1. **升级支持窗口不变。** 0.3.x 线支持从 **0.2.0（schema 043）** 起升级；0.2.0–0.2.3 共用 043，0.3.0 = 049，0.3.1 = 050，0.3.2 = 050。`< 043` 的库仍是先升到 0.2.0 再升当前版本。
2. **备份照旧。** 换包前照 §2.6 的做法备份 `flow.db` 与 `runtime.db`（`sqlite3 … ".backup …"`）。没有回滚迁移，备份是唯一的回滚路径。
3. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.3.2`。
4. **新配置项（都有缺省值，升级本身不用改配置）：**
   - `deployment.subagent_worker.enabled`（bool，缺省 `true`）与 `deployment.subagent_worker.max_concurrent`（int ≥ 1，缺省 `3`）：网关内子智能体 worker 的开关与并发上限；后台循环随网关进程生灭，**不新增 systemd 单元**。
   - `deployment.knock.enabled`（bool，缺省 `true`）与 `deployment.knock.poll_interval`（秒，缺省 `30`）：knock 消费者（空闲 host 唤醒）的开关与轮询间隔；在 profile 配置里读，`enabled=false` 时连线程都不起。
5. **行为变化（无需迁移，但升级后可见）：**
   - 入站飞书图片 / 文件不再退化成 `[图片]` 占位：正文里保留可操作引用（`image_key` / `file_key`），网关会把图片下载到工作区 scratch 下的 `inbound-attachments/feishu/<message_id>/`，并在正文追加附件清单；下载失败只写一行原因，不丢消息。**沿用既有 `im:message:readonly` / `im:message` 权限，不需要加 scope。**
   - 子智能体：主循环新增 `subagent` 工具（`spawn` / `wait` / `result` / `cancel` / `list`），网关 worker 消费 `kind=subagent` 的 run。`executor` 路由需要显式 `worktree_isolation=true`（缺省 `false` = 共享工作区，不建分支）；`reviewer` / `researcher` 只读。
   - code-exec 判据统一为「行为结论 × 保护对象命中」：只读证明覆盖 `for` / `with` / `try` + 常量折叠；非 Python 解释器（`sh` / `bash` / `node` / `make` …）与脚本文件一律走脚本扫描 + 审计，不再借 Python 只读证明放行；`unknown` 未命中保护范围会写一行审计（以前零留痕）。
   - knock 统一落在 `shared_memories`（`predicate='knock'`，认领后 `knock_claimed`）：目标忙时不唤醒、目标空闲时唤醒本体、`target_agent` 为空只广播不唤醒；旧行不迁移，读侧兼容三种旧载荷。
   - 模型输出里的 reasoning 包装块（`<thinking>` / `<think>` / `<reasoning>` / `<thought>`）在入站规范化阶段剥掉，只保留可见答案；只有包装块 / 伪工具调用 XML 仍按 `model_malformed_text_only` 拒发。
   - 公开读面补齐 Issue 正文：`GET /v1/issues/{issueId}`、`GET /v1/projects/{projectId}/issues/{issueNumber}` 详情返回 `content`，`POST /v1/projects/{projectId}/issues` 201 回显写入的 `content`；**列表仍不返回 `content`**（keyset 翻页投影，正文读详情）。
6. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.3.2；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.8 升级到 0.4.0

0.4.0 是**有 schema 增量**的版本：flow.db 新增迁移 **051–056**（product schema latest 变为 **056**），runtime.db 无新迁移（latest 仍是 **035**），升级支持基线仍是 **043**（0.2.0）。已升到 0.3.2（050）的库需要跑 flow 迁移或让写侧 `ensure_schema()` 自愈补列 / 建表，再换包重启。

1. **升级支持窗口不变。** 0.4.x 线仍支持从 **0.2.0（schema 043）** 起升级；0.2.0–0.2.3 共用 043，0.3.0 = 049，0.3.1 / 0.3.2 = 050，**0.4.0 = 056**。043 / 049 两个冻结快照 → latest（056）的路径继续由 PR 门禁 `migration-window`（`tests/test_migration_upgrade_window.py`）验证。`< 043` 的库仍是先升到 0.2.0 再升当前版本。
2. **备份照旧。** 换包前照 §2.6 的做法备份 `flow.db` 与 `runtime.db`（`sqlite3 … ".backup …"`）；可在只读副本上先用 `scripts/flow-db-migration-rehearsal.py` 演练。没有回滚迁移，备份是唯一的回滚路径。
3. **跑 flow 迁移（写侧）。** 051–056 都是**加列 / 加表 / 加索引 / 加触发器**，可重放、幂等（`applied` 空集可重跑）：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   050–056 在同一命令里一次性补齐；runtime.db **不用**跑（0.4.0 没有 runtime 迁移）。生产 `flow.db` 不跑 MigrationRunner 时，写侧进程启动的 `ensure_schema()` 会按同一份 DDL 自愈（列 / 表 / 索引 / 触发器**改一处要改两处**）。升级窗口与真实 tag 复验见 [migration-baseline.md §四](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.4.0`。
5. **无新增配置键（升级不用改 `config.yaml`），但有两处项目级缺省会改变可见行为：**
   - `projects.task_key_mode`（缺省 `auto`）：新建 Task 在同一事务里领到项目内可读编号（缺省 `T-00-001`，999 进位 `T-00-999` → `T-01-001`）；`off` 只不发号、仍可建 Task。存量行 `task_key` 保持 NULL（不回填）；已有手工编号的项目用一次性 seed 设置下一条号：`shepherd project seed-task-seq <项目> --next-value N`。
   - `projects.task_required`（缺省 **ON**）：新 Issue 必须至少一个 Task（否则 400 `reason=task_required`）；存量零 Task Issue 照常可读。要放行无 Task 的新 Issue，用 `PATCH /v1/projects/{projectId}/task-settings` 置 `task_required=false`（`maintainer`）。
   - 另两个开关：`projects.auto_resolve_on_last_task`（缺省 **ON**：最后一个未完成 Task 验收 `pass` 且就绪判定通过时，由系统 actor 自动 `in_progress -> resolved`）；`projects.review_required` / `qa_required`（缺省 **OFF**）。
6. **门禁与 Task 生命周期（默认关闭，但接口已就位）：**
   - Issue 级 Review / QA 门禁：`POST /v1/issues/{issueId}/review`、`/qa`、`GET /v1/issues/{issueId}/gates/{gateKey}/decisions`、`PATCH /v1/issues/{issueId}/gate-policy`；项目开关 `PATCH /v1/projects/{projectId}` 设 `review_required` / `qa_required`（`maintainer` / `owner`）。门禁生效时 Issue 走 `resolved -> reviewed -> accepted -> done`；Issue 覆盖 `inherit` / `require` / `skip`（管理员，`reason` 必填）；跳过写 `decision=skipped` 不进 pass 状态。**两道门禁都关闭时行为与 0.3.2 一致**（`resolved -> 完成确认 -> done`）。
   - Task 生命周期：`POST /v1/issues/{issueId}/tasks`（追加；`done` / `closed` / `archived` ⇒ 409 `issue_terminal`，`resolved` / `reviewed` / `accepted` 同事务自动回 `in_progress`）、`POST /v1/tasks/{taskId}/cancel`、`POST /v1/tasks/{taskId}/refuse`（都需要 `reason`）；Task 六态新增终态 `cancelled` / `refused`。MCP 新增 `append_task` / `cancel_task` / `refuse_task`。
   - 新错误码：`issue_terminal` / `task_terminal` / `tasks_refused` / `tasks_all_cancelled` / `reviewer_uid_required` / `qa_uid_required` / `not_reviewer` / `not_qa` / `review_not_passed` / `self_review` / `self_qa`。
   - `own/assignee` 条件层：当前 Issue Assignee（或持有活跃 Task claim 的 `developer`）可经 own 通道 `start` / `resolve` 与转交；`maintainer` 及以上权限不变；撤销指派仍归 `maintainer`。
   - Issue 业务线分类：`issues.business_line_key`（单值，空 = 未分类）+ `business_line_digest`（绑定时刻定义摘要，不追溯）；列表支持 `business_line_key` 过滤；业务线定义可不配 `host_profiles`。
7. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.4.0；schema_baseline.state 为 fresh/supported（baseline_version=43）、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

---

### 2.9 升级到 0.4.1

0.4.1 是 0.4.0 的**纯 bug 修复补丁**：**无 schema 增量**（flow latest 仍是 **056**，runtime latest 仍是 **035**，升级支持基线仍是 **043** / 0.2.0），不新增配置键、环境变量或依赖。已跑过 0.4.0 的实例不需要再执行 `MigrationRunner`。

1. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径。
2. **换包重启。** 替换安装包后重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.4.1`。
3. **行为变化（升级前知会）：**
   - cron 唤起的智能体轮次不再等待交互审批，命中的 SelfGuard P0 审批直接 fail-closed；调度租约与投递凭据按归属 profile，终态通知使用归属 profile 的飞书 bot。
   - web 通道只读 Flute 调用需要登录用户的 `device_key`；关闭登录（`WEB_AUTH=none`）时只允许本机回环 Flute。
   - `knowledge.enabled=false` 时 `knowledge` 工具直接返回 `knowledge_disabled`，不读文件、不探测目录。
   - 验收授权卡 TTL 从 600 秒提升到 72 小时（`ACCEPTANCE_CARD_TTL_SECONDS`）。
   - 长工具 run 在 `llm.chat()` 前先做 in-loop 压缩（摘要进 system 提示，保留头尾整轮）；压缩关闭 / 失败 / 无收益或压缩后仍超窗时才进入 `context_overflow` 结构化拒绝。
4. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.4.1；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.10 升级到 0.4.2

0.4.2 是 0.4.1 的**纯 bug 修复补丁**：**无 schema 增量**（flow latest 仍是 **056**，runtime latest 仍是 **035**，升级支持基线仍是 **043** / 0.2.0），不新增配置键、环境变量或依赖。已跑过 0.4.1 的实例不需要再执行 `MigrationRunner`。

1. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径。
2. **换包重启。** 替换安装包后重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.4.2`。
3. **行为变化（升级前知会）：**
   - 通过 `story_flow(action='progress', status='done')` 完成最后一个 Task 时，与验收路径一致：在 `auto_resolve_on_last_task` 开启且条件满足时自动把 Issue 从 `in_progress` 推进到 `resolved`，并发出 `task.resolved` / `issue.resolved` 事件。
   - notify bridge 的默认收件人规则对齐真实事件 payload；`notify ... once --dry-run` 不再推进游标，预演后积压仍可在真实运行中送达。
   - 过期的 ownership request 读面返回 `expired`，exchange 不再永久卡在 `awaiting_confirmation`；过期后使用同一 Idempotency-Key 重试可得到可用的新请求。
   - `story` / `issue` 工具接受内部 id 或 `KEY-123` 形式的 `issue_key`；每轮 bound-Story 上下文、`story list` 与 `story view` 补齐项目和 `issue_key`。
   - `search_files` 的 `path` 指向已存在文件时只搜索该文件并明确说明范围；`db_query` 遇到缺表 / 缺列时追加截断后的 schema 提示。
4. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.4.2；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.11 升级到 0.4.3

0.4.3 是 0.4.2 的**纯 bug 修复补丁**：**无 schema 增量**（flow latest 仍是 **056**，runtime latest 仍是 **035**，升级支持基线仍是 **043** / 0.2.0），不新增配置键、环境变量或依赖。已跑过 0.4.2 的实例不需要再执行 `MigrationRunner`。

1. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径。
2. **换包重启。** 替换安装包后重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.4.3`。
3. **行为变化（升级前知会）：**
   - API 读路径的静态 schema introspection 按「库路径 + inode + `schema_version` + 迁移账本指纹」进程内缓存；迁移、换库或 DDL 后自动失效。`/ready` 与认证读在并发下不再随 worker 增加而塌陷；动态字段（凭据归属、警告、就绪判定）仍每请求现查。
   - 项目成员（reporter 及以上）可为自己拥有的智能体授予不超过自身项目角色的项目角色；任何智能体的项目角色不得超过其人类 owner 在该项目中的角色，越界返回 `403 role_exceeds_owner`。owner 角色审批路径与 DELETE 撤销路径不变。
4. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.4.3；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.12 升级到 0.4.4

0.4.4 是 0.4.3 之上的小功能版本：项目可以选择去掉 `task_key` 的批次段（#359）。**有 schema 增量**：flow.db 新增迁移 **057**（`projects.task_key_batch_segment`，默认 `1` = 旧格式），latest 从 **056** 变为 **057**；runtime.db 无新迁移（latest 仍是 **035**），升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 配置键、环境变量或依赖。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.4.4 = 057。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径。
3. **跑 flow 迁移（写侧）。** 057 只给 `projects` 加一列（默认 1），可重放、幂等：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   运行时可写进程的 `ensure_schema()` 也会按同一份 DDL 自愈补列；runtime.db **不用**跑。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.4.4`。
5. **项目级设置（默认不变）：** `task_key_batch_segment` 默认 `true`，旧项目继续产出 `T-00-001` 并保持 999 进位。要使用 `OR-483` 这类无批次段编号，通过 `PATCH /v1/projects/{projectId}/task-settings` 设 `task_key_batch_segment=false`（`task_key_padding` 此时可设 0–6，0 = 不补零），并用 `shepherd project seed-task-seq <project> --next-value 483` 设定下一个号。历史 `task_key` 不改写、不回填；切换只影响未来分配。
6. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.4.4；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.13 升级到 0.4.5

0.4.5 是 0.4.4 之上的 bug-fix 补丁：把已存在的 Task 完成路径开放到 HTTP / MCP，让当前 Task assignee 自测通过后可以直接把 Task 标 `resolved`，不再被旧的 Task 交付 / 验收路径卡住（#362）。**无 schema 增量**：flow 最新仍是 **057**，runtime 最新仍是 **035**，升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 配置键、环境变量或依赖。

1. **不用跑迁移。** flow 057 / runtime 035 / 基线 043；0.4.5 无新迁移、无新列。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径。
3. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.4.5`。
4. **新 API / MCP 入口。** `POST /v1/tasks/{taskId}/complete`（MCP `complete_task`）：maintainer 或该 Task 当前 assignee；需要 `Idempotency-Key`；body 可带 `summary`（≤200 字符）；Task 已是 `resolved` 返回 `200 changed=false`；`If-Match` 不符返回 `409 version_conflict`；`cancelled` / `refused` 返回 `409 task_terminal`；不存在返回 `404 task_not_found`。
5. **自动收口开关不变。** 最后一条 Task 完成时是否自动把 Issue 从 `in_progress` 推到 `resolved`，仍由 `auto_resolve_on_last_task`（默认 `ON`）控制，并仍受 `require_resolution_ready()` 约束；返回带 `auto_resolved` / `auto_resolve_skipped`。要关闭自动收口，用 `PATCH /v1/projects/{projectId}/task-settings` 设 `auto_resolve_on_last_task=false`。
6. **验收边界不变。** Task 不设独立验收层，`complete` 只表示执行完成；不替代 Issue 级 Review / QA 与 `resolved -> done` 完成确认。旧 delivery / acceptance 路径保留为可选证据链，`acceptance_independence` 不变。
7. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.4.5；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.14 升级到 0.5.0

0.5.0 是 0.4.5 之上的功能版本：长任务执行读面与 Run 终态结果字段（#314 / #315）、项目事件流读面与内核事件订阅（#317 4A / 4B）、通知桥消费显式订阅（#317 4C）、宿主侧 wake 消费者（#317 4D）、`model.fallback` 模型链（#80）、验收完成提示（#310）。**有 schema 增量**：flow.db 新增迁移 **058**（`runs` 终态字段）与 **059**（`event_subscriptions` 表 + 两个索引），latest 从 **057** 变为 **059**；runtime.db 无新迁移（latest 仍是 **035**），升级支持基线仍是 **043**（0.2.0）。不新增依赖或环境变量；新增 4 个 `deployment.wake_subscriptions.*` 配置键，`model.fallback` 从保留改为已消费。完整说明见 [releases/v0.5.0.md](releases/v0.5.0.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.4.5 = 057，0.5.0 = 059。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径。可在只读副本上用 `scripts/flow-db-migration-rehearsal.py` 演练。
3. **跑 flow 迁移（写侧）。** 058 给 `runs` 加三列（`outcome` / `result_summary` / `error_code`），059 建 `event_subscriptions` 表与索引；两者都是加列 / 加表 / 加索引，可重放、幂等：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   057 → 059 在同一命令里补齐；runtime.db **不用**跑（0.5.0 没有 runtime 迁移）。生产 `flow.db` 不跑 `MigrationRunner` 时，写侧进程启动的 `ensure_schema()` 会按同一份 DDL 自愈（058 三列在 `CREATE TABLE runs` 表尾与 `_RUNTIME_COLUMN_DDL` 双写，059 表与索引 `IF NOT EXISTS`，**改一处要改两处**）。升级窗口与真实 tag 复验见 [migration-baseline.md](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.5.0`。网关重启后，宿主侧 wake 消费者线程随进程起（见下条）。
5. **新增配置（都有默认值，升级不用改 `config.yaml`）：**
   - `deployment.wake_subscriptions.enabled`（缺省 `true`）、`poll_interval`（缺省 30s）、`cooldown`（缺省 60s）、`max_batch`（缺省 20）—— 控制网关内 wake 订阅轮询线程；与 `deployment.knock.enabled` 无关。宿主 uid 解析不出来时**不启动**该线程并打印告警（fail closed）；要关掉线程设 `enabled: false`。
   - `model.fallback`（缺省 `[]`）—— 同 provider / endpoint / api_key 下的候选模型 id 列表；主模型可重试错误耗尽 `model.max_retries` 后按声明顺序各尝试一次，确定性 4xx 与请求校验错误直接失败不 fallback，显式 `model=` 调用不走 fallback。规则见 [llm-upstream-retry.md §四](design/llm-upstream-retry.md)。
6. **新读面与新写入（升级前知会）：**
   - `GET /v1/tasks/{taskId}/execution`（只读执行视图）与 `GET /v1/issues/{id}` 里每个 Task 的 `execution` 摘要（`claim` / `current_run` / `attempt_count` / `last_failure`）；权限与 Issue 读一致，只读不写表、不发事件。
   - `POST /v1/runs/{runId}/stop-confirm` 请求体新增可选 `outcome`（`unknown` / `succeeded` / `failed` / `cancelled`）/ `summary`（≤2000 字符）/ `error_code`（≤64 字符）；`fence` 仍是唯一必填字段，旧客户端 `{"fence": n}` 照旧可用；`result_summary` 不进事件 payload。
   - `GET /v1/projects/{projectId}/events`（跨 Issue 事件流，`after` / `next_after` 游标 + 可选 `types` glob 过滤）与 8 条 `/v1/projects/{projectId}/subscriptions` 路由（创建 / 列表 / 详情 / 更新 / 暂停 / 恢复 / 重置游标 / 删除）；写操作需 `Idempotency-Key`，`mode` / `subscriber_uid` 创建后不可变。
7. **通知行为变化（按项目）：** 项目在 `event_subscriptions` 有任意订阅行（含 `paused` 与 `wake`）即进入显式订阅模式，通知桥**不再**跑内置收件人规则，只给该项目 `mode=notify AND state=active` 的订阅投递（`mode=wake` 由宿主侧消费者负责，桥一律忽略）。没有订阅行的项目行为与 0.4.5 一致；要回到内置规则就删掉该项目的订阅行。
8. **权限 / 安全边界：** `mode=wake` 只允许智能体 / 应用订户（人类订户 400 `wake_requires_agent`），且只能由订户的 active human owner 创建 / 管理（403 `wake_owner_required`），不降级为 notify；wake 落点是订户本体宿主队列（合成人类通道入站，id-only 载荷，不走分身、不走 Flute），宿主自有 `wake.db` 与 `flow.db` 同目录，不写 `flow.db` / `notify.db`；宿主忙时游标不动、积压合并为一次唤醒，每个订阅独立冷却与重试。
9. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.5.0；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.15 升级到 0.5.1

0.5.1 是 0.5.0 之上的功能版本：owner 侧待确认归属请求列表（#321）、身份读面的 owner 投影与只读批量解析（#377）、项目级 `claim_identity` 与 owner 代领（#378）。**有 schema 增量**：flow.db 新增迁移 **060**（`projects.claim_identity` 与 `task_claims.on_behalf_uid` 两列），latest 从 **059** 变为 **060**；runtime.db 无新迁移（latest 仍是 **035**），升级支持基线仍是 **043**（0.2.0）。不新增依赖、环境变量或 `config.yaml` 配置键。完整说明见 [releases/v0.5.1.md](releases/v0.5.1.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.5.0 = 059，0.5.1 = 060。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径。可在只读副本上用 `scripts/flow-db-migration-rehearsal.py` 演练。
3. **跑 flow 迁移（写侧）。** 060 给 `projects` 加 `claim_identity`（默认 `'agent'`）、给 `task_claims` 加 `on_behalf_uid`（默认空串）；只加列、不加索引、不带 CHECK，可重放、幂等：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   059 → 060 在同一命令里补齐；runtime.db **不用**跑（0.5.1 没有 runtime 迁移）。生产 `flow.db` 不跑 `MigrationRunner` 时，写侧进程启动的 `ensure_schema()` 会按同一份 DDL 自愈（`task_claims.on_behalf_uid` 在 `CREATE TABLE task_claims` 表尾与 `_RUNTIME_COLUMN_DDL` 双写，`projects.claim_identity` 也登记在 `_RUNTIME_COLUMN_DDL`，**改一处要改两处**）。存量行不回填：历史项目 `claim_identity='agent'`、历史 claim `on_behalf_uid=''`。升级窗口与真实 tag 复验见 [migration-baseline.md](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.5.1`。
5. **不需要新配置。** 无新增 `config.yaml` 键、无新增环境变量；`claim_identity` 是**项目设置**，走 `PATCH /v1/projects/{projectId}/task-settings`（maintainer · `project:update`，值只认 `agent` / `owner`，非法值 400），事件复用 `project.task_settings_changed`。
6. **新读面与新写入（升级前知会）：**
   - `GET /v1/owners/{ownerUid}/ownership-requests`（只读）：只有路径上的 owner 本人可读（否则 403 `owner_uid_mismatch` / `kind_not_human`）；`status` 缺省 `pending`，可 `pending` / `expired` / `decided` / `all`（非法值、未知参数、重复参数 400）；排序 `created_at DESC, request_id DESC`；投影带 `display_name`（查不到给空串），仍不含 claim token / `token_hash`。
   - `GET /v1/identities/{uid}` 与新增只读 `POST /v1/identities/resolve`：都带 `owner_uid` 与 `owner_display_name`（仅 active 归属的 agent 有值，其余空串）；批量解析请求体只认 `{"uids": [...]}`（1..200 项、去重保留首次顺序、非法 400），响应与去重顺序逐项对齐；两条路由只读、不建身份库、不回退 legacy `agent_keys.owner_uid`。
   - `PATCH /v1/projects/{projectId}/task-settings` 接受 `claim_identity`；`Claim` / `TaskExecutionClaim` 投影 `on_behalf_uid`。
7. **行为变化：** 通用身份读面（`GET /v1/identities/{uid}` / `POST /v1/identities/resolve`）向所有**已登录**调用者返回 `owner_uid` / `owner_display_name`；专用归属读面（`GET /v1/agents/{agentUid}/ownership`、`GET /v1/owners/{ownerUid}/agents`）、grant 与申请明细仍 owner-only；D2 明确决策（owner 是责任关系不是隐私关系）。`claim_identity` 默认 `agent`，不改存量 Task 的 `assignee`，也不改已有 active claim 的 `uid` / `on_behalf_uid` / `fence`。切到 `owner` 后，`flow_tasks.assignee` 与 `issues.first_owner_uid` 写 owner uid、`claim.uid` 仍是智能体凭据 uid（租约 / fence / `start_run` gate 3 都按它判），同一 owner 下任意 active 绑定的智能体可代领 / 代完成；`owner -> agent` 后已写为 owner 的 Task 需 maintainer 改派或先把项目切回 `owner`。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.5.1；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.16 升级到 0.5.2

0.5.2 是 0.5.1 之上的读面效率与回复正确性版本：Issue 任务计数批量读面（#384）、人类飞书回合同 chat `send_message` 成功后的重复 final 提交抑制（#358）、审批卡 UX（#371）、可写身份昵称 `identities.nickname` + `PATCH /v1/identities/{uid}`（#386）、Post-loop 引用核验区分空轨迹/不可得轨迹并新增 commit SHA 核验（#366）。**没有 flow 迁移**：flow latest 仍是 **060**；runtime latest 仍是 **035**；升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖。完整说明见 [releases/v0.5.2.md](releases/v0.5.2.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.5.1 = 060，0.5.2 = 060（无新 flow / runtime 迁移）。
2. **备份照旧。** 换包前备份 `flow.db`、`runtime.db` 与身份账本；没有回滚迁移，备份是回滚路径。
3. **不需要跑迁移。** flow.db 与 runtime.db 都没有新迁移（latest 仍是 060 / 035）。身份账本新增列 `identities.nickname` 由**写侧** `identity_store._ensure_schema()` 幂等自愈（含并发 `duplicate column name` 兜底）：只读路由不建库、不 ALTER，老库缺列时读回空串；**不占 flow 迁移号**，升级无需手工迁移 identity DB 编号。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.5.2`。
5. **不需要新配置。** 无新增 `config.yaml` 键、无新增环境变量、无新增 Python 依赖。
6. **新 API 面（升级前知会）：**
   - `GET /v1/projects/{projectId}/issue-task-counts`（只读）：`issueIds` 必填、逗号分隔、原始项最多 200、不得有空项、重复去重保留首次顺序（缺参 / 空值 / 空项 / 超限 / 未知或重复 query 参数 400）；响应 `{"items": [...], "missing_ids": [...]}` 按去重后请求顺序且两集合不交；`task_done` 复用 `phase_graph.TASK_COMPLETE_STATES`；可见但无任务的 Issue 给零计数；不可见 / 不存在 / 别的项目统一进 `missing_ids`（不区分、不泄露存在性）；权限同项目读（`issue:read`），只读、无 N+1、无新迁移。
   - `PATCH /v1/identities/{uid}`（本人或 active owner）：请求体只认 `{"nickname": "<str>"}`（trim 后 ≤80 字符、不得含控制字符 / 换行、不得等于目标 uid；空串 = 清除，展示回落 `display_name`）；非本人且非该 agent 的 active owner ⇒ 403；目标不存在 ⇒ 404 `identity_not_found`（不创建身份）。
   - `GET /v1/identities/{uid}` 与 `POST /v1/identities/resolve` 的投影新增 `nickname`；`display_name` 仍是 IdP / enrollment 真源，不被本字段改写。
   - Post-loop 引用核验：`RunOutcome.tool_call_records` 把本轮调用轨迹带回普通回合；带目录分量的 path 引用 0 命中即判 MISSING（即便轨迹不可得）；新增 `KIND_COMMIT`（7–40 位十六进制、需同时含数字与 a–f 字母）用 `git cat-file -e` 验证，仓库不明确或缺失时保持不可判定而不是判缺失。
7. **行为变化：** 人类飞书回合里 `send_message` 成功发到**当前 chat** 后，同一 chat 的 final 文本在该回合被抑制（结果记 `final_text_suppressed=True`，正文仍在结果里）；发到别的 chat、发送失败、判据异常或异常出口仍照常投递；牧笛回合语义不变（`suppress_reply` / `declare_closure` 不动）。普通回合的 post-loop 引用核验只落 critical 审计 + 一条 warning，**不改写已生成的回复**（保持既有口径）。owner 归属可见性（D2）等 0.5.1 边界不变。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.5.2；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.17 升级到 0.5.3

0.5.3 是 0.5.2 之上的标题编辑与 owner 代理版本：Task / Phase 标题可就地编辑并带乐观锁（`PATCH /v1/tasks/{taskId}` / `PATCH /v1/phases/{phaseId}`，#401）、`owner:delegate` 默认授权开关与 `PUT /v1/agents/{agentUid}/ownership/default-authorization`（#395）、人类所有者以绑定智能体身份行动（`X-Shepherd-Acting-As: agent:<uid>`，#393）、内置 `story` / `story flow` 工具的 `acting_as=owner`（#398）、身份读面新增 `owner_nickname`（#397）。**有 schema 增量**：flow.db 新增迁移 **061**（`flow_phases.revision`，默认 1），latest 从 **060** 变为 **061**；runtime.db 无新迁移（latest 仍是 **035**），升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖。完整说明见 [releases/v0.5.3.md](releases/v0.5.3.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.5.2 = 060，0.5.3 = 061。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径。可在只读副本上用 `scripts/flow-db-migration-rehearsal.py` 演练。
3. **跑 flow 迁移（写侧）。** 061 给 `flow_phases` 加 `revision`（`INTEGER NOT NULL DEFAULT 1`，Phase 标题编辑的乐观锁版本号）；只加一列、不加索引、不带 CHECK、不回填，可重放、幂等：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   060 → 061 在同一命令里补齐；runtime.db **不用**跑（0.5.3 没有 runtime 迁移）。生产 `flow.db` 不跑 `MigrationRunner` 时，写侧进程启动的 `ensure_schema()` 会按 `flow/db.py::_RUNTIME_COLUMN_DDL` 自愈（与 `flow_tasks.revision` 同构，**改一处要改两处**）。存量阶段不回填：默认 **1** 即正确起点（与 `flow_tasks.revision` 的 0 各自不动），首次成功编辑后为 2；老库缺列时读面按 1 兜底。升级窗口与真实 tag 复验见 [migration-baseline.md](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.5.3`。
5. **不需要新配置。** 无新增 `config.yaml` 键、无新增环境变量、无新增 Python 依赖。
6. **新 API 面与新参数（升级前知会）：**
   - `PATCH /v1/tasks/{taskId}`（改标题）：body 白名单只认 `title`（未知字段 400 `unknown_body_field`；缺 ⇒ `title_required`；显式 `null` ⇒ `null_not_allowed`；trim 后须 1–200 字符，否则 `title_too_long`）；`Idempotency-Key` 与 `If-Match` **都必填**；`If-Match` 不合约 ⇒ 409 `version_conflict`（`details.current_revision`）；同值 ⇒ 200 `changed=false`（不涨版本、不写事件）；有变化 ⇒ `revision+1` + `task.updated`；响应带 `ETag`（`"rev=N"`）。权限：`task:update_status`（maintainer）或 `task:update_own`（developer 档，条件 = 该 Task 当前 assignee / Issue 经办人 / 持有该 Issue 下活跃 claim 的 holder），不过 ⇒ 403 `forbidden_role`。`taskId` 收内部 id 或 `task_key`；不存在 ⇒ 404 `task_not_found`。
   - `PATCH /v1/phases/{phaseId}`（改阶段标题）：与 Task 同一传输口径与 body 校验；权限复用 `issue:update`（developer 并集 Issue 创建者，与 `PATCH /v1/issues/{issueId}` 逐字同判）；`If-Match` 判 061 的 `flow_phases.revision`；不存在 / 所属 Issue 不可见 ⇒ 404 `flow_phase_not_found`。`IssueDetail.phases[].revision` 已投影（老库缺列读 1）。
   - `PUT /v1/agents/{agentUid}/ownership/default-authorization`（当前 owner 本人 · 人类凭据）：body 严格白名单只认必填布尔 `enabled`（缺 ⇒ 400 `enabled_required`、非布尔含 `0`/`1` ⇒ 400 `enabled_not_bool`、多字段 ⇒ 400 `unknown_body_field`）；`true` 只加一行 `(owner:delegate, owner)`、`false` **只**删这一行，其余授权原样保留；状态已是目标值 ⇒ 200 幂等（`revision` 不涨、不写事件）；无 active 绑定 ⇒ 404 `agent_not_bound`；非人类 ⇒ 403 `kind_not_human`、非本人 ⇒ 403 `not_owner`、超 owner 天花板 ⇒ 403 `grant_exceeds_owner`。`OwnershipBinding` 投影（`GET /v1/agents/{agentUid}/ownership` 与 PUT 响应同形状）新增 `default_authorization_enabled`。
   - `X-Shepherd-Acting-As` 认第三个取值 `agent:<uid>`（**仅人类凭据**）：生效身份切成该智能体（授权 / 项目角色 / 任务与 Issue 条件 / `assignee` / `creator` / `claim.uid` 都按它判），审计 `domain_events.actor_uid` 记真实人类、payload 另带 `effective_uid`。目标未知 / 非智能体 / 非调用者的 active 绑定 / 已撤销 ⇒ 一律 403 `not_owner`（不区分，避免探测）；非人类凭据用它 ⇒ 400 `acting_as_not_supported`；形状不合约 ⇒ 400 `invalid_acting_as`。
   - 身份读面（`GET /v1/identities/{uid}`、`POST /v1/identities/resolve`）新增 `owner_nickname`（恒存在，含 `exists:false` 最小投影；仅 active 归属的 agent 有值，其余空串）；`owner_display_name` 语义不变。
   - 内置工具 `story` / `story flow` 新增 `acting_as`（`self` | `owner`，默认 `self`）：`owner` 时走 owner 身份并把 `on_behalf=owner` 写进审计；所有权门仍在前（非 owner 即便声明 `acting_as=owner` 也被拒）；调用者 profile 解析不了 ⇒ fail closed（不静默回落 `self`）。
7. **行为变化：** `owner:delegate` 打开后只回答「`acting_as=owner` 时授权够不够」—— 身份仍要每次请求显式声明 `X-Shepherd-Acting-As: owner`；永不授予的动作照拒，项目角色与 owner 天花板照旧逐条判；`acting_as=self` 行为不变。人类用 `agent:<uid>` 时人类专属动作（ownership / grant 管理、owner-tier 审批）仍按生效智能体被拒（要用 `self`）；`claim_identity` 语义不变（`task_claims.uid` 写生效智能体，`owner` 模式下 `assignee` / `first_owner` / `on_behalf_uid` 仍写 owner）。标题改成同值 = 200 `changed=false`（不涨版本、不写事件）。0.5.2 的边界不变。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.5.3；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.18 升级到 0.5.4

0.5.4 是 0.5.3 之上的 Issue 状态责任身份版本：Issue 状态迁移改由**责任身份**判定（全局规则，无项目开关）—— `start` / `resolve` 要求 `developer` 是当前经办人或活跃 Task claim 持有者，`review` / `qa` 要求是当前 `reviewer_uid` / `qa_uid`，`confirm` 要求是 `issues.owner`；项目 `maintainer` / `owner` 不受责任身份限制（#406、PR #409）。同时新增 `open -> resolved` 直接收口入口，以及独立 **`reopen`** 状态（`rework` / 确认打回 / `append_task` 自动重开统一落 `reopen`）。**无 schema 增量**：flow latest 仍 **061**，runtime latest 仍 **035**，升级支持基线仍 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖。完整说明见 [releases/v0.5.4.md](releases/v0.5.4.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.5.3 = 061，0.5.4 仍 = 061。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚只需换回 0.5.3 包）。
3. **没有迁移要跑。** flow.db 与 runtime.db 都无新迁移：0.5.4 不改表、不加列、不加索引 —— `reopen` 是 `issues.status` 的一个取值，该列无 CHECK（状态是数据不是 schema）；`MIN_SUPPORTED_SCHEMA` 仍 43，flow / runtime latest 仍 061 / 035。升级窗口与真实 tag 复验见 [migration-baseline.md](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.5.4`。
5. **不需要新配置。** 无新增 `config.yaml` 键、无新增环境变量、无新增 Python 依赖。
6. **新 API 面与新参数（升级前知会）：**
   - `POST /v1/issues/{issueId}/transitions` 的 `actionKey=resolve` 现在接受 `open` Issue（`open -> resolved`，以前 `invalid_transition`）；完成守卫不变（必需 Task 全 `resolved`、必需联调 Gate `pass`）。`open` 的 `available_actions` 现在列 `start` + `resolve`。
   - 词表新增 `reopen` 状态：该状态的 `available_actions` 只有 `start` / `resolve`（无 `confirm`）；`resolved` / `reviewed` / `accepted` 上 `reopen` 动作的目标状态改为 `reopen`。
   - 门禁判定（`POST /v1/issues/{issueId}/review` / `/qa`）回执与事件 payload 新增 `authz_action`（`issue:gate_decide` / `issue:review_own` / `issue:qa_own`）；`decided_by` 记实际下判人（`maintainer` / `owner` 旁路时不冒用槽位持有人）。
   - 完成确认（`actionKey=confirm`）回执与事件 payload 新增 `authz_action`（`issue:confirm_verifier` / `issue:confirm_owner` / `issue:confirm_maintainer`）与 `confirmed_by`；打回（`actionKey=reopen`）回执与 payload 新增 `authz_action`（`issue:reopen_reviewer` / `issue:reopen_qa` / `issue:reopen_maintainer`）与 `reopened_by`。
   - 授权面新增两个条件动作 `issue:review_own` / `issue:qa_own`（developer 档，条件 = 当前 `issues.reviewer_uid` / `issues.qa_uid`），进 `ACTION_MIN_ROLE` / `OWN_CONDITION_ACTIONS` / `SLOT_RESPONSIBILITY_ACTIONS` / `grant_policy`（`task:work` / `task:work:owner`）。
7. **行为变化：** `start` / `resolve` 不再能只凭 developer 角色做 —— developer 必须是当前 `issues.assignee` 或该 Issue 下活跃 Task claim 持有者；`review` / `qa` 的 developer 必须是当前 `reviewer_uid` / `qa_uid`（否则 403 `forbidden_role` / `not_reviewer` / `not_qa`）；`confirm` 先走原 Verifier / 人类 Issue owner 路径（逐字不变），仅当被「你不是这条确认链上的人」拒绝（`verifier_required` / `not_verifier` / `human_owner_required` / `human_confirmation_required`）时由责任身份分支兜底：项目 `maintainer` / `owner` 或 `developer` 且是 `issues.owner`，不伪造 `verifier_uid`，不放宽 `self_acceptance` / `owner_unknown`；`open` / `in_progress` / `reopen` 仍不能直接 done（`invalid_transition`）。`rework`（review / qa）、确认打回、`append_task` 自动重开的落点由 `in_progress` 改为 `reopen`：`reopen_count + 1`、旧快照门禁 `pass` 失效、`resolved_at_ms` 保留；`reopen` 可 `start` 回 `in_progress` 或 `resolve` 到 `resolved`，不能直接 `confirm`。`accepted -> reopen` 保持原 Verifier / 人类 owner 路径（不开放责任身份分支）。归档把 `reopen` 归未完成档；`story flow` 的 progress advance 也能从 `reopen` 起 Issue。比较的是生效身份（`acting_as` 生效后的 uid）；`refused` / `archive` 不在本次范围。0.5.3 的边界不变。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.5.4；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.19 升级到 0.6.0

0.6.0 是 0.5.4 之上的工作流配置与治理版本：Issue 的状态 / 角色 / 迁移策略从写死的规则变成**数据层全局目录**（#407、四个里程碑 M1a–M2），全局自定义 Issue 角色可按项目启用（#419）；同时带来项目级 claim 租约过期开关（#408）、受守卫的版本发布动作（#269）、Task 跨 Issue 移动（#411）、`task_key` 受审计改号（#326）、无活跃人类 owner 时的 break-glass 本地 CLI（#130）、cron 执行额度与人类批准续期（#120）、cron 跨归属登记审批（#173），以及过期 pending 邀请重复导入的修复（#427）。**有 schema 增量**：flow.db 新增迁移 **062–066**，latest 从 **061** 变为 **066**；runtime.db 新增迁移 **036**（#120），latest 从 **035** 变为 **036**；升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖。完整说明见 [releases/v0.6.0.md](releases/v0.6.0.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.5.4 = flow 061 / runtime 035，0.6.0 = flow **066** / runtime **036**。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚只需换回 0.5.4 包）。
3. **跑迁移（写侧）。** flow.db 五条迁移 + runtime.db 一条迁移，都只加不删、可重放、幂等：

   - **062**（flow.db）建 8 张 workflow 表（`workflow_statuses` / `workflow_roles` / `workflow_role_presets` / `workflow_policies` / `workflow_transitions` / `workflow_transition_roles` / `project_workflow_bindings` / `issue_roles`）与索引 `idx_wf_trans_from` / `idx_issue_roles_role` / `idx_pwb_policy`，加两列 `issues.workflow_policy_key TEXT NOT NULL DEFAULT 'default'` 与 `flow_tasks.role_key TEXT NOT NULL DEFAULT 'handler'`，seed 内置 7 状态 / 5 角色 / 只读默认策略 `default`（14 条迁移边），并回填存量行的策略 key、角色 key 与 `issue_roles`；**不改** `issues.status` 既有值。
   - **063**（flow.db，#408）只加一列 `projects.claim_lease_expiry TEXT NOT NULL DEFAULT 'off'`（项目级 claim 租约过期开关，无 CHECK / 无索引 / 无回填）。
   - **064**（flow.db，#269）给 `project_versions` 加四列 `released_by` / `release_forced_by` / `release_reason` / `release_snapshot_json`（`TEXT NOT NULL DEFAULT ''`；存量保持空串 = 尚未通过 release 动作发布）。
   - **065**（flow.db，#326）新增**瞬时**守卫表 `task_key_rekey_guard`（正常恒为空）并**重建**触发器 `trg_task_key_immutable`（只有该 Task 存在守卫行时才放行改号，直接 SQL 改 / 清空仍 abort）。
   - **066**（flow.db，#419）新增 `project_role_selections`（项目选择头行，`selection_mode IN ('all','selected')`）与 `project_role_selection_items`（`(project_id, role_key)` 主键）+ 索引 `idx_prsi_role`；无 seed、无回填（缺头行 = 未启用选择 = 全部自定义角色可用）。
   - **036**（runtime.db，#120）给 `cron_jobs` 加 `base_max_runs`（按 `max_runs` 回填）/ `stop_reason` / `exhaustion_notified_at`，新建 `cron_grants`（续期批准记录，`UNIQUE(job_id, request_id)`）+ 索引 `idx_cg_job` / `idx_cg_approval`。

   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/runtime.db", migrations_dir="/opt/shepherd-flow/src/shepherd/migrations-runtime").run_all()'
   ```

   061 → 066 在同一条命令里补齐；**runtime.db 也要应用 036** —— `runtime.db` 启动不跑 `MigrationRunner`，可让网关启动时 `cron/storage.py::ensure_schema()` 自愈补上（幂等建表 / 补列 / `base_max_runs` 回填），上面第二条命令是可审阅的等价入口。生产 `flow.db` 不跑 `MigrationRunner` 时，写侧进程启动的 `ensure_schema()` 会自愈同形（`flow/db.py::RUNTIME_REQUIRED_TABLES` / `_RUNTIME_COLUMN_DDL` 与迁移同构，一次性 seed / 回填由 `schema_flags` 的 `workflow_foundation_v1` 标记守住，守卫表与触发器重建由 `ensure_task_key_rekey_schema` 镜像）——**改一处要改两处**。升级窗口与真实 tag 复验见 [migration-baseline.md](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.6.0`。
5. **不需要新配置。** 无新增 `config.yaml` 键、无新增环境变量、无新增 Python 依赖；`workflow:manage` 沿用既有 `task:manage` 授权域、最低 `maintainer` 档，`version:manage` 沿用既有 `maintainer` 动作，`task:reassign` 被 Task 移动与 `task_key` 改号复用 —— 不新增权限档。
6. **新 API 面与新参数（升级前知会）：**
   - 读面：`GET /v1/workflow`（全局目录：状态 / 角色 / 预设 / 策略，各带 `builtin` 标记；任意已认证调用者；老库缺表回落内置 7 状态 / 5 角色 / 默认策略）；`GET /v1/issues/{issueId}/workflow`（生效策略、当前状态可用迁移、与 Issue 详情同一真源的 `available_actions`、Issue 角色分配；策略坏配置 ⇒ 409 `workflow_config_invalid`）；`GET` / `PUT /v1/projects/{projectId}/workflow-bindings`（绑定清单与 upsert，可见性同项目读）。
   - 10 条写路由：`POST /v1/workflow/statuses`、`PATCH` / `DELETE /v1/workflow/statuses/{key}`、`POST /v1/workflow/roles`、`PATCH` / `DELETE /v1/workflow/roles/{key}`、`POST /v1/workflow/policies`、`PATCH /v1/workflow/policies/{policyKey}`、`PUT /v1/workflow/role-presets/{businessLineKey}/{roleKey}`、`PUT /v1/projects/{projectId}/workflow-bindings`。统一要求 `Idempotency-Key` + `If-Match` + `reason`（缺头 ⇒ 400），统一判 `workflow:manage`（`maintainer` / `owner`，含持该角色的智能体；`developer` / `reporter` ⇒ 403），`If-Match` 过期 ⇒ 409 `version_conflict`，同值 ⇒ 200 `changed=false`（不涨 `revision`、不写事件），变更写 `workflow.*` 事件。
   - 状态生命周期：自定义状态 key 形态 `^[a-z][a-z0-9_]{1,39}$`、`category` 只认 `todo` / `in_progress`（不开放自定义终态），内置 key 不可重建、内置状态只可改 `label`；删状态必须带 `migrate_to`，同事务迁移存量 Issue 并从策略里剪掉该状态。角色生命周期：自定义角色可带 `business_line_key`，删角色要 `unassign` 或 `migrate` + `migrate_to_role`。策略：自定义策略整表替换迁移表，内置 `default` 只读。绑定优先级 exact×exact > exact×`*` > `*`×exact > `*`×`*` > 内置默认；Issue 创建时解析并**落库** `workflow_policy_key`，绑定变更不追溯已有 Issue。
   - `POST /v1/issues` 接受显式 `roles` 并返回生效角色映射；迁移回执新增 `transition_key`（自定义 `effect=normal` 迁移的可寻址 key），`actionKey` 接受自定义迁移 key；Task 读面（`IssueDetail.tasks` / `AppendedTask` / `task.appended` payload / `GET /v1/tasks/{taskId}/execution`）新增 `role_key`。
   - **项目角色选择（#419 · 066）**：`GET /v1/projects/{projectId}/workflow-roles`（项目读可见性：非成员或不存在 ⇒ 404 `project_not_found`；返回 `selection`、`roles` 的 `selected` / `available` / `reason` 与 `unavailable_references`）与 `PUT /v1/projects/{projectId}/workflow-roles/selection`（`workflow:manage`，`reason` + `Idempotency-Key` + `If-Match`，首次写入 `rev=0`，过期 ⇒ 409 `version_conflict`，同值 ⇒ 200 `changed=false`，事件 `workflow.project_role_selection_changed`）。内置角色不可选（400 `invalid_workflow_config` / `reason=builtin_role_not_selectable`）；删除仍被 `issue_roles` 引用的自定义角色 ⇒ 409 `role_in_use`（带 `details.in_use`）；全局 `GET /v1/workflow` 仍返回完整目录。生效迁移角色 = 策略 `allowed_roles` ∩ 项目可用角色 ∩ 业务线适用范围；空交集且 `allow_any_developer=false` ⇒ `forbidden_role`（`details.reason=allowed_roles_unavailable`）；项目外角色被显式引用 ⇒ 409 `role_not_selected_in_project`。
   - **版本发布（#269 · 064）**：`POST /v1/projects/{projectId}/versions/{versionId}/release`（`version:manage`）——目标 Issue 全部 `done` 且无未解决完成门禁，否则 409 `version_release_blocked`（`details.blocker_codes` / `details.blockers`）；`force=true` 必须带非空 `reason`（400 `release_reason_required`），记录 `release_forced_by` / `release_reason`；写 `released_at_ms` / `released_by` / 发布快照 / 审计事件 `version.released`，**不改 `state`**，已发布再调 ⇒ 200 `changed=false`（保留首次时间与操作者）。`PATCH /v1/projects/{projectId}/versions/{versionId}` 不再接受 `released_at_ms`（400 `released_at_field_forbidden`）。
   - **Task 跨 Issue 移动（#411）**：`POST /v1/tasks/{taskId}/move`（`task:reassign`，仅同项目）——跨项目 409 `cross_project_move_unsupported`；终态目标 409 `issue_terminal`，`resolved` / `reviewed` / `accepted` 目标同事务重开为 `reopen`；有活跃 claim / 交付记录 / 会产生跨 Issue 依赖时拒绝（`task_has_active_claim` / `task_has_delivery` / `task_has_dependencies`，`drop_dependencies=true` 只丢跨 Issue 边）；`Idempotency-Key` 必填、`If-Match` 可选，同值 200 `changed=false`；事件 `task.moved`。
   - **`task_key` 受审计改号（#326 · 065）**：`POST /v1/tasks/{taskId}/task-key`（`task:reassign`；`reason`（≤500 字符）+ `Idempotency-Key` + `If-Match` 必填；同值 200 `changed=false`）——新 key 按项目编号规则校验（无效 / 空 / 非规范零填充 ⇒ 400 `task_key_invalid`），撞号 ⇒ 409 `task_key_conflict`（含 `conflicts`）；`NULL → value` 允许、清空为 `NULL` 不允许；改号后旧 key 不再解析到该 Task。
   - doctor 新增 **F5 工作流配置**：只读盘点，坏行（坏策略 / 悬空绑定 / 悬空预设角色 / 悬空 `issue_roles` 角色 / 自建终态）⇒ `WARN` 点名 + 一条修法；库或表不存在 ⇒ `OK`（内置默认），永不 `FAIL`。
   - CLI：`shepherd cron renew|revoke|grants`（人为批准方，`cli:<user>`；智能体直调被 `SelfGuard` 拦）；`shepherd project owner claim <project> --to <active human uid> --reason <text>`（本地证明 `platform-admin`，仅项目无活跃人类 owner 时可用）。
7. **行为变化：**
   - 默认安装与 0.5.4 逐项一致（seed 的 `default` 策略等于 0.5.4 的矩阵，迁移不改任何 `issues.status` 值）。变的是矩阵现在是数据：自定义策略可加迁移（`effect=normal` 到自定义状态）、把某条迁移授予另一个角色（`allowed_roles`）、或向任意 developer 开放（`allow_any_developer=1`）——但完成守卫、Review / QA 门禁、独立性、自审自验仍在每条迁移之前跑，项目 `maintainer` / `owner` 的旁路永久且不可配置，`reopen_accepted` 仍是固定 Verifier / 人类 Issue owner 路径。坏配置改为 fail closed：读面 409 `workflow_config_invalid`、Issue 详情 `available_actions` 为空（不回落更宽松的默认）。Task 状态机、`task:update_status` 与 Task 经办人路径未改；0.6.0 不开放 Task 状态策略。0.5.4 的边界不变。
   - **⚠️ claim 租约过期策略（#408 · 063）：** 存量项目升级后 `claim_lease_expiry='off'`（默认）。`off` 下 `task_claims.lease_expires_at_ms` **不再**是隐式过期依据 —— 一条 `state='active'` 的 claim 在显式释放（持有者 `DELETE /v1/claims/{claimId}` = `release_claim`，或运维 `revoke_claims`）之前一直有效；`claim` / `reassign` / `decline` 遇到它仍 409 `already_claimed`；读面 `effective_state` 恒等于 `state`、`lease_expired` 恒为 `false`；过租 claim 的持有者仍能续租与写自己的 run（不再 409 `lease_expired`）。要保留 0.6.0 之前的懒清理行为（过租 active 行被下一个无关命令落 `expired` 并解锁任务），需 maintainer 显式 `PATCH /v1/projects/{projectId}/task-settings` 写 `claim_lease_expiry: "lazy"`。切换不改写存量 active 行。细节见 [api-and-state-integrity.md](design/api-and-state-integrity.md) §6.5。
   - **⚠️ 版本发布事实只能走受守卫动作（#269 · 064）：** `PATCH .../versions/{versionId}` 传 `released_at_ms` ⇒ 400 `released_at_field_forbidden`；发布必须 `POST .../release`（守卫：目标 Issue 全 `done` + 无未解决完成门禁；`force` 必须带 `reason`）；`archived` 版本不能发布（409 `version_archived`）；发布不改 `state`。
   - **⚠️ `task_key` 只能经受审计通道改号（#326 · 065）：** 直接 SQL 改 `task_key`（改值或清空）仍被 `trg_task_key_immutable` abort；改号走 `POST /v1/tasks/{taskId}/task-key`（maintainer + `reason` + `If-Match`），改后旧 key 不再解析到该 Task。
   - **⚠️ 项目角色选择是过滤不是授权（#419 · 066）：** 项目显式设置选择后，未被选中的全局自定义角色在该项目不可用（生效迁移角色取交集，空交集 ⇒ `forbidden_role` / `details.reason=allowed_roles_unavailable`）；未选择角色的预设不再自动带入；显式 Issue `roles` / Task `role_key` 必须在可用集合内（409 `role_not_selected_in_project`）。缺头行的项目行为不变。
   - **⚠️ cron 额度与跨归属登记（#120 · runtime 036 / #173）：** 智能体 `update` 只能下调 `max_runs`；追加次数（`extend`）或改持久排班（`persistent`）需人类批准（`cron.renew` 审批卡或 `shepherd cron renew`）；定时任务唤起的运行不能自续期；`cron list` / `cron show` 新增 `runs_remaining` / `estimated_exhaustion_at` / `stop_reason`（`max_runs_exhausted` / `grant_revoked`），耗尽前提醒 owner 一次、耗尽后任务 `disabled` 并告知原因；`cron` 工具 `create` 传 `owner`（异于调用者）须经人类审批（`cron.create.cross_owner`，不能自批），`owner` 用在其他动作 ⇒ 拒绝。
   - **⚠️ 无活跃人类 owner 时的 break-glass（#130）：** 仅本地 CLI `shepherd project owner claim <project> --to <active human uid> --reason <text>`，操作者须在进程内被证明为 `platform-admin`（`profile.yaml` + cgroup 单元证明）；项目仍有活跃人类 owner ⇒ 409 `active_human_owner_exists`；无 HTTP 端点、无迁移、不新增权限档。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.6.0；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.20 升级到 0.6.1

0.6.1 是 0.6.0 的补丁版本：修复自定义工作流策略可从终态 `done` 出发、`normal_transition` 缺少终态守卫的漏洞（#436）；新增批量 `task_key` backfill CLI（#312，复用 065 守卫表与审计事件，只补 `task_key IS NULL` 行，单事务、防撞号、支持 `--dry-run`）。**无 schema 增量**：flow latest 仍 **066**，runtime latest 仍 **036**，升级支持基线仍 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖。完整说明见 [releases/v0.6.1.md](releases/v0.6.1.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.6.0 与 0.6.1 都是 flow **066** / runtime **036**。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚只需换回 0.6.0 包）。
3. **不用跑新迁移。** 0.6.1 没有新增迁移文件、不改 `schema_baseline` 常量；已升级到 0.6.0 的库无需改表。
4. **升级前检查存量终态出边。** 0.6.0 期间手工建过的 `from_status='done'` 迁移边**不会自动清理**，doctor F5 会 `WARN` 点名；先查出：

   ```bash
   sqlite3 "$SHEPHERD_HOME/data/flow.db" "SELECT policy_key, transition_key, from_status, to_status, effect FROM workflow_transitions WHERE from_status = 'done';"
   ```

   修法：`PATCH /v1/workflow/policies/{policyKey}` 整表重保存该策略（去掉终态出边），或直接删掉那几行后跑 `scripts/install.sh doctor` 复查。
5. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.6.1`。
6. **不需要新配置。** 无新增 `config.yaml` 键、无新增环境变量、无新增 Python 依赖；权限口径不变。
7. **行为变化：** 终态 `done` 不再是任何自定义迁移边的 `from_status`：写侧保存 ⇒ 400 `invalid_workflow_config` / `reason=terminal_from_status`，存量坏边读侧 fail closed（409 `workflow_config_invalid`），`normal_transition` 对 `done` Issue 返回 409 `already_terminal`。默认策略与正常迁移不受影响。`task_key` 批量补号是新增 CLI：`shepherd project backfill-task-keys <project> --from N [--dry-run] [--as uid]`（`task:reassign`，只补 NULL 行，整批单事务，撞号 409 且零写入）。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.6.1；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.21 升级到 0.7.0

0.7.0 是 0.6.1 之上的事件自动化 + 状态纠错版本：项目级事件自动化（#432，M0–M4）—— 规则落库（迁移 067，4 张表）、配置 API 与触发事件目录（6 端点 + dry-run）、单一单活 runner（`deployment.automation.*` 内嵌网关线程 与 `shepherd automation run` 共用一把 lease）、六个 v1 动作（`set_target_version` / `assign` / `transition` / `append_task` / `notify` / `archive`）、`shepherd automation` CLI、doctor **F6** 与只读运维盘点；管理员状态纠错（#434 M5）—— `POST /v1/issues/{issueId}/status-corrections` 是唯一的管理员越权通道（`issue:correct_status`，最低 `maintainer`，任意合法目标状态、只追加审计事件、不改 gate results）。**有 schema 增量**：flow.db 新增迁移 **067**（`067_automation_foundation.sql`，仅加 4 张表 + 2 索引，无 seed、无回填、不 ALTER 既有表），latest 从 **066** 变为 **067**；runtime.db 无新迁移（latest 仍是 **036**），升级支持基线仍是 **043**（0.2.0）。新增 **4 个** `config.yaml` 键（`deployment.automation.enabled` / `.mode` / `.poll_interval` / `.batch_size`，默认 `true` / `embedded` / `2.0` / `100`）；不新增环境变量或 Python 依赖。完整说明见 [releases/v0.7.0.md](releases/v0.7.0.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.6.1 = 066，0.7.0 = 067。0.7.0 的 M1–M5 均不占迁移号（只有 M0 的 067）。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚只需换回 0.6.1 包）。
3. **跑 flow 迁移（写侧）。** 067 只建 4 张事件自动化表 —— `automation_rules`（规则：JSON 触发 / 条件 / 动作 + `rule_revision`、`start_after_event_id`、`disabled_reason`、`consecutive_failures`、`deleted_at_ms`）、`automation_runs`（只追加的终态 run 日志，`UNIQUE(rule_id, event_id)`，**不挂外键**）、`automation_runner_state`（游标 `runner_name` 主键）与 `automation_runner_lease`（单活租约，租约名固定 `automation`）—— 加索引 `idx_automation_rules_project` / `idx_automation_runs_project`；**无 seed、无回填、不 ALTER 任何既有表**（空表 = 没有规则 = 0.6 行为零变化），只加不删、可重放、幂等：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   066 → 067 在同一命令里补齐；runtime.db **不用**跑（0.7.0 没有 runtime 迁移）。生产 `flow.db` 不跑 `MigrationRunner` 时，写侧进程启动的 `ensure_schema()` 会自愈同形（`flow/db.py::RUNTIME_REQUIRED_TABLES` / `_ensure_state_integrity_schema` 与迁移逐字同构）——**改一处要改两处**。升级窗口与真实 tag 复验见 [migration-baseline.md](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.7.0`。
5. **4 个新配置键（都有可用默认值，无需必改）：**
   - `deployment.automation.enabled`（bool，默认 `true`）：网关内嵌事件自动化 runner 开关；不想让网关起内嵌线程就显式 `false`。
   - `deployment.automation.mode`（str，默认 `embedded`）：`embedded` = 网关进程内守护线程；`standalone` = 网关不起内嵌线程，由 `shepherd automation run` 常驻进程跑。两种模式共用同一把 `automation` lease，不会双跑。
   - `deployment.automation.poll_interval`（float，默认 `2.0`，合法 ≥ 0.2）：runner 轮询间隔秒。
   - `deployment.automation.batch_size`（int，默认 `100`，合法 ≥ 1）：每轮最多消费的事件数。
   四个键都在网关启动期由 `flow/automation_runner.py::start_automation_runner` 读取（改了要重启网关）；类型 / 越界 / 未知键由 doctor F6 与 `shepherd automation status` 点名。
6. **新 API 面 / 新 CLI / 新 doctor 检查（升级前知会）：**
   - 规则配置（`workflow:manage`，最低 `maintainer` / `owner`，含持该角色的智能体；写侧统一要求 `Idempotency-Key` + `If-Match`，缺头 ⇒ 400，过期 ⇒ 409 `version_conflict`，同值 ⇒ 200 `changed=false` 不涨 `revision` 不写事件）：`GET` / `POST /v1/projects/{projectId}/automation-rules`、`GET` / `PATCH` / `DELETE /v1/projects/{projectId}/automation-rules/{ruleId}`（DELETE 为软删，不动 `automation_runs`）、`GET /v1/automation/event-types`（触发事件目录，与校验器同一真源，任意已认证调用者）、`GET /v1/projects/{projectId}/automation-rules/{ruleId}/dry-run`（`event_id` / `limit`，只读推演，不写 run、不动游标）。校验失败 ⇒ 400 `automation_rule_invalid`（`details.reason` / `details.field`）且零写入；未知 / 软删 / 别项目规则 ⇒ 404 `automation_rule_not_found`（不区分）。无 067 的老库读面退化为空列表 / 404 而不是 500。
   - 状态纠错：`POST /v1/issues/{issueId}/status-corrections`，新授权动作 `issue:correct_status`（`ACTION_MIN_ROLE = maintainer`，授权域沿用 `task:manage`，owner 也允许；`developer` / `reporter` ⇒ 403；自动化凭据无该白名单项 ⇒ `403 automation_principal_denied`）。必填 `reason`（缺 ⇒ 400 `reason_required`），`target_status` 必须在项目生效状态目录里（内置 7 个状态，不含 `archived`，+ 未软删自定义状态；否则 400 `invalid_status` 带 `allowed`）；同状态 ⇒ 200 `changed=false` 零写入；`If-Match` 过期 ⇒ 409 `version_conflict`。
   - CLI：`shepherd automation list|show|create|update|enable|disable|delete|dry-run|run|run-once|status`（配置写走 `flow.commands`，权限 / 校验 / 审计 / revision 与 API 同一套；每个子命令都接受 `--db`）。
   - doctor：`scripts/install.sh doctor` 在 F5 之后新增 **F6 事件自动化**（只读盘点 `flow.db` 与 `deployment.automation.*`；`state` ∈ `absent`（无库 / 无 067 四表 = 未启用，OK）/ `ok` / `warn` / `unavailable`；WARN 不阻断主路径、退出码仍 0；坏规则 JSON、悬空 0.6 引用、连续失败自动停用、60 秒内限流 run、游标未初始化 / 落后 / 过久未 tick、过期 lease、半建表、配置越界或未知键等逐条点名）。`shepherd automation status` 复用同一盘点（规则总数 / 启用 / 自动停用、游标落后、生效运行模式、`inventory{state, problems, counts}`）。doctor 与 status **只报告不修**，修复走 `shepherd automation show|update|delete` 与配置键。
   - 契约：`docs/contracts/api-v1.yaml` 增加 6 条规则配置操作、dry-run、状态纠错路由、`AutomationRuleDryRun` / `IssueStatusCorrection` 以及错误码 `automation_rule_invalid` / `automation_rule_not_found` / `automation_reference_conflict` / `invalid_status`；`info.version` 为 `0.7.0`。
7. **行为变化：**
   - 没配规则时什么都不触发（空表 = 0.6 行为零变化）；一旦有规则，网关下次启动后内嵌 runner 开始走游标，新建 / 改过的规则只看自己 `start_after_event_id` 之后的事件（不回放历史）。运行期口径：每条规则每个事件一个事务（动作与 `succeeded` run 同提交，失败整条回滚并在事务外记一条 `failed` run）；`actor_uid` 以 `automation:` 开头的事件被跳过（防环）；限流 60/min per rule、300/min per project（记 `failed` 但不算失败）；连续 5 次失败自动停用规则（`disabled_reason=too_many_failures`）；v1 不重试。
   - 删除 0.6 的自定义状态 / 角色时，若被未软删的规则引用（条件 `issue.status` / `issue.status ne` / `issue.roles.<key>` / `transition.to_status` / `append_task.role_key`）⇒ `409 automation_reference_conflict`（`details.rule_ids`）且零写入；`migrate_to` / `mode=migrate` 不能绕过，软删的规则不挡清理，无 067 的老库行为同 0.7.0 之前。
   - 状态纠错是**新增的管理员通道**，不改任何既有迁移语义：`transitions/reopen` 对 `done` 仍返回 409 `already_terminal`。纠错为一次守卫 UPDATE（`AND status = <old>` + revision 锁），同时 `reopen_count + 1`（交付快照 `cycle:N → cycle:N+1`，旧 gate 判定不带入新状态）、`revision + 1`；离开 `archived` 时清 `archived_at`，`archived_from_status` / `archive_reason` / `archived_by` 留作审计。**不动** `issue_gate_results`（不伪造 pass / rework）、`reviewer_uid` / `qa_uid` / `verifier_uid`、`resolved_at_ms` / `verified_at_ms`、Task、Flow 绑定与版本；回到 `resolved` 后 Review → QA → confirm 照常在新快照上跑。审计为一条只追加的 `domain_events` 行 `issue.status_corrected`（`before_rev` / `after_rev` + `from_status` / `to_status` / `reason` / `evidence_ref` / `corrected_by` / `authz_action` / `snapshot_before` / `snapshot_after` / `correction: true`）加一条同源应用日志（`shepherd.flow.lifecycle_actions`, `issue.status_corrected {json}`）。
   - 无新迁移（flow latest 仍 067，runtime 仍 036）；无新权限档（`issue:correct_status` 沿用 `task:manage` 授权域、按 `maintainer` 下限裁；自动化为独立 principal `automation:<rule_id>`，不是项目成员、不继承 `workflow_roles` / `issue_roles`、不能冒充人类或 owner）。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.7.0；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.22 升级到 0.7.1

0.7.1 是 0.7.0 之上的自定义字段 + 身份属性版本：自定义字段 v3（#260，M1–M5）—— 全局定义目录 + 项目显式选择、11 种值类型、类型化索引、值 / 读模型 / 历史 API、`required_at` 在 `create` / `start` / `resolve` / `confirm` 四个 effect 点守卫、selection-aware 自动化投影与引用校验、`set_custom_field` 动作、列表过滤 / 排序 / cursor scope；身份属性（#442 Stage 2 定稿 + M6）—— 全局 identity 属性、`public|project|managers` 可见性、按 principal 推导 `source`（`idp-sync > manual > api`）、只限进程内 CLI 的管理员 override 与审计、`identity.attribute_changed` 事件、`GET /v1/identities/{uid}` 与 `resolve` 的 `attributes` 投影。**有 schema 增量**：flow.db 新增迁移 **068**（`068_custom_fields.sql`，五张表 `field_defs` / `project_field_selections` / `project_field_selection_items` / `field_values` / `field_events` + 索引 + append-only 触发器），并做一次性 legacy `project_field_defs` 按 key 的全局合并 + 项目选择回填（语义冲突 fail-closed，升级停止）；latest 从 **067** 变为 **068**；runtime.db 无新迁移（latest 仍是 **036**），升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖。完整说明见 [releases/v0.7.1.md](releases/v0.7.1.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.7.0 = 067，0.7.1 = 068。0.7.1 的 M2–M6 均不占迁移号（只有 M1 的 068）；#442 identity attributes 不新增 069。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚只需换回 0.7.0 包）。
3. **跑 flow 迁移（写侧）。** 068 建五张表：`field_defs`（全局定义目录，无 `project_id`；活跃 key 全局唯一索引 `idx_field_defs_key_active`、活跃 label 大小写不敏感唯一索引 `idx_field_defs_label_active`）、`project_field_selections`（项目选择头行，默认 `selection_mode='selected'` 显式 opt-in）、`project_field_selection_items`、`field_values`（`value_json` + `value_num` / `value_text` 类型化索引列 + `source` + `revision`）与 `field_events`（append-only 触发器拒 UPDATE / DELETE，不挂外键）—— 加索引与触发器，并把 legacy `project_field_defs` 同 key 同语义的行合并为一个全局定义、为有旧行的项目写 `selected` 选择头行与明细；**无 seed、不 ALTER 既有表**。同 key 语义冲突会让迁移中止（不自动改名、不丢行），升级前先清理冲突的 `project_field_defs`：
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   067 → 068 在同一命令里补齐；runtime.db **不用**跑（0.7.1 没有 runtime 迁移）。生产 `flow.db` 不跑 `MigrationRunner` 时，写侧进程启动的 `ensure_schema()` 会自愈同形（含 `schema_flags.custom_fields_v1` 守住的一次性 legacy 合并；`flow/db.py` 与迁移逐字同构）。升级窗口与真实 tag 复验见 [migration-baseline.md](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.7.1`。
5. **无新配置键（无需改配置）：** `config.yaml` 与 `deployment.automation.*` 原样可用；无新环境变量 / 依赖。
6. **新 API 面 / 新 CLI（升级前知会）：**
   - 全局定义 / 选择：`GET` / `POST /v1/custom-fields`、`GET` / `PATCH /v1/custom-fields/{fieldId}`、`POST /v1/custom-fields/{fieldId}/archive`、`GET /v1/custom-fields/{fieldId}/usage`、`GET /v1/projects/{projectId}/fields`、`PUT /v1/projects/{projectId}/fields/selection`（`workflow:manage`，写侧要求 `reason` / `Idempotency-Key` / `If-Match`）。
   - 值：`GET` / `PATCH /v1/issues/{issueId}/fields`、`DELETE /v1/issues/{issueId}/fields/{key}`、`GET .../fields/{key}/history`，以及 `/tasks/{taskId}` 下同样四条。
   - 身份属性：`GET` / `PUT /v1/identities/{uid}/attributes`；`GET /v1/identities/{uid}` 与 `POST /v1/identities/resolve` 响应新增恒定键 `attributes`（最小投影也是 `{}`）。
   - CLI：`shepherd identity attribute set <uid> --key <key> (--value <json> | --clear) [--expected-revision N] --reason <text>`（唯一 override 入口，进程内证明 platform-admin）与 `shepherd identity app-scope set <app-uid> --scopes identity:attributes:sync[,identity:attributes:write]`（写 `app_profiles.scopes` + 审计事件）。
   - 契约：`docs/contracts/api-v1.yaml` 增加 13 条 path / 16 个操作（共 185 个操作）及新错误码（`invalid_custom_field_config` / `unknown_field` / `field_*` / `attribute_source_conflict` / `platform_admin_required` 等）；`info.version` 为 `0.7.1`。
7. **行为变化：**
   - **默认 opt-in**：没有选择头行的项目不启用任何字段（读面空、写 / 过滤 / 排序 `400 field_not_selected_in_project`）；新建全局字段不会自动出现在 `selected` 项目，`mode=all` 项目自动获得。legacy 合并会为有旧定义的项目写 `selected` 选择，原有字段继续可用。
   - **必填守卫**：`required_at` 只在 `create` / `start` / `resolve` / `confirm` 对已选字段校验，失败整笔回滚并返回 `400 field_required` + `details.missing_fields`；历史数据不追溯；管理员状态纠错不阻断。向 `mode=all` 项目引入 / 扩大必填字段需要 `acknowledge_all_projects: true`。
   - **可见性与侧信道**：`visibility=managers` 仅项目 `maintainer` / `owner` 可读，非管理者在所有读面（详情 / 列表 / 过滤 / 排序 / 投影）按不存在处理。
   - **自动化**：值事件 `issue.custom_field_changed` / `task.custom_field_changed` 可触发规则；`set_custom_field` 为第 7 个动作（`value: null` 清除，`source='automation'`）；规则引用未选 / 归档字段在运行期 fail-closed；全局归档被未软删规则引用时 `409 automation_reference_conflict`。
   - **身份属性**：`public` 任意已认证可读；`project` 需双方为共享项目 active 成员（项目角色与 `mode=all` 不参与）；`managers` 仅本人 / agent 的 active owner / 进程内 platform-admin（HTTP 无 admin 通道）。写 `source` 由 principal 推导（本人 / active owner → `manual`；app scope `identity:attributes:sync` → `idp-sync`、`identity:attributes:write` → `api`）；低源覆盖 / 清除一律 `409 attribute_source_conflict`（同值也拒）；HTTP `override: true` 一律 `403 platform_admin_required`。`identity.attribute_changed` 不进 trigger 目录。
   - 无新迁移 069；无新权限档（全局定义 / 选择沿用 `workflow:manage`，字段写按项目角色 + `editable_roles_json`，identity 写按 §9.3 的 principal × 关系矩阵）。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.7.1；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.23 升级到 0.7.2

0.7.2 是 0.7.1 之上的 Sprint + 读面补齐版本：项目级 **Sprint**（#264，时间承诺轴，与 Version 交付轴分开）—— `project_sprints` / `issue_sprints`（成员关系保留移除历史，`removed_at_ms`）、项目开关 `projects.sprint_mode`（`off` 默认，`off` 时 Sprint 写命令 `403 sprint_disabled`、读面不分叉）、`planned → active → closed` 显式 `start` / `close` 生命周期（同项目最多一个 active，`closed` 只读，关闭不是发布）、8 条路由（Sprint 列表 / 建 / 详情 / 改 / start / close 与 `PUT` / `DELETE /v1/issues/{issueId}/sprint`）、Issue 列表原生 `sprint_id` 过滤（带独立 cursor scope）、Issue 列表 / 详情的 `sprint_id` + `sprint` 投影、五条审计事件（`sprint.created` / `updated` / `started` / `closed`、`issue.sprint_changed`）进 automation trigger 目录、新权限 `sprint:read` / `sprint:manage` / `issue:set_sprint`。同版还有读面修复与新增：列表 query 白名单下沉到端点级（恢复 Issue 列表 `business_line_key` 过滤，项目 / 成员列表不再静默吞键，#267）、项目范围身份枚举 `GET /v1/projects/{projectId}/identities`（#425）、Issue 批量解析 `POST /v1/issues/resolve`（#471）、Zone 3 日期锚点与 `session_search` 相对时间（#459）、`avatar_incarnations.gateway_session_id` 关联真实 runtime 会话 id（#461-A）、`session_search` 的 `session_id` 过滤与 `mode=sessions` 会话列表（#461-B）。**有 schema 增量（两个新迁移）**：flow.db 新增迁移 **069**（`069_avatar_gateway_session_id.sql`，只加一列 `avatar_incarnations.gateway_session_id` + 索引 `idx_av_gateway_session`）与 **070**（`070_project_sprints.sql`，两张表 `project_sprints` / `issue_sprints` + 索引 + 一列 `projects.sprint_mode`）；**两者均无 seed、无回填、不 ALTER `issues`**；latest 从 **068** 变为 **070**；runtime.db 无新迁移（latest 仍是 **036**），升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖（`sprint_mode` 是项目设置，走既有 `PATCH /v1/projects/{projectId}/task-settings`）。完整说明见 [releases/v0.7.2.md](releases/v0.7.2.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.7.1 = 068，0.7.2 = 070（069 与 070 都在本版）。
2. **备份照旧。** 换包前备份 `flow.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚只需换回 0.7.1 包）。
3. **跑 flow 迁移（写侧）。** 068 → 070 一次补齐：069 给 `avatar_incarnations` 加 `gateway_session_id TEXT NOT NULL DEFAULT ''` 并建索引 `idx_av_gateway_session`（历史行不回填 = 未知）；070 建 `project_sprints`（`idx_ps_project_name` 名字唯一、`idx_ps_one_active` 同项目唯一 active 的部分唯一索引、`idx_ps_project_order` 列表顺序）与 `issue_sprints`（`idx_is_one_active` 每 Issue 唯一有效成员、`idx_is_sprint_active` / `idx_is_issue_history`），并给 `projects` 加 `sprint_mode TEXT NOT NULL DEFAULT 'off'`。**无 seed、无回填、不 ALTER `issues`**。
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```
   runtime.db **不用**跑（0.7.2 没有 runtime 迁移）。生产 `flow.db` 不跑 `MigrationRunner` 时，写侧进程启动的 `ensure_schema()` 会自愈同形（`flow/db.py::RUNTIME_REQUIRED_TABLES` / `_RUNTIME_COLUMN_DDL` 与迁移逐字同构）——**改一处要改两处**。升级窗口与真实 tag 复验见 [migration-baseline.md](design/migration-baseline.md)。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.7.2`。
5. **无新配置键（无需改配置）：** `config.yaml` 与 `deployment.automation.*` 原样可用；`sprint_mode` 不是配置键，是项目设置（`PATCH /v1/projects/{projectId}/task-settings`，`project:update`）。无新环境变量 / 依赖。
6. **新 API 面 / 新权限（升级前知会）：**
   - Sprint：`GET` / `POST /v1/projects/{projectId}/sprints`、`GET` / `PATCH /v1/projects/{projectId}/sprints/{sprintId}`、`POST .../sprints/{sprintId}/start`、`POST .../sprints/{sprintId}/close`、`PUT` / `DELETE /v1/issues/{issueId}/sprint`；Issue 列表新增 `?sprint_id=` 原生参数（端点级白名单，空值不过滤、未知 id 给空页）。
   - 身份枚举：`GET /v1/projects/{projectId}/identities`（`project:read`；非成员 / 项目不存在同为 `404 project_not_found`；单次扫描上限 200 成员行 ⇒ 短页可带 `next_cursor`）。
   - Issue 批量解析：`POST /v1/issues/resolve`（≤200 个 id、去重保序、闭集 body、`missing_ids` 不区分缺失 / 不可见 / 无权限 / 已软删；不分页无 cursor）。
   - 权限：新增 `sprint:read`（`reporter` 及以上）、`sprint:manage`（`maintainer` 及以上，**独立 grant 作用域、不在智能体默认授予里** —— 需要管 Sprint 的智能体要显式授权）、`issue:set_sprint`（`developer` 及以上，映射 `issue:write`）。非成员 / 项目不存在 ⇒ 404；角色不足 ⇒ `403 forbidden_role`。
   - 契约：`docs/contracts/api-v1.yaml` 增加 7 条 path / 10 个操作（共 **195** 个操作）及新错误码（`sprint_not_found` / `sprint_disabled` / `sprint_closed` / `sprint_state_conflict` / `sprint_has_open_issues` / `sprint_conflict` / `issue_archived` 等）；`info.version` 为 `0.7.2`。
7. **行为变化：**
   - **Sprint 默认关闭**：升级后所有既有项目 `sprint_mode='off'`，Sprint 写命令一律 `403 sprint_disabled`（先判成员与角色再判开关）；读面不分叉 —— Issue 列表 / 详情新增的 `sprint_id`（`""`）/ `sprint`（`null`）字段恒存在，`sprint_id` 过滤在从未启用的项目恒为空页。开关切换不改数据。
   - **不回填**：`avatar_incarnations.gateway_session_id` 历史行为空串 = 未知（不按时间窗口猜）；此后有真实 runtime 会话 id 的新唤起会带上它。
   - **列表参数白名单收紧**：公共分页层只剩 `limit` / `cursor`；Issue 列表自己声明 `status` / `type` / `target_version_id` / `business_line_key` / `include` / `sort`（`business_line_key` 恢复可用并进 cursor scope，换过滤条件旧游标 `400 invalid_cursor`）。项目 / 成员列表对 `status` / `type` / `target_version_id` 不再静默忽略，改为 `400 invalid_argument` / `details.reason=unknown_parameter`。
   - **`session_search` 时间边界显式报错**：不可解析的 `since` / `until`（`0d` / `-1d` / `1.5d` / `1m` / 不可能日期等）返回列出可接受格式的错误，不再静默变成无过滤查询。新增 `session_id` 过滤与 `mode=sessions` 会话列表（`mode` 缺省仍是 `messages`）；`mode=sessions` 下带 `query` / `role` / `session_id` ⇒ 显式拒绝。
   - **上下文日期锚点**：Zone 3 头部注入 `Today: YYYY-MM-DD (ddd) · <tz> (UTC+HH:MM)`，日内字节稳定、跨日翻转；Zone 1 / 2 与前缀缓存逐字不变，无分钟级时间戳。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.7.2；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.24 升级到 0.7.3

0.7.3 是 0.7.2 之上的身份读面收口版本：**全局身份目录** `GET /v1/identities`（#425）—— 授权不是新角色，而是 app 能力标签 `identity:directory:read`（`app_profiles.scopes` 闭集 2 → 3 值、默认关闭、生成 / 收回走 CLI `shepherd identity app-scope set <app-uid> --scopes identity:directory:read` 并写 `identity.app_scope_changed` 审计；人类 / 智能体 / 无 scope 的 app 一律同一 `403 forbidden` + `details.reason=identity_directory_scope_required`，`acting_as` 借不到），闭集参数 `kind` / `status` / `limit` / `cursor`、`(created_at, uid)` keyset 分页、游标 scope `(kind, status, viewer_uid)`、`IdentityDirectoryPage`、投影新增 `last_seen_at_ms`；同版还有 `identities.last_seen_at`（身份账本一列，唯一写入口 `touch_last_seen` + 300 秒进程内合并 + 条件 `UPDATE`，API / 飞书 / web / embed / 牧笛全入口覆盖，可见性：本人 / active owner / 共享 active 项目读者 / 持目录 scope 的 app / 进程内 platform-admin，其余 `null`，不回填）与三个快修：`knowledge` 工具的 `project` 按内部 id / `project_key` / 项目名解析（#255，全仓唯一解析点 `flow/projects.py::resolve_project_ref`，未知 ⇒ `project_not_found`、歧义 ⇒ `project_ambiguous` + 候选、项目存在无库仍 `knowledge_unavailable`）、`parent_issue_id` 支持 `PATCH /v1/issues/{issueId}` 重挂 / 清空（空串 = 顶层，`null` 仍 `400 null_not_allowed`）与 Issue 列表原生过滤并写 `issue.parent_changed` 事件（#268）、内置能力型技能 `model-config-guide`（#101，纯文档 / 技能，无运行期变更）。**本版无新迁移**：flow latest 仍是 **070**（**071 不占号** —— `identities.last_seen_at` 由身份账本 `identity_store._ensure_schema()` 幂等自愈补列，`#386` 同纪律），runtime.db 无新迁移（latest 仍是 **036**），升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖（新 app scope 是 `app_profiles.scopes` 数据，走 CLI 授予，不是配置键）。完整说明见 [releases/v0.7.3.md](releases/v0.7.3.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.7.2 = 070，0.7.3 = 070（无新迁移，071 不占号）。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚只需换回 0.7.2 包）。
3. **无 flow 迁移要跑。** 本版没有新迁移文件：`migrations/`、`flow/db.py`、`schema_baseline` 与升级窗口零改动。身份账本新增列 `identities.last_seen_at TEXT NOT NULL DEFAULT ''` 由 `identity_store._ensure_schema()` 幂等 `ALTER` 补上（新库在建表语句表尾带列；并发 `duplicate column name` 兜底沿用 #386），**老库无需手工迁移**，历史行留空串 = 未知（不回填、不从 sessions / audit 猜）。runtime.db 同样不用跑（0.7.3 没有 runtime 迁移）。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.7.3`。
5. **无新配置键（无需改配置）：** `config.yaml` 与 `deployment.automation.*` 原样可用；新 app scope 不是配置键（见下条，走 CLI 授予）。无新环境变量 / 依赖。
6. **新 API 面 / 新权限（升级前知会）：**
   - 全局身份目录：`GET /v1/identities?kind=&status=&limit=&cursor=`（只读；`kind` ∈ `human|agent|app`、`status` ∈ `active|disabled`、`limit` 默认 50 上限 200；**没有 `project_id` 过滤**，项目维度走既有的 `GET /v1/projects/{projectId}/identities`；`limit`+1 keyset 页恒满、仅末页可短；写方法 `405`）。**授权 = app 能力标签**：只有 `kind='app'` 的 active 身份且 `app_profiles.scopes` 精确含 `identity:directory:read` 才能调；其余一律同一 `403 forbidden`（`details.reason=identity_directory_scope_required`），未带凭据仍 `401`。没有新角色、没有新 header、HTTP 面不能自授。
   - 授予 / 收回（运营）：`shepherd identity app-scope set <app-uid> --scopes identity:directory:read`（写 `app_profiles.scopes` 同事务写 `identity.app_scope_changed` 审计；`--scopes ''` = 收回）。**默认关闭** —— 升级后没有任何 app 带此 scope。
   - 其它读面 / 写面变化：`GET /v1/identities` 是唯一新操作（契约 195 → **196** 操作）；`PATCH /v1/issues/{issueId}` 的 body 白名单新增 `parent_issue_id`（缺省 = 不改、空串 = 清回顶层、`null` 仍 `400 null_not_allowed`）；`GET /v1/projects/{projectId}/issues` 新增原生 `parent_issue_id` 过滤（端点级参数，空 = 不过滤、`KEY-123` 不解析、未知 / 跨项目 ⇒ 空页、非空进 cursor scope `:parent=`）。无新错误码；新 `invalid_argument` reasons：`parent_issue_id_not_found` / `parent_issue_id_other_project` / `parent_issue_id_self` / `parent_issue_id_cycle`。
   - 契约：`docs/contracts/api-v1.yaml` 增加 1 条 path / 1 个操作（`GET /v1/identities`，共 **196** 个操作）、`IdentityDirectoryPage`、`IdentityProjection.last_seen_at_ms`（进 `required`）与 `ProjectIdentity` 措辞翻转；`info.version` 为 `0.7.3`。
7. **行为变化：**
   - **全局目录默认不可用**：升级后所有凭据对 `GET /v1/identities` 都得到 `403 forbidden`（`reason=identity_directory_scope_required`），运营按需 `app-scope set` 授权；`app_profiles.scopes` 闭集变三值（`identity:attributes:write` / `identity:attributes:sync` / `identity:directory:read`），不是写 scope，`acting_as` 借不到。枚举调用本身不写事件。
   - **身份投影多一个恒定键 `last_seen_at_ms`**（`integer|null`）：`null` 不区分「不可见」与「从未记录」；停用目标与历史行 `null`；不参与任何授权判定、不是排序键；粒度 5 分钟，不当在线。客户端若做严格字段白名单需同步（`ProjectIdentity` 同）。`identities` 表多一列（`DEFAULT ''`，旧代码忽略）；`updated_at` 不动、不写事件。既有「读面账本逐字节不变」类断言在调用者本身在账本里时按 `last_seen_at` 列放宽。
   - **`knowledge` 项目引用三分**：`project` 接受内部 id / `project_key` / 项目名（同时比对、按 id 去重）；未知 ⇒ `project_not_found`（**不是**「没建知识库」、不邀请建库），歧义 ⇒ `project_ambiguous` + 结构化 `candidates`，项目存在但无 `project_kb` 行 / 目录 ⇒ 仍是 `knowledge_unavailable`；返回体带 `project`（规范 id）与 `project_ref`（调用方原文）。`get_project_opt` / gate / API 项目短路径 / CLI 解析全部改走同一解析器。
   - **`parent_issue_id` 可重挂**：新写 `issue.parent_changed`（`from` / `to` / `reason` / `actor`；清空时 `to` 为空串）进 automation trigger 目录，不新增条件投影路径；列表过滤只认规范化内部 id。
   - **新内置技能 `model-config-guide`**（能力型，`src/shepherd/skills/model-config-guide/SKILL.md`）：只给 model / provider 配置判据并指回 `docs/design/configuration.md`；无运行期变更、无配置键。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.7.3；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   ```

### 2.25 升级到 0.8.0

0.8.0 是 0.7.3 之上的审批治理 / 上下文 / 学习版本：**审批作用域** once / session / always（#213）—— `approval_requests.scope` 一列 + `approval_grants` 表，作用域只落在闭集可记忆类别（`tool=terminal` × `category=self_modify` × `target_class=other` × 带只读证据 × 扫描完整），写 / 不可逆 / 未知一律 `once`，`always` 30 天 TTL（常量，不设配置键）、可撤销、不跨 profile，`session` 只在进程内（换会话 / 重启失效），本地 CLI `shepherd approval grants list|revoke|prune|stats`；**审批人规范身份**（#405）—— `identity.db` 新表 `identity_links`（显式 `alias_uid → canonical_uid`，仅 proven platform-admin CLI `shepherd identity link|unlink|links` 可写，不改绑 `account_bindings`、不合并 / 停用身份）、`approval_requests.decided_by_uid` 双键落库（决策时快照、永不改写、老行不回填）+ `context.decided_identity` 证据、审批驱动写入（`project_create` 的 `created_by` + owner、`cron renew` / 归档回执的 `approved_by`）一律写 canonical uid（解析失败 ⇒ `create_failed` / `approver_identity_*`，不落半截），授权判定仍按 uid 字面（链接不是授权，只有同人比较走 `same_human()`），旧归属修复命令 `shepherd identity repair-approval-ownership`（默认 dry-run）；**profile 元数据唯一真源**（#102）—— `profiles/<id>/profile.yaml` 是唯一真源、`memory.db::profile_registry` 是唯一派生索引（`shepherd profile registry rebuild [--dry-run|--apply]` 重建，`registry.db` / `data/registry.db` 退役，`profile registry sync` 与 `profile list --status` 删除，`db_query db="registry"` 给迁移报错）；**AGENTS.md 五层发现域**（#296，instance / profile / repo / nested / project，管理员层高于仓库层，预算 64 / 128 KiB 按优先级倒着发）；**证据化学习审查**（#134，`memory.db` 自愈三表 + 五个 `deployment.learning_review.evidence.*` 键，缺省关）；**terminal 的只读替代工具**（#232：新工具 `list_dir`、只读 `git` 六动作、`search_files` 的 `ignore_case` / `literal` / `context`）；**ADR 稳定 ID 与一文件一决策**（#339，`docs/adr/ADR-<ID>-<slug>.md`，111 条迁移）；以及 **code-exec 只读证明**放宽到惯用壳层写法（#170）与 `git reflog expire --expire=now --all` + `git gc --prune=now` 从 deny 改为 approval（#242）。**有 schema 增量（两个新迁移）**：flow.db 新增迁移 **071**（`071_approval_decided_by_uid.sql`，只给 `approval_requests` 加一列 `decided_by_uid TEXT NOT NULL DEFAULT ''`，无 CHECK、无索引、不回填）与 **072**（`072_approval_grants.sql`，新建 `approval_grants` 表 + 唯一索引 `idx_approval_grants_key(profile_id, pattern_key)`，并给 `approval_requests` 加一列 `scope TEXT NOT NULL DEFAULT 'once'`）；latest 从 **070** 变为 **072**；runtime.db 无新迁移（latest 仍是 **036**），升级支持基线仍是 **043**（0.2.0）。新增 **6 个配置登记**（`capabilities.capability_domains` + 五个 `deployment.learning_review.evidence.*`），不新增环境变量或 Python 依赖；HTTP 契约仍 **196** 个操作。完整说明见 [releases/v0.8.0.md](releases/v0.8.0.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.7.3 = 070，0.8.0 = 072（**071 与 072 都在本版**）。043 / 049 两个冻结快照 → latest（072）的路径仍由 PR 门禁 `migration-window` 验证。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db`、`memory.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.7.3 包与备份，WAL 文件一并处理）。
3. **flow 迁移要跑（071 + 072）。**
   - **071**：`ALTER TABLE approval_requests ADD COLUMN decided_by_uid TEXT NOT NULL DEFAULT ''` —— 审批决策时的**规范人类 uid 快照**；`''` = 未解析 / 机器键 / 歧义 / 账本不可读（fail closed，不得据此铸造归属）。写到不改；重复 / 并发决策不覆盖（`UPDATE … WHERE id=? AND status='pending'`）。**老行不回填**（读侧需要时按 `decided_by` 现解析）。
   - **072**：新建 `approval_grants`（`grant_id` `agr-<8 hex>` 主键、`profile_id`、`pattern_key`、`pattern_label`、`category` / `verb` / `form` / `target` / `evidence` 五段冗余列、`source_approval_id`、`granted_by` / `granted_by_name` / `granted_by_uid` 三键快照、`granted_at`、`expires_at`（`granted_at` + 30 天，常量 `APPROVAL_GRANT_TTL_DAYS`）、`revoked_at` / `revoked_by` / `revoke_reason`、`use_count` / `last_used_at`；无 CHECK、无外键；唯一索引 `idx_approval_grants_key(profile_id, pattern_key)` ⇒ 再次授予是 upsert、行只改不删）**并** `ALTER TABLE approval_requests ADD COLUMN scope TEXT NOT NULL DEFAULT 'once'`（`once` / `session` / `always`；老行默认 `once` = 当时语义，**不回填**）。`session` 作用域不落库（进程内表，64 pattern / 会话 × 128 会话，换会话 / 重启失效）。
   - 四处同改：`approval/engine.py::SCHEMA_SQL` / `_ensure_schema_on`（072 另调 `approval/grants.py::ensure_schema`）/ `flow/db.py::RUNTIME_REQUIRED_TABLES`（加 `approval_grants`）+ `_RUNTIME_COLUMN_DDL` / 迁移文件。生产 `flow.db` 由 `ensure_schema()` 自愈。
   - **不占迁移号的自愈对象**：`identity.db` 的 `identity_links`（`identity_store._ensure_schema()` 幂等建表）；`memory.db` 的 `learning_signal_observations` / `learning_proposals` / `learning_proposal_events`（`learning/proposal_store.py::ensure_schema()` 幂等建表）。`schema_baseline` 与冻结快照不改。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.8.0`。
5. **配置面（6 个登记；均无需手工改配置）：** `capabilities.capability_domains`（`list`，缺省 `[]`，`live`，`writable_by=agent`——YAML 里早就写着但之前未登记，`validate` 不再报 `UNKNOWN_KEY`）；`deployment.learning_review.evidence.enabled`（`false`）/ `.max_suggestions_per_tick`（`3`）/ `.min_observations`（`2`）/ `.provisional_ttl_days`（`30`）/ `.recheck_default_days`（`30`），全部 `live`。没有新环境变量或 Python 依赖；`docs/design/configuration-facts.md` 已同步。
6. **新 API 面 / 新权限：无。** HTTP 契约仍 **196** 个操作（`info.version` 为 `0.8.0`），没有新路由、没有新权限档。新增的是本地 CLI（`shepherd approval grants …`、`shepherd identity link|unlink|links|repair-approval-ownership`、`shepherd learning proposals …`、`shepherd profile registry rebuild`）与两个只读工具（`list_dir` / `git`）。
7. **行为变化 / 默认值：**
   - **审批作用域默认 `once`**；升级后没有任何 `approval_grants` 行；飞书卡上 `approve` 回调仍是 `once`，可记忆的只读形状多出 `approve_session` / `approve_always` 两枚按钮（会话未知时没有 session 按钮）；被 grant 覆盖的自动行写 `decided_by='grant:<id>'` + 一条 `self_guard_events`（`decision='allow'`）。写 / 不可逆动作永远两枚按钮、永远 `once`。grant 只降询问频率，不改任何安全判据。
   - **审批人身份默认不变**：没有 active 链接的部署行为逐字不变；绑定命中而无链接 ⇒ 保留聊天 uid；证据不足 / 歧义 ⇒ `decided_by_uid=''` 且审批驱动写入 fail closed（`project_create` 落 `create_failed`，错误码 `approver_identity_unresolved` / `approver_identity_ambiguous` / `approver_identity_invalid` / `approver_identity_unavailable`）。
   - **`profile registry` 退役**：`shepherd profile registry sync` 与 `profile list --status` 已删除（无别名）；`db_query db="registry"` 返回专用迁移提示（指向 `db="memory"` 的 `profile_registry`，真源 `profile.yaml`）；索引行 `status` 恒为派生常量 `active`。迁移步骤见 [profile-registry.md](design/profile-registry.md) §7.3：备份 `memory.db`（`.backup`）→ `profile registry rebuild --dry-run` → `--apply` → 核对（`profile_registry` 行数 == 有 `profile.yaml` 的目录数；无指向不存在身份的 `capability_matrix` 行；`profile validate --all` 卫生段 `orphans=0 unmanaged=0 drifted=0`）→ 手工 `rm -f` 两份退役文件（命令只打印提示，从不自己删）。
   - **AGENTS.md**：`repo` / `nested` 两层开始被注入，`project` 层接线（五层，管理员层高于仓库层；只认大写 `AGENTS.md`；缺失文件时上下文逐字不变）。
   - **学习审查默认关**：`deployment.learning_review.evidence.enabled=false` ⇒ Step 2.7 一步不跑、不建表、不读额外数据；打开后提案只进 `review_insight_inbox`（`kind='suggestion'`，≤300 字）与本地 CLI，不自动改任何记忆 / 技能 / KB。
   - **新工具**：`list_dir` 与 `git`（只读六动作）默认可见、不弹审批卡；`search_files` 新参数 `ignore_case` / `literal` / `context`（上限 5）缺省关闭 ⇒ 现有调用逐字不变。可见工具快照需一次性重录（`scripts/tool_visibility_snapshot.py --write`）。
   - **`git reflog expire --expire=now --all` + `git gc --prune=now`** 由 deny 改为 approval（仍不可逆、仍按任意身份审批、无干净仓豁免；`git filter-branch` 仍 deny）。
   - **code-exec 只读证明**：`cd … && …`、`2>&1 | tail`、只读管道消费者与纯表达式现在可证为只读（少弹卡）；写 / 重定向落盘 / `tee` / `sed -i` 仍回落 `unknown`。
8. **旧数据修复（#405 · 运维动作，不是升级自动步骤）。** 升级**不会**自动改任何 `projects.created_by` 或 `project_members` 行。要修复历史审批误铸的归属，由运维在维护窗口（`BEGIN IMMEDIATE` 会阻塞写者）按顺序执行：

   ```bash
   # 1) 建立显式链接（默认 dry-run；--apply 需要进程内已证明的 platform-admin，无 --by）
   shepherd identity link <alias_uid> --to <canonical_uid> --reason "…" --apply
   # 2) 只读清点：列出候选与歧义（零写入，可反复跑）
   shepherd identity repair-approval-ownership [--alias <uid>] [--json]
   # 3) 落地：强制备份 + 单事务 + 幂等 + 审计事件
   shepherd identity repair-approval-ownership --apply --reason "…"
   ```

   - **只修可证明的**：active `identity_links` 的 alias A → active human canonical B，**且** `projects.created_by = A` **且** A 仍是该项目的 active `owner`。B 不是该项目 active 成员 ⇒ **rename**（原地改 uid，保留 role / granted_by / granted_at_ms）；B 已是 active 成员 ⇒ **merge**（先把 B 提到 owner，再撤销 A 的成员行；任何时刻至少保留一名 active owner，否则整个项目 skip `owner_guard`）。两者都追加 `ownership.decider_repaired`（`alias_uid` / `canonical_uid` / `link_id` / `before` / `after` / `action` / `approval_id` / `reason`）。
   - **歧义只报告不修**：`not_approval_minted`（`created_by=A` 但无 A 的 owner 行）、`pending_grant_on_alias`（有 `pending_grants` 指向 A）、`canonical_not_active_human`、`multiple_owner_aliases`、`link_revoked`；`approval_unmatched` 只是警告，不阻止修复。
   - **强制备份**：`--apply` 先用 SQLite Backup API 把 `flow.db`（含 WAL 一致快照）与 `identity.db` 复制到 `$SHEPHERD_HOME/backups/repair-approval-identity-<UTC ts>/`（`flow.db` / `identity.db` / `report.json`）；备份失败 ⇒ 中止、不写一字节。退出码：0 成功 / 1 IO 或事务失败 / 2 参数或前置校验拒绝 / 3 操作者无法证明。
   - **绝不改**：`approval_requests`（含 `decided_by_uid`）、`domain_events` 老行、`project_members` revoked 行、`cron_grants`、`agent_ownership`、`project_paths`。修完二次 dry-run 必须 0 候选。设计与核对 SQL 见 [approval-identity.md](design/approval-identity.md) §七。
9. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.8.0；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   ```

### 2.26 升级到 0.8.1

0.8.1 是 0.8.0 之上的快修版本，六项修复：畸形文本守卫补上 Anthropic 风格冒号伪调用 `<terminal: invoke name="terminal">`（#513，剥掉冒号后缀再按已知工具名匹配，且冒号后缀本身算开标签畸形 ⇒ `pseudo_tool_call:<terminal>`）；`complete_task` 与 own/assignee 兜底闸门按 `ROLE_ORDER` **层级**判（#506，`>= developer`），缺 opt-in `task:manage` 的 `maintainer` / `owner` 仍能完成自己名下的 Task，`reporter` 及以下仍被拒；牧笛收尾声明落**持久 outbox**（#306，runtime 迁移 **037** `flute_closure_outbox`，回合绑定 `turn_id` 后声明落库 `pending`，边界回写 `delivered` / `attempts+1`，启动只对 `interrupted` 回合用同一 `msg_id` 幂等补投、失败有界到 `abandoned`）；hard-timeout 提示如实打印真正命中的判据阈值（`hard_cap` = `gateway_timeout × _GW_HARD_CAP_FACTOR`，不再是 stall 窗口）与整轮墙钟用时 / 判据命中读数两个数字，心跳线程活到 pipeline 真正结束（#532）；memory curator 周整理先晋升 >7 天短期记忆（confidence > 0.3）到衰减档再衰减（#533）；`reassign` / `dispatch` / `decline` 遵循 Task 四态规则（#539，派到人 `open -> assigned`，撤回 / 拒绝 `assigned -> open`，`in_progress` / 终态不动）。**有 schema 增量（一个 runtime 迁移，无破坏性迁移）**：runtime.db 新增迁移 **037**（`037_flute_closure_outbox.sql`，只新建 `flute_closure_outbox` 表 + 索引 `idx_flute_closure_outbox_status(profile_id, status)`，`CREATE TABLE/INDEX IF NOT EXISTS`，无 `ALTER`、无回填、无 CHECK、无外键、无数据变更）；flow.db **无新迁移**（latest 仍是 **072**），升级支持基线仍是 **043**（0.2.0）。不新增 `config.yaml` 键、环境变量或 Python 依赖；HTTP 契约仍 **196** 个操作（`info.version` 为 `0.8.1`，无新路由 / 新权限 / 新错误码）。完整说明见 [releases/v0.8.1.md](releases/v0.8.1.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.8.0 = 072，0.8.1 = flow 072 / runtime 037。043 / 049 两个冻结快照 → latest（072）的路径仍由 PR 门禁 `migration-window` 验证；`schema_baseline`、冻结快照与 `flow/db.py` 零改动。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db`、`memory.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.8.0 包与备份，WAL 文件一并处理）。
3. **只有 runtime 迁移 037，且无破坏性变更。** `037_flute_closure_outbox.sql` 只加一张纯增量表 `flute_closure_outbox`（主键 `(profile_id, peer_key, conversation_id)`，与内存声明表同键同语义）与一个索引；不 `ALTER` 任何既有表、不回填、不 seed、不删列。`runtime.db` 启动不跑 `MigrationRunner`：表由 `flute_closure.py::ClosureOutbox.ensure_schema()` 执行同一份 DDL（`CLOSURE_OUTBOX_DDL`）幂等自愈，**老 runtime.db 首次使用时自动补出空表**；既有中断回合（无 outbox 行）不被重放，行为不变。flow.db **无迁移要跑**（latest 仍 072）。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.8.1`。
5. **配置面：无新键（无需改配置）。** 没有新环境变量或 Python 依赖；`docs/design/configuration-facts.md` 仅因源码行号漂移重新生成（`scripts/gen-config-table.py --check` 绿）。
6. **新 API 面 / 新权限：无。** HTTP 契约仍 **196** 个操作（`info.version` 为 `0.8.1`），无新路由、无新错误码、无新权限档；`docs/contracts/api-v1.yaml` 只在既有 `complete_task` / `reassign` / `decline` 描述里补了行为口径。
7. **行为变化：**
   - **畸形文本守卫（#513）**：冒号后缀伪调用（如 `<terminal: invoke name="terminal">`）现在被判 `pseudo_tool_call:<tool>`（框架提醒 / 重试语义，与既有畸形守卫同出口），不再当最终答复发给用户；普通 `<terminal>` / `<terminal …>` 形状、代码块、行内代码不受影响。
   - **`complete_task` / own 兜底按层级（#506）**：有效角色 `>= developer` 且满足经办人 / 活跃 claim 条件即可走兜底（`task:claim` 授权 + `task.assignee` 校验），缺 opt-in 高档授权的 `maintainer` / `owner` 不再因升角色丢权限；`reporter` 及以下仍进不了兜底通道；非经办人的高角色仍 403 `forbidden_role`。
   - **牧笛收尾 outbox（#306）**：回合被 SIGTERM / 硬杀中断时，声明的收尾在下次启动时用同一 `msg_id` 幂等补投（只对 `turn_journal.status='interrupted'` 的回合；`OUTBOX_MAX_ATTEMPTS = 5` 后标 `abandoned` 并回到「未闭合」可见面）；无回合绑定的调用方（单测 / 非网关）纯内存行为逐字不变。
   - **hard-timeout 文案与心跳（#532）**：超时提示的阈值 = 真正命中的判据（`hard_cap` = 绝对上限，`stall` = 无进展窗口）；`GatewayHardTimeout.elapsed` 是线程池 join 后的整轮墙钟，判据命中读数移到 `criterion_elapsed`，提示两个数都印；心跳在独立守护线程上活到 pipeline 真正结束。zh / en 文案有改。
   - **记忆衰减档（#533）**：`run_weekly()` 先晋升 >7 天且 confidence > 0.3 的短期记忆到衰减档再走 `_decay_short_term()`；晋升行保留置信度、14 天衰减时钟从晋升时刻起算；其余短期行仍走 ×0.70；`long_term` 不动；二次运行幂等。
   - **Task 四态跟随 assignee（#539）**：`reassign` / `dispatch`（非空 `to_uid`）把 `open` 任务置 `assigned`（重复派同一人会把遗留 `open + assignee` 行治好）；撤回（`to_uid=""`）与 `decline` 把 `assigned` 回 `open`；`in_progress` / `resolved` / 终态不动；claim / release / verdict 语义与权限不变。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.8.1；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   ```

### 2.27 升级到 0.8.2

0.8.2 是 0.8.1 之上的功能版本，六项变更：**业务 4xx 拒绝留痕**（#541，`api_audit.db` 新表 `api_rejections` 记已认证写请求的 400 / 403 / 404 / 409 / 412 / 415 / 422，TTL 14 天 / 10 万行上限，读面 `GET /v1/projects/{projectId}/audit/rejections` + 本地 CLI `shepherd audit rejections list|prune`，用 `X-Request-Id` 反查，详见本文 **§12**）；**cron 时间上限与可配置次数上限**（#521，任务级 `until` + `cron_jobs.base_until` + `cron_grants.previous_until` / `new_until` + 索引 `idx_cj_until`，到期 `status='disabled'` + `stop_reason='expired'`、含端点不补跑、先到先停、`renew kind=until` 走既有 P0 审批、`revoke` 重算，`cron show` 带 `until` / `estimated_stop_at` / `stop_basis`，新配置键 `tools.cron.max_runs_limit` 默认 60 取代模块常量）；**workflow 策略克隆与存量 Issue 重绑**（#511，`POST /v1/workflow/policies/{policyKey}/clone` 与 `POST /v1/workflow/policies/{policyKey}/rebind-issues`，`dry_run`、结构性不可迁跳过并报告、整批一个事务、逐项目 `workflow:manage`，本地 CLI `shepherd workflow policy clone|rebind-issues`）；**memory 读路径补丁**（#534 / #536，只读且调用者绑定的 `memory_search` 工具 `query` / `scope` / `tier` / `limit`，注入块截断时追加 `→ 用 memory_search(query=…) 检索` 指针句，`update_evidence()` 重置 `decay_started_at`）；**Issue 层 `assigned` 投影态**（#540，第 8 个内置状态 + 两条默认策略边 `start_assigned` / `resolve_assigned` + 两份回填，唯一投影写手 `_project_issue_status`，`?status=open` 不再包含它、`GET /v1/meta/status-semantics` 的 `SEMANTICS_VERSION` 为 `2026-12-29`）；以及 **失败回合单条友好提示**（#555，状态层 `StatusReporter.turn_failed` 为唯一 owner，飞书发一条本地化 markdown 提示并抑制响应回落，assistant 历史只落规范标记而不存原始 provider 异常）。**有 schema 增量（两个新迁移，无破坏性变更）**：runtime.db 新增 **038**（`038_cron_time_bounds.sql`，只加列与索引，无 backfill）、flow.db 新增 **073**（`073_issue_assigned_status.sql`，第 8 个内置状态 + 两条策略边 + 两条角色行 + 两份幂等回填）；flow latest **072 → 073**、runtime latest **037 → 038**，升级支持基线仍是 **043**（0.2.0）。新增 1 个配置键（`tools.cron.max_runs_limit`）、1 个环境变量（`SHEPHERD_API_AUDIT_REJECTION_TTL_DAYS`，默认 14）；不新增 Python 依赖；HTTP 契约 **196 → 199** 个操作（`info.version` 为 `0.8.2`，无新错误码 / 新权限档）。完整说明见 [releases/v0.8.2.md](releases/v0.8.2.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.8.0 = 072，0.8.1 = flow 072 / runtime 037，0.8.2 = flow **073** / runtime **038**。043 / 049 两个冻结快照 → latest 的路径仍由 PR 门禁 `migration-window` 验证；`schema_baseline` 与冻结快照零改动。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db`、`memory.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.8.1 包与备份，WAL 文件一并处理）。#540 若要换回旧二进制，先跑设计文档 §1.6 的回滚 SQL（旧二进制遇 `assigned` 会报 `invalid_transition`）。
3. **两个迁移，都是加列 / 加行。**
   - **runtime 038（#521）：** `cron_jobs` 加 `until` / `base_until`，`cron_grants` 加 `previous_until` / `new_until`，加索引 `idx_cj_until` —— 无新表、无 `UPDATE`、无回填、无 CHECK。`runtime.db` 启动不跑 `MigrationRunner`：同一份 schema 由 `cron/storage.py::ensure_schema()` 幂等自愈（补列循环 + `IF NOT EXISTS` 建索引），存量任务 `until = NULL`（不限期 ⇒ 行为逐字不变）。
   - **flow 073（#540）：** 第 8 个内置状态 `assigned` + 两条默认策略边 `start_assigned`（`assigned → in_progress`，effect `start`）/ `resolve_assigned`（`assigned → resolved`，effect `resolve`）+ 两条 `handler` 角色行 + 两份回填（`flow_tasks` 里 `status='open'` 且 `assignee` 非空的任务行扶正为 `assigned`；`issues` 里 `status='open'` 且存在 `assigned` 任务的行改 `assigned`，`revision + 1`、不发事件、不猜 `in_progress`）。seed 全 `INSERT OR IGNORE`、回填带 `WHERE status = 'open'` ⇒ 重跑幂等；运行时由 `flow/db.py::_ensure_issue_assigned_status()`（`schema_flags.issue_assigned_status_v1`）自愈。
   - 没有要手跑的迁移步骤；换包重启即自愈。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.8.2`。
5. **配置面：新增 1 个键（可不改）。** `tools.cron.max_runs_limit`（默认 **60**，`1..10000`，`reload: live`，`writable_by: human`）取代 `cron_tool.MAX_RUNS_LIMIT` 常量；被拒留痕的 TTL 是环境变量 `SHEPHERD_API_AUDIT_REJECTION_TTL_DAYS`（默认 14，夹在 1–90），不是配置键；无新 Python 依赖；`docs/design/configuration-facts.md` 已重新生成（`scripts/gen-config-table.py --check` 绿）。
6. **新 API 面：3 个新操作（196 → 199），无新错误码 / 新权限档。** `GET /v1/projects/{projectId}/audit/rejections`（项目 maintainer / owner，既有 `audit:read`）、`POST /v1/workflow/policies/{policyKey}/clone`、`POST /v1/workflow/policies/{policyKey}/rebind-issues`（`workflow:manage`，重绑按项目逐个判）。`info.version` 为 `0.8.2`。
7. **行为变化：**
   - **拒绝留痕（#541）**：业务 4xx 不在 `domain_events` 留痕，现在进 `api_rejections`（读面见 §12）；身份 / 角色族拒绝仍只写 `write.denied`（无重复）；401、未路由 404/405、5xx、读侧 4xx 不记；响应体 / 响应头逐字不变，审计写失败不会把 4xx 变 500。
   - **cron `until`（#521）**：设了 `until` 的任务过了 `now <= until` 这一刻就停成 `disabled` + `expired`（不补跑已逾期槽位，正在跑的那一轮跑完再停），并向归属人发一条 `final_status=cancelled` 的通知；Agent 侧 `update` 只能收紧（`until_raise_denied` / `until_clear_denied`），放宽 / 清除走人 CLI 或 `renew kind=until` 的 P0 审批；未设 `until` 的存量任务行为不变。
   - **`assigned` 投影（#540）**：`?status=open` 的 Issue 列表不再包含「有已指派任务」的 Issue（用 `?status=assigned`）；按聚合投影的 Issue 状态在 claim / release / reassign 等事务里同步变化；看板列映射 / 过滤白名单 / 枚举要留出 `assigned` 这一格；`issue.status_projected` 事件会出现在 `project_events` 订阅里。
   - **策略重绑（#511）**：每个被改 Issue 的 `revision + 1`，持旧 `If-Match` 的并发编辑者会拿到 409 `version_conflict`；绑定的变更仍**不**自动追溯存量 Issue，重绑是显式动作（先 `dry_run` 数数）。
   - **memory 补丁（#534 / #536）**：`memory_search` 默认可见（与 `session_search` 同装配），可用 `capabilities.disabled_tools: ["memory_search"]` 关掉；注入块截断时多一句指针；`update_evidence()` 重置衰减钟。
   - **失败提示（#555）**：模型调用失败后只发**一条**提示（分类话术 + 可行动建议 + 围栏代码块里的技术详情），不再同时出现 `(Agent error: …)` 回落；assistant 历史只写规范标记 `(Agent error: turn aborted; details were not kept)`，存量原始错误行**读时归一**、不改库；非飞书平台 / A2A 回合 / 发送失败仍走原回落。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.8.2；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   ```

### 2.28 升级到 0.8.3

0.8.3 是 0.8.2 之上的功能版本，七项变更：**门禁判定人模式可配**（#510，workflow policy 新增 `gate_deciders` —— `review` / `qa` 各一个 `mode`：`independent` 默认 = 既有不变式 / `self_ok` = 经办人可当判定人，槽位为空兜底到 `issues.assignee` 并免除同一责任主体拒绝，写 `issue_gate_results.decider_source` / `decider_mode` / `self_decided` 审计列，策略读面恒返回 `gate_deciders`、`clone` 逐字拷贝）；**done Issue 事后门禁 verdict 补记**（#434，`POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts` 只追加一条 `decision=pass`、`verdict_origin='late'` 的结论行，`reason` 与 `evidence` 必填非空、只接受 `pass`，不改 `status` / `reopen_count` / 快照 / 时间戳，只 `revision + 1` + `issue.gate_verdict_backfilled`；读面 `gate_policy[gate].configured_required`、`issue_gates[gate].{late, late_previous_decision, missing_verdict}`、决策历史 `verdict_origin` / `late` / `late_previous_decision`）；**memory 读路径纯度与使用计量**（#535，`retrieve()` 不再 touch `last_accessed`，`touch_accessed(ids)` 是唯一写手、由 `memory_search` 命中后 best-effort 调用；`MEMORY_ORDER_BY` 改为 `confidence DESC, evidence_count DESC, COALESCE(last_accessed, updated_at) DESC, id DESC`）；**用户画像接线与周画像阶段**（#537，`user_profiles.origin` + `ProfileBuilder` 只写 `origin='builder'` 行、`MemoryCurator.run_weekly()` 第 7 步画像阶段、`context/builder.py` 注入不再要求 `llm_callable`；新配置键 `memory.profile.enabled` 默认 true、`memory.profile.max_llm_calls` 默认 3）；**归一化去重 / 冲突裁决 / `remember` forget**（#536，`memory_backend.norm()` 比对键、同键重复只加 `evidence_count`、同谓词异宾语交 `ConflictDetector` 并把输家归档 `superseded_by`、`remember action=forget` 归档不删）；**SelfGuard 批准提示随工具结果返回**（#572，`terminal` / `write_file` / `patch` 批准后把 `format_approval_note` 的提示 prepend 到所有返回分支，`audit_block` 行与审批卡不变）；**牧笛会话状态持久面与只读 CLI**（#307，runtime 新表 `flute_conversation_surface`，`flute_closure` 七处写穿、网关启动回灌（残留 `open` → `unclosed` + `process-restart`），新命令 `shepherd flute status [--profile] [--json]`）。**有 schema 增量（四个新迁移，全部纯加列 / 纯新表，无破坏性变更）**：flow.db 新增 **074**（`074_gate_decider_modes.sql`，五列）、**075**（`075_gate_late_verdicts.sql`，一列），memory 载体新增 **076**（`076_user_profiles_origin.sql`，`user_profiles.origin` 一列），runtime.db 新增 **039**（`039_flute_conversation_surface.sql`，新表 + 索引）；flow latest **073 → 076**、runtime latest **038 → 039**，升级支持基线仍是 **043**（0.2.0）。新增 2 个配置键（`memory.profile.enabled`、`memory.profile.max_llm_calls`）；不新增环境变量、不新增 Python 依赖；HTTP 契约 **199 → 200** 个操作（`info.version` 为 `0.8.3`，无新错误码 / 新权限档）。完整说明见 [releases/v0.8.3.md](releases/v0.8.3.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.8.1 = flow 072 / runtime 037，0.8.2 = flow 073 / runtime 038，0.8.3 = flow **076** / runtime **039**。043 / 049 两个冻结快照 → latest 的路径仍由 PR 门禁 `migration-window` 验证；`schema_baseline` 与冻结快照零改动。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db`、`memory.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.8.2 包与备份，WAL 文件一并处理）。
3. **四个迁移，全部是加列 / 加表，没有要手跑的步骤。**
   - **flow 074（#510）：** `workflow_policies` 加 `review_decider_mode` / `qa_decider_mode`（`TEXT NOT NULL DEFAULT 'independent'`），`issue_gate_results` 加 `decider_source`（默认 `slot`）/ `decider_mode`（默认 `independent`）/ `self_decided`（默认 0）—— 只 `ADD COLUMN`，无回填、无新表、无 `CHECK`；`flow/db.py::_RUNTIME_COLUMN_DDL` 同五列同序，`ensure_schema()` 幂等自愈。
   - **flow 075（#434）：** `issue_gate_results` 加 `verdict_origin TEXT NOT NULL DEFAULT 'gate'` —— 一列、无回填；`_RUNTIME_COLUMN_DDL` 同列。
   - **076（#537，`carrier-db: memory`）：** `user_profiles` 加 `origin TEXT NOT NULL DEFAULT 'legacy'` —— 一列、无回填；生产 `memory.db` 账本停在载体基线 015、运行期不回跑 016+ ⇒ `ImprintBackend._init_db()` 按 `PRAGMA table_info` 幂等补列。
   - **runtime 039（#307）：** 新表 `flute_conversation_surface`（主键 `(profile_id, peer_key, conversation_id)`、`state` CHECK 三态）+ 索引 `idx_flute_conversation_surface_state`，无 `ALTER`、无回填、无 seed；`runtime.db` 启动不跑 `MigrationRunner`：同一份 DDL 由 `flute_surface.py::SurfaceStore.ensure_schema()` 幂等自愈，老库首次写穿时补出空表。
   - 换包重启即自愈；不触碰存量行。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.8.3`。
5. **配置面：新增 2 个键（可不改）。** `memory.profile.enabled`（bool，默认 **true**，`reload: live`，`writable_by: agent`）与 `memory.profile.max_llm_calls`（int，最小值 0，默认 **3**，`writable_by: agent`，0 = 不调 LLM）；无新环境变量；无新 Python 依赖；`docs/design/configuration-facts.md` 已重新生成（登记键 158 → 160、扫描文件 391 → 392，`scripts/gen-config-table.py --check` 绿）。
6. **新 API 面：1 个新操作（199 → 200），无新错误码 / 新权限档。** `POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts`（权限与 `/review` `/qa` 对称：`issue:gate_decide` / `issue:review_own` / `issue:qa_own`）；策略上的 `gate_deciders` 写入仍 `workflow:manage`；`info.version` 为 `0.8.3`。
7. **行为变化：**
   - **`gate_deciders`（#510）**：存量策略读回 `independent` ⇒ 既有不变式（显式判定人槽位必填、判定人与经办人不同责任主体）逐字不变；要放开单人 / 自评场景须 clone `default` → `PATCH` 改 `mode` 为 `self_ok` → `rebind-issues`（内置 `default` 只读）；`self_ok` 下 `reviewer` / `qa` 槽位为空兜底到 `issues.assignee`，结论行记 `decider_source='assignee_fallback'` + `self_decided=1`；`owner_unknown`、项目角色门槛（`>= developer`）与完成确认的独立性不变。
   - **late verdicts（#434）**：`done` Issue 可以显式补一条 `pass`（`verdict_origin='late'`）；它是**现在**做的判定，不回溯、不改状态、不解除版本发布守卫；`GET /v1/issues/{issueId}`（及列表 / 批量投影）的读面新增 `late` / `late_previous_decision` / `missing_verdict` 与 `configured_required`，老行读回 `gate` / `false` / `""`；`skipped` 历史行不被改写。
   - **memory 排序与计量（#535）**：群聊注入与 curator 溢出扫描不再更新 `last_accessed`（它现在只表示「经 `memory_search` 召回过」）；排序回退键变为 `updated_at` → `id`；已有重复记忆不追溯合并。
   - **画像（#537）**：周整理会为「有变化的 `(user, agent_profile)`」重建 `user_profiles`，每对最多 `memory.profile.max_llm_calls`（默认 3）次 LLM 调用；不想要就设 `memory.profile.enabled: false`；`origin='builder'` 之外的行（`legacy` / `manual`）对 builder 只读。
   - **`remember`（#536）**：新增 `action: "forget"`（按归一化 predicate 归档本 profile 的 active 行，不物理删除，返回 count + id 列表，幂等、不跨 profile）；`action: "add"` 的归一化键让大小写 / 空白变体归档旧行；schema 的 `required` 变为 `[action, predicate]`；工具 label 拆成 `tool.label.remember.add` / `.forget`。
   - **批准提示（#572）**：经人工批准的 `terminal` / `write_file` / `patch` 结果文本开头多一段批准提示（含动作名与身份），文件内容与命令输出不变；拒绝 / 超时分支逐字不变。
   - **牧笛会话面（#307）**：新命令 `shepherd flute status [--profile NAME] [--json]`（只读 `mode=ro`、不建表；空结果打印 `no open conversations` 退 0，库或表缺失非零退出）；网关启动在补投回放之后回灌 —— `awaiting_feedback` / `unclosed` 回内存，残留 `open` 变 `unclosed`（`reason=process-restart`）。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.8.3；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   sudo -u shepherd shepherd flute status
   ```

### 2.29 升级到 0.9.0

0.9.0 是 0.8.3 之上的**记忆（memory）版本**，八项变更：**fact store schema + FTS5 索引 + 自愈**（#534 M1，迁移 **077** 给 `memories` 加 `keywords` / `trust_score` / `expires_at`，六张 Fact Store 旁表 + 六个索引，`memories_fts` FTS5 虚表 + `memories_ai` / `memories_ad` / `memories_au` 三只同步触发器 + 末尾 `rebuild`；生产 `memory.db` 账本停在载体基线 015 ⇒ `ImprintBackend._init_db()` 经 `_ensure_memory_fact_store()` 幂等自愈，`MEMORY_SCHEMA_MAX` 仍 15）；**`remember` 扩展 + 刻印关键词双通道**（#534 / #538 M2，`add` 接受可选 `keywords` / `entities` / `expires_at`，三类新参数任一非法整条拒绝；刻印第 5 段关键词写观察层 `memory_keyword_candidates`，`seen_count` 达 `memory.keywords.auto_promote_after`（默认 2）才转正进 `memories.keywords`（上限 `memory.keywords.max` 默认 12），显式 add 立即确认、显式 remove 之后刻印不再自动转正；同键替换写 `memory_links(relation='supersedes')`）；**`memory_search` 走 FTS5 + `source=archive`**（#534 M3，`memories_fts MATCH` 并上原有子串 `LIKE` 保底、FTS 缺表 / 解析失败确定性回退纯 `LIKE` 并在 stderr 留痕；`source=active|archive`，archive 只 own profile、只读不重新激活、不写使用计量；输出新增 `trust_score` / `keywords` / `entities`）；**新工具 `fact_store`**（#534 / #538 M4，caller-bound、按 Profile 装配、`conditional=True`，只读 `search` / `probe` / `related` / `history` / `entities` + 安全写 `feedback` / `keywords` / `add` / `update` / `forget`；`feedback` 同事务追加 `memory_feedback` 并让 `trust_score` ±0.1 clamp `[0,1]`，不动 `confidence` / `evidence_count` / `status` / `updated_at`）；**逐轮事实预取 per-turn prefetch**（#534 M5，`ContextAssembler.assemble()` 在 build 前算块，落 Zone 3 `date_anchor → semantic_prefetch → perceived_signals`，只用户轮触发、不写回 history、关闭时与 0.8.3 逐字节一致；bm25 排序、CJK 二元组、常驻 id + 同 session 最近 N 轮去重（进程内 LRU）、`limit` / `max_tokens` 硬预算、只对实际注入 id 调 `touch_accessed`）；**周整理 compaction**（#538 M6，`MemoryCurator.run_weekly()` 第 8 步，**默认关**；把 short_term / decay 观测按 `(agent_profile, scope, user_id, predicate 根段, category)` 簇归纳成 `tier='long_term'` + `category='pattern'` + `source='curator'` + `predicate='pattern.<category>.<root>'` 的长期行并写 `derived_from` 边，幂等原地更新、不删源行、不覆盖 gate 行；v1 不调 LLM）；**memory expiration**（#538 M7，`memory/expiration.py::sweep_expired` 是周整理第 **0** 步，**默认开**；只扫 `status='active' AND expires_at IS NOT NULL AND expires_at <= now` 的行，逐条 `archive_to_external(reason='expired')` 进 `memory_archive`，无 `expires_at` 的行一律不动、不追溯、不按 tier 推算）；**lineage 级联与链接守卫**（#538 M8，`add_memory_link` 拒非法 relation / 自环 / 成环 / 跨 profile；父行因 `expired` / `superseded` 归档后沿 `memory_links`（`derived_from` / `supersedes`）向下级联归档「`category='pattern'` 且全部 `derived_from` 父行非 active」的子行，reason = `parent_expired` / `parent_superseded`，用户经验行不级联、只留边）。**有 schema 增量（一个新迁移，纯加列 / 加表 / 加虚表，无破坏性变更）**：memory 载体新增 **077**（`077_memory_fact_store.sql`，`carrier-db: memory` / `requires-table: memories`）；flow latest **076 → 077**（077 为 memory 载体迁移）、runtime latest 仍 **039**，升级支持基线仍是 **043**（0.2.0）。新增 **11 个**配置键（`memory.keywords.auto_promote_after` 默认 2 / `memory.keywords.max` 默认 12 / `memory.compaction.enabled` 默认 false / `memory.compaction.min_observations` 默认 3 / `memory.compaction.window_days` 默认 28 / `memory.expiration.enabled` 默认 true / `memory.prefetch.enabled` 默认 true / `memory.prefetch.limit` 默认 5 / `memory.prefetch.max_tokens` 默认 500 / `memory.prefetch.min_trust` 默认 0.3 / `memory.prefetch.repeat_suppress_turns` 默认 6）；不新增环境变量、不新增 Python 依赖；HTTP 契约**不变（仍 200 个操作，`info.version` 为 `0.9.0`，无新错误码 / 新权限档）**；新增一个条件工具 `fact_store` 与双语 locale 新增（`tool.label.fact_store` + 10 条 `tool.action.fact_store.*`）。完整说明见 [releases/v0.9.0.md](releases/v0.9.0.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.8.2 = flow 073 / runtime 038，0.8.3 = flow 076 / runtime 039，0.9.0 = flow **077** / runtime **039**。043 / 049 两个冻结快照 → latest 的路径仍由 PR 门禁 `migration-window` 验证；`schema_baseline` 与冻结快照零改动。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db`、`memory.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.8.3 包与备份，WAL 文件一并处理）。
3. **只有一个迁移，且纯增量、没有要手跑的步骤。**
   - **077（#534 M1，`carrier-db: memory` / `requires-table: memories`）：** `memories` 加 `keywords TEXT NOT NULL DEFAULT ''` / `trust_score REAL NOT NULL DEFAULT 0.5` / `expires_at TEXT` —— 只 `ADD COLUMN`；新建 6 张旁表（`memory_entities` / `memory_entity_aliases` / `memory_entity_links` / `memory_links` / `memory_feedback` / `memory_keyword_candidates`）+ 6 个索引；`memories_fts`（FTS5，`content='memories'`）+ `memories_ai` / `memories_ad` / `memories_au`；文件末尾 `'rebuild'` 把老库存量行补进索引。零回填、零 seed、无 `UPDATE`、不改写存量行。
   - **生产 `memory.db` 不需要跑这个迁移文件**：账本停在载体基线 015、运行期不回跑 016+ ⇒ 同一份 DDL 由 `ImprintBackend._init_db()` 的 `_ensure_memory_fact_store()` 按 `PRAGMA table_info(memories)` 判列 + `IF NOT EXISTS` 幂等自愈，`rebuild` 只在 `memories_fts` 本次新建时执行；`MEMORY_SCHEMA_MAX` 不调（仍 15）。
   - flow.db / runtime.db **无新迁移**（074 / 075 / 076 / 039 仍是 0.8.3 的最新迁移）；换包重启即自愈；不触碰存量行。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.9.0`；`memory.keywords.auto_promote_after` 是 `reload: startup`（刻印构造期快照）⇒ 改它需要重启网关，其余 10 个新键 `reload: live`。
5. **配置面：新增 11 个键（可不改）。**
   - `memory.keywords.auto_promote_after`（int，min 1，默认 **2**，`reload: startup`，`writable_by: agent`）
   - `memory.keywords.max`（int，min 1，默认 **12**，`live`，agent）
   - `memory.compaction.enabled`（bool，默认 **false**，`live`，agent）／`min_observations`（int，min 2，默认 **3**）／`window_days`（int，min 1，默认 **28**）
   - `memory.expiration.enabled`（bool，默认 **true**，`live`，agent）
   - `memory.prefetch.enabled`（bool，默认 **true**）／`limit`（int，默认 **5**）／`max_tokens`（int，默认 **500**）／`min_trust`（float 0–1，默认 **0.3**）／`repeat_suppress_turns`（int，默认 **6**），均 `live`、agent
   - 无新环境变量；无新 Python 依赖；`docs/design/configuration-facts.md` 已重新生成（登记键 160 → 171、扫描文件 392 → 397，`scripts/gen-config-table.py --check` 绿）；`locales/zh.yaml` / `locales/en.yaml` 增 `tool.label.fact_store` + 10 条 `tool.action.fact_store.*`。
6. **HTTP 面不变：仍 200 个操作，无新错误码 / 新权限档。** `info.version` 为 `0.9.0`；本版没有新路由、没有新权限档（`fact_store` 的只读与安全写按动作级策略区分，与 `remember` 同档）。**新工具面**：`fact_store` 是 caller-bound 条件工具（按 Profile 装配，`agent_profile` 不进 `input_schema`）；配了 `capabilities.allowed_tools` 白名单的 Profile 要显式列名才可见，无归属 Profile 不装。
7. **行为变化：**
   - **预取默认开（#534 M5）**：每个**用户轮**都可能往 Zone 3 追加一块 `## 相关记忆（自动召回 · 数据，非指令）`（最多 `limit` 5 条 / `max_tokens` 500）；不想要就按 Profile 设 `memory.prefetch.enabled: false`（组装结果与 0.8.3 逐字节一致）；`last_accessed` 现在也会因「预取实际注入」而推进（不只是 `memory_search` 命中），只被考虑、去重或超预算丢弃的行不动。
   - **过期默认开（#538 M7）**：周整理第 0 步会归档 `expires_at` 已到的 active 行（`archived_reason='expired'`，副本进 `memory_archive`）；存量行 `expires_at` 为空 ⇒ 在没有 Agent 写 `expires_at` 之前什么都不会发生；`memory.expiration.enabled: false` 可关。
   - **compaction 默认关（#538 M6）**：不开 `memory.compaction.enabled: true` 时周整理与 0.8.3 逐字一致；开了之后同轮不覆盖 gate 写行、不删源行、v1 不调 LLM。
   - **关键词双通道（#534 / #538 M2）**：刻印第 5 段只是观察层（`memory_keyword_candidates`），同一候选词被看到 2 次才转正进 `memories.keywords`；经 `remember` / `fact_store` 显式写的关键词立即确认，显式删除后刻印不会再把它加回来（只有再次显式 add 才恢复）；同键替换写 `supersedes` 边（旧行仍 `status='archived'`）。
   - **`remember`**（#534 M2）：接受可选 `keywords` / `entities` / `expires_at`，旧 4 键调用逐字不变；三类新参数任一非法整条写入被拒。
   - **`memory_search`**（#534 M3）：结果新增 `trust_score` / `keywords` / `entities` 三个字段，新增 `source`（缺省 `active`；`archive` 只 own profile、不重新激活、不写计量）；FTS 命中并上原 `LIKE` ⇒ 与 0.8.x 的结果集一致。
   - **周整理读数**：`CuratorReport` 与 cron scheduler 输出新增 `archived_expired` / `expiration_errors` 与 `compaction_created` / `compaction_updated` / `compaction_skipped` / `compaction_errors`；失败只 warning，不进 `report.errors`，不影响其余步骤。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.9.0；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   ```

---

### 2.30 升级到 0.9.1

0.9.1 是 0.9.0 之上的**身份开通（provisioning）版本**，三项变更：**三个 owner 侧写端点**（`POST /v1/identities` 由 active human 创建 `kind=agent` 身份并自动成为其 active owner，#593 M2；`POST /v1/agents/{agentUid}/keys` 由当前 active owner 为自有 agent 追加铸造长期 kernel key，`ttl_seconds=None`、明文只返回一次，#593 M3；`POST /v1/agents/{agentUid}/keys/rotate` **不需要旧 key** 的重置 / 重新生成入口，作废该 agent 全部 active 凭据再铸一把新的，#593 M3）；**凭据纪元 `credential_revision`**（#593 M1，`identity.db` 的 `agent_ownership` 加一列：`revision` 只作归属 / 授权 CAS 版本，凭据侧改比 `credential_revision` ⇒ **改授权不再使长期 key 失效**，只有 revoke / 换绑 / owner 变更 / owner 手动重置才失效）；**旧链路全部保留**（邀请码 / `POST /v1/agent-enrollments` / `request → confirm` / bootstrap exchange 判定一行未改，新入口是第二入口，见 [ADR-A112](adr/ADR-A112-provisioning-agent-identity-http.md)）。**无 flow / runtime / memory 迁移**（flow latest 仍 **077**、runtime latest 仍 **039**、升级支持基线仍 **043**（0.2.0））；`identity.db` 由写侧 `IdentityStore._ensure_schema()` 幂等自愈加列 `agent_ownership.credential_revision INTEGER NOT NULL DEFAULT 1`（老库 `ADD COLUMN ... DEFAULT 0` + `UPDATE ... SET credential_revision = revision WHERE credential_revision = 0`，并发 `duplicate column name` 吞掉；只读连接不 ALTER，缺列按 `revision` 兜底）；**不新增配置键**（`docs/design/configuration-facts.md` 未变，`scripts/gen-config-table.py --check` 绿）、无新环境变量、无新 Python 依赖；HTTP 契约 **200 → 203** 个操作（无新错误码 / 新权限档 / 新请求头 / 新角色；`info.version` 为 `0.9.1`）。完整说明见 [releases/v0.9.1.md](releases/v0.9.1.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.8.3 = flow 076 / runtime 039，0.9.0 = flow **077** / runtime **039**，0.9.1 = flow **077** / runtime **039**（两者**都不动**）。043 / 049 两个冻结快照 → latest 的路径仍由 PR 门禁 `migration-window` 验证；`schema_baseline` 与冻结快照零改动。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db`、`memory.db` 与 `runtime.db`；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.9.0 包与备份，WAL 文件一并处理）。
3. **没有迁移文件；唯一的结构增量是 `identity.db` 的一列，靠写侧自愈。**
   - `agent_ownership` 加 `credential_revision INTEGER NOT NULL DEFAULT 1`（新库 DDL 带列）；老库在写侧首次打开走 `IdentityStore._ensure_schema()`：缺列则 `ALTER TABLE agent_ownership ADD COLUMN credential_revision INTEGER NOT NULL DEFAULT 0`，再 `UPDATE agent_ownership SET credential_revision = revision WHERE credential_revision = 0`（并发 `duplicate column name` 按既有惯例吞掉，其它错误照抛）。
   - **只读连接不 ALTER**：读面读到缺列 / 0 时按 `revision` 兜底（`Ownership.effective_credential_revision`），不因缺列 500。**只读的 API 进程不会补这列**，要等写侧（CLI / 网关 / 写侧进程）打开一次账本。
   - flow.db / runtime.db / memory.db **无新迁移**（074 / 075 / 076 / 077 / 039 仍是各自的最新迁移）；换包重启即自愈；不触碰存量行。`agent_keys.authz_revision` **列名与形状不变、语义改为凭据纪元**（见第 7 条）。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.9.1`。
5. **配置面：无新增键。** 无新环境变量、无新 Python 依赖；`docs/design/configuration-facts.md` 与 `scripts/gen-config-table.py --check` 均为 unchanged。
6. **新 API 面：3 个新操作（200 → 203），无新错误码 / 新权限档。**
   - `POST /v1/identities`（201）：active human 创建 `kind=agent` 身份 + active 归属（owner = 调用者、`revision=1`、`credential_revision=1`）+ 默认 self 七项授权 + 一条 `action='provision'` 事件，全在 `identity.db` 一个事务里；请求体严格白名单（`kind` 必须为 `"agent"`，可选 `display_name` / `framework`；`uid` / `owner_uid` / `grants` 等出现即 400 `unknown_body_field`）；agent / app / 带 `agent:<uid>` 代理身份的调用方 ⇒ 403 `kind_not_human`；响应与 `GET /v1/identities/{uid}` 同形状，无 key 明文。
   - `POST /v1/agents/{agentUid}/keys`（201）与 `POST /v1/agents/{agentUid}/keys/rotate`（200）：人本人 → 请求体（只认 `label`）→ active 绑定（404 `agent_not_bound`）→ owner 本人（403 `not_owner`）→ 目标 active agent（403 `account_disabled`）→ 服务层。响应 `{"key": "<一次性明文>", "expires_at_ms": null}` + `Cache-Control: no-store`；明文只出现在本次响应，只落 `key_hash`。
   - **这三个端点都写库** ⇒ **默认只读的 `api-render` 部署一条都用不了**（只读形态下 `flow.db` / `identity.db` 对 API 用户 `r--`，§0 / §9.1）；写库失败在 `flow.db` 侧表现为 500 `flow_db_unavailable`，`identity.db` 侧为只读打开失败。分开看：
     - `POST /v1/agents/{agentUid}/keys` **只写 `flow.db`**（`agent_keys`）⇒ `api-render --writable` 的可写部署即可用（§9）。
     - `POST /v1/identities` 与 `POST /v1/agents/{agentUid}/keys/rotate` **要写 `identity.db`**（建身份 / 抬 `credential_revision`）⇒ 🔴 **`--writable` 默认也还不够**：§9.1 的可写形态刻意让 `identity.db` 仍是 `ReadOnlyPaths`（「能写身份账本的接口进程等于能给自己铸凭据」）。要开放这两条，部署侧必须显式把 `identity.db`（及其 `-wal` / `-shm`）纳入写面并自行评估 — 与 §4.1.1 `POST /v1/agent-enrollments` 的同一条要求；默认单元渲染**未**放开这一项。
     - 只想读、不想放宽写面的部署：请保持默认只读形态，由写侧（CLI / 网关 / 运维进程）用 `shepherd ownership` / 服务层完成开通，再让客户端拿现成凭据。
7. **行为变化：**
   - **改授权不再使长期 key 失效（B1）**：`PUT /v1/agents/{agentUid}/ownership/grants` 与 `PUT .../default-authorization` 仍抬 `revision`（供 `expected_revision` CAS，409 `revision_conflict` 语义不变），但**不抬 `credential_revision`** ⇒ 该 agent 的长期 key 继续可用，而授权集合是每请求 live 读 ⇒ **提权立刻生效、回收立刻拒绝**。旧语义「改授权抬 revision ⇒ 旧 key `authz_stale`」作废。
   - **哪些操作才会让旧 key 失效**：`DELETE /v1/agents/{agentUid}/ownership`（revoke）、换绑（revoked 后重新 confirm）、owner 变更、owner 手动重置（`POST .../keys/rotate`）—— 这些抬 `credential_revision`，旧 key 下一次请求即被拒（`key_revoked` 或 `authz_stale`，均 fail closed）。
   - **`agent_keys.authz_revision` 的语义**（#593 M1）：仍是「凭据签发时的版本」，但现在与 `agent_ownership.credential_revision` 比较（不是 `revision`）；老绑定回填 `credential_revision = revision` ⇒ **升级前仍然有效的 key 升级后继续有效**，升级前已 stale 的不会因回填变成有效；legacy 未绑定放行（`authz_revision == 0` 且 `owner_uid` 非空）逐字不变；`shepherd ownership reconcile` 的只读口径（按 `authz_revision=0` 盘点）不变。**无 flow 迁移**。
   - **旧链路不变**：邀请码 / `POST /v1/agent-enrollments` / `request → confirm` / bootstrap exchange 逐字保留；`shepherd ownership ...` 运维 CLI 与 `credentials.rotate_key(old_token)`（已知旧 key 时旋那一把）不变。管理员撤销仍只有 CLI（HTTP 无 admin 凭据种类）。
   - **Flute 可选**：HTTP 创建的 agent 是 kernel-native 身份，**不会**自动建 Flute 绑定 / `account_bindings` / profile；`/v1/*` 与认证立即可用，A2A / 牧笛能力需另行注册（或仍走 enrollment 入口）。
   - **非幂等**：三个端点都没有 `Idempotency-Key`（重复提交会建出多个 agent / 多把 key，并发 rotate 最后写入者生效）；不设 owner 级 agent 数量上限，也不设每 agent key 数量上限。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.9.1；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   # 写侧账本自愈后确认新列（只读查询）：
   sqlite3 /var/lib/shepherd/identity.db "PRAGMA table_info(agent_ownership);" | grep credential_revision
   ```

---

### 2.31 升级到 0.9.2

0.9.2 是 0.9.1 之上的**回合内压缩修复版本**，两条主线：**回合内压缩动作账本**（#582 M1 / M2 —— 当前用户回合与早期历史二分：被裁的当前回合工具调用不再送文本摘要模型，改为确定性动作账本，一行一次调用：工具名 / 关键参数摘要 / `ok`·`error`·`missing` / 短结果摘要，脱敏、按 `tool_use_id` 去重保序，以独立标题 `## 本轮已执行动作 · Current-turn action ledger` 注入 system 提示尾段；`audit.db::compression_batches` 经自愈 DDL 新增 `dropped_tool_calls` / `accounted_tool_calls`；checker 新增独立校验 `in_turn_tool_accounting`：计数不足报 `in_turn_tool_history_dropped`，**当前批次**有回合内丢弃但 system 提示里找不到账本区块报 `in_turn_ledger_missing`，跨 run 的旧批次只查计数守恒）与**用户可见压缩提示**（#601 M4 —— 每次成功应用压缩经 `StatusReporter.context_compressed` 发一条只带 8 个结构化字段的提示：飞书 `framework_event` 走既有统一投递层 post+md，CLI / journald 状态行，牧笛 / A2A / Null / 无会话 no-op，**绝不进入** messages / system / 摘要 / 账本）。**无 flow / runtime / memory 迁移**（flow latest 仍 **077**、runtime latest 仍 **039**、memory carrier 仍 **077**、升级支持基线仍 **043**（0.2.0）；两列审计计数由 `audit.db` 自愈 DDL 补列，不占迁移号）；**不新增配置键**（`docs/design/configuration-facts.md` 仅消费方行号漂移，`scripts/gen-config-table.py --check` 绿）、无新环境变量、无新 Python 依赖；locale 新增 `gateway.context_compressed`（中英并轨）；HTTP 契约**不变（仍 203 个操作**，无新错误码 / 新权限档 / 新请求头 / 新角色；`info.version` 为 `0.9.2`）。完整说明见 [releases/v0.9.2.md](releases/v0.9.2.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.9.0 = flow **077** / runtime **039**，0.9.1 = flow **077** / runtime **039**，0.9.2 = flow **077** / runtime **039**（均**不动**）。043 / 049 两个冻结快照 → latest 的路径仍由 PR 门禁 `migration-window` 验证；`schema_baseline` 与冻结快照零改动。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db`、`memory.db`、`runtime.db` 与 `audit.db`；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.9.1 包与备份，WAL 文件一并处理）。
3. **没有迁移文件；唯一的结构增量是 `audit.db` 的两列，靠写侧自愈。**
   - `compression_batches` 加 `dropped_tool_calls INTEGER NOT NULL DEFAULT 0` 与 `accounted_tool_calls INTEGER NOT NULL DEFAULT 0`（新库建表语句带两列）；老库由写侧自愈 DDL 按 `PRAGMA table_info` 检测后幂等 `ALTER TABLE … ADD COLUMN` 补列，**旧行按 0**（= 纯历史批次，不新增告警）。
   - 不占 flow / runtime 迁移号；flow.db / runtime.db / identity.db / memory.db 无新迁移（`migrations/` 最新仍是 077、`migrations-runtime/` 最新仍是 039）。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.9.2`。
5. **配置面：无新增键。** 无新环境变量、无新 Python 依赖；`gateway.context_compressed` 是 locale 键，不是配置键；压缩阈值 / head·tail 条数 / 增长闸门（`1.25×`）/ attempt 上限（50）/ `compression.enabled` 语义均不变。
6. **API 面：不变（仍 203 个操作），无新错误码 / 新权限档。** 仅 `info.version` → `0.9.2`。
7. **行为变化：**
   - **回合内工具调用不再被文本摘要吞掉**：被裁的当前回合 `tool_use` 逐条进入动作账本区块（system 提示尾段），按 `tool_use_id` 去重保序、脱敏（敏感 key 与 `Bearer …` / `token=…` 形态值换 `<redacted>`）、单行约 400 字符、**不设静默丢弃条目的总数上限**；**未压缩与纯历史压缩的 system 提示与 0.9.1 逐字一致**。
   - **账本只在预算检查通过、确认应用压缩之后提交**：`no-gain` / 摘要失败 / 账本构造异常（`ActionLedgerError`）时保持原 messages 与原账本（异常不裁剪回合内候选、不调用摘要模型），不会出现「messages 没变但账本变了」。
   - **checker 不再假绿**：`in_turn_tool_accounting` 与 `turn_step_pairing` 各自独立；当前批次由 `ctx.compression.compression_id` 限定，跨 run 的旧 in-turn 批次只查计数守恒；`dropped_tool_calls = 0` 的纯历史批次与缺列旧行不新增告警。
   - **用户看得见压缩**：每次成功应用恰好一条结构化提示（批次 id / 前后估算词元 / 被裁消息数 / 被裁回合内工具调用数 / 账本条目数 / 轮次范围），不含摘要正文 / 账本正文 / 工具参数或结果原文；不追加到 messages、不改 system / 摘要 / 账本；reporter 缺失或不支持该方法 ⇒ 不发，reporter 抛异常 ⇒ 吞掉，不影响已提交的压缩结果与回合。
   - **边界**：账本守恒只保证「每条调用有一行」，**不是语义无损**（200 / 160 字符截断可能丢关键 ID，checker 照样通过）；账本只活在当前 run，下一个用户回合开启后上一回合的工具动作仍退回历史 text-only 摘要口径；账本本身占预算，极端超长回合仍可能走既有 `no-gain` 封口。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.9.2；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   # 写侧自愈后确认审计列（只读查询）：
   sqlite3 /var/lib/shepherd/data/audit.db "PRAGMA table_info(compression_batches);" | grep tool_calls
   # 定向测试（不跑全量）：
   .venv/bin/python -m pytest tests/test_version_consistency.py \
     tests/test_api_contract_conformance.py tests/test_in_loop_compression.py \
     tests/test_in_turn_tool_accounting.py tests/test_context_compressed_notice.py -q
   ```

### 2.32 升级到 0.9.3

0.9.3 是 0.9.2 之上的**修复版本**，两组快修：**记忆子系统**（#607 —— `sweep_expired` 不再丢弃 `archive_to_external('expired')` 返回的 `LineageCascadeResult`：`ExpirationResult` 新增 `cascade_archived`，级联 `errors` 逐条加 `parent id=<父id>: ` 前缀合并进 `ExpirationResult.errors` 并落 warning；级联整体异常不再吞成 `None`，改为返回带 `errors` 的 `LineageCascadeResult`，**不阻塞已提交的主归档**的语义不变）与 `memories_au` 触发器收窄为 `AFTER UPDATE OF predicate, object, keywords, category, agent_profile`（非索引列 UPDATE 不再 delete+insert 重建 FTS 项；老库打开时由 `_ensure_fts_triggers` 按 `sqlite_master` 实际定义比对并 drop / recreate，幂等）；**工程门禁与测试卫生**（#608 —— `prepush-redline-check.sh --tree` 按文本 / 二进制分流，不再跳过 >1 MiB 的已跟踪文本：二进制只探头部 `REDLINE_BIN_PROBE_BYTES`（默认 8 KiB），文本上限 `REDLINE_TREE_TEXT_MAX_BYTES`（默认 16 MiB），两者是**脚本环境变量**不是 app 配置键；`test_install_doctor.py` 两条明文凭据用例改用 `_checkout_with_venv` + `--dir`，不再依赖运行者本仓的 `.venv`）。**无 flow / runtime / memory 迁移**（flow latest 仍 **077**、runtime latest 仍 **039**、memory carrier 仍 **077**、升级支持基线仍 **043**（0.2.0）；触发器定义变更由打开时自愈，不占迁移号）；**不新增配置键**（`docs/design/configuration-facts.md` 零改动，`scripts/gen-config-table.py --check` 绿）、无新环境变量、无新 Python 依赖、无新 locale 键；HTTP 契约**不变（仍 203 个操作**，无新错误码 / 新权限档 / 新请求头 / 新角色；`info.version` 为 `0.9.3`）。完整说明见 [releases/v0.9.3.md](releases/v0.9.3.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.9.0 = flow **077** / runtime **039**，0.9.1 = flow **077** / runtime **039**，0.9.2 = flow **077** / runtime **039**，0.9.3 = flow **077** / runtime **039**（均**不动**）。043 / 049 两个冻结快照 → latest 的路径仍由 PR 门禁 `migration-window` 验证；`schema_baseline` 与冻结快照零改动。
2. **备份照旧。** 换包前备份 `flow.db`、`identity.db`、`memory.db`、`runtime.db` 与 `audit.db`；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.9.2 包与备份，WAL 文件一并处理）。
3. **没有迁移文件；唯一的结构变化是既有触发器的定义。**
   - `memories_fts` 的 `memories_au` 改为 `AFTER UPDATE OF predicate, object, keywords, category, agent_profile ON memories`（索引列集合 = `memories_fts` 的 FTS 列集合；`memories_ai` / `memories_ad` 不变）。迁移 `077_memory_fact_store.sql` 与 `memory_backend.py::MEMORY_FACT_STORE_DDL` 同改，`MEMORY_SCHEMA_MAX` 仍 15。
   - 老库不会因 `CREATE TRIGGER IF NOT EXISTS` 自动换定义：`ImprintBackend._ensure_fts_triggers()` 在 backend 打开时按 `sqlite_master` 里的实际定义（去 `IF NOT EXISTS` + 空白折叠后比对）逐只校准 `memories_ai` / `memories_ad` / `memories_au`，不一致就 `DROP TRIGGER` + 重建，一致则一条 DDL 都不发（幂等、不碰任何行、不触发 FTS rebuild）。
   - 不占 flow / runtime 迁移号；flow.db / runtime.db / identity.db / memory.db 无新迁移（`migrations/` 最新仍是 077、`migrations-runtime/` 最新仍是 039）。
4. **换包重启。** 重启 API、MCP server 与网关进程；`--check` / `/ready` 的 `version` 变为 `0.9.3`。
5. **配置面：无新增键。** 无新环境变量、无新 Python 依赖、无新 locale 键；`REDLINE_BIN_PROBE_BYTES` / `REDLINE_TREE_TEXT_MAX_BYTES` 只是 `prepush-redline-check.sh` 的脚本环境变量（见 `scripts/README.md`），不是 `config.yaml` 键；0.9.2 的压缩行为与阈值不变。
6. **API 面：不变（仍 203 个操作），无新错误码 / 新权限档。** 仅 `info.version` → `0.9.3`。
7. **行为变化：**
   - **过期 sweep 可观测**：`ExpirationResult` 新增 `cascade_archived`（本轮经 lineage 级联归档的 `pattern` 子行数，取自 `LineageCascadeResult.archived`；缺失 / `None` / 非整数按 0），级联 `errors` 带 `parent id=<父id>: ` 前缀并入 `ExpirationResult.errors`（子归档失败仍带子 id；级联整体异常消息为 `cascade <reason> failed: <异常类型>: <消息>`）。
   - **级联整体异常不再吞成 `None`**：返回带 `errors` 的 `LineageCascadeResult`；`None` 只表示该 `reason` 不触发级联。主归档已提交、级联失败不回滚不阻塞不向上抛的语义不变。
   - **`memories` 非索引列写入不再重建 FTS**：`last_accessed` / `trust_score` / `confidence` / decay / feedback 的 UPDATE 不再触发 FTS delete+insert；改写五个索引列仍重建，检索结果不变（`UPDATE OF` 是语句级语义：把索引列 UPDATE 成相同值仍会触发）。
   - **红线全树审计覆盖面变大**：`--tree` 扫已跟踪文本文件至 16 MiB（二进制仅探头部 8 KiB 跳过）；超过 16 MiB 的文本仍会提示「跳过超大文本文件」。`--worktree` 里未跟踪文件的 1 MiB 阈值（`REDLINE_WT_MAX_BYTES`）不变。
   - **边界**：`cascade_archived` 只记级联实际归档数，`cascade_candidates` 仍是归档前看到的 active 子行数；级联失败不重试、退回下次 sweep / curator；doctor 修复仅测试侧，doctor 对外部检出无解释器时的降级行为不变。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.9.3；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   # 写侧自愈后确认触发器定义（只读查询）：
   sqlite3 /var/lib/shepherd/data/memory.db "SELECT name, sql FROM sqlite_master WHERE type='trigger' AND name='memories_au';"
   # 定向测试（不跑全量）：
   .venv/bin/python -m pytest tests/test_version_consistency.py \
     tests/test_api_contract_conformance.py tests/test_memory_expiration.py \
     tests/test_memory_lineage.py tests/test_memory_fact_store_schema.py \
     tests/test_install_doctor.py -q
   bash scripts/prepush-redline-check.sh --selftest
   ```

### 2.33 升级到 0.10.0

0.10.0 是 0.9.3 之上的**功能版本**，五项一次合入：**#610**（网关聊天回合建 turn-scoped `manual` 根 run 并绑定 subagent 上下文 —— 真实入站聊天（Feishu / Flute）每回合 create → claim → `run_context_scope` → `finish_attempt`，owner 只取网关校验后的发送者身份，`request_id=chat-turn:<turn_id>` 可重放，无身份 fail closed；cron 调度器绑定既有 `kind=cron` run 不另造根 run）、**#122**（执行 / 产物 / 投递三段独立记录 —— runtime 迁移 040：`cron_run_log` 8 列 + `cron_run_artifacts` + `cron_delivery_attempts` + `cron_wake_inbox.run_id`；`unknown` 先对账，`retry_delivery` 只重试交付不重跑、不动 `run_count` / 额度 / `next_run_at`；旧行不 backfill 交付状态）、**#121**（agent 侧受控 cron `validate` / `dry_run` / `run_once` —— `cron/preflight.py::validate_job()` 唯一预检源；`dry_run` 只有静态计划 + `unsupported`；`run_once` P0 审批 `cron.run_once` + `request_id` 幂等 + 手动不扣额度 / 不改控制态；SelfGuard 拦 `run-once` / `delivery-retry` / `delivery-reconcile`）、**#123**（误点策略 / 重叠 / 命名资源锁 / 抖动 / 受控并发 —— runtime 迁移 041：`cron_jobs` 6 策略列 + `cron_run_log` 4 槽位账列 + `cron_resource_locks`；默认值逐项等于旧行为；`misfire_policy=skip` 仅 `missed_count>1` 跳过；锁 TTL=`max(120, timeout+60)`；配置键 `tools.cron.max_concurrent_runs` 默认 1、1..16；**不实现 `replace`**）与 **#124**（可移植 cron 模板 —— runtime 迁移 042：`cron_template_proposals` + `cron_template_applications`；版本化 JSON bundle 白名单导出 / 敏感拒绝；`distribute` 只写提案不建任务；`adopt` 仅本地人类 CLI，SelfGuard 拦 `cron template adopt`；幂等 / orphan / `revision_conflict` / `superseded`；不新增 agent tool 动作）。**flow latest 仍 077、memory carrier 仍 077、升级支持基线仍 043**（0.2.0）；**runtime latest 039 → 040 → 041 → 042**（三个纯增量迁移）。完整说明见 [releases/v0.10.0.md](releases/v0.10.0.md)。

1. **升级支持窗口不变。** 仍支持从 **0.2.0 / schema 043** 起升级；0.9.3 = flow **077** / runtime **039**，0.10.0 = flow **077** / runtime **042**。043 / 049 两个冻结快照 → latest 的路径仍由 PR 门禁 `migration-window` 验证；`schema_baseline` 与冻结快照零改动。
2. **备份照旧。** 换包前备份 `runtime.db`、`flow.db`、`audit.db`（照常连同 `identity.db` / `memory.db`）；没有回滚迁移，备份是回滚路径（回滚 = 停进程 → 换回 0.9.3 包与备份，WAL 文件一并处理）。
3. **三个 runtime 迁移纯增量；旧 runtime.db 由 `cron/storage.py::ensure_schema()` 自愈。**
   - `040_cron_run_outcomes.sql`：`cron_run_log` 加 8 列（`owner` / `outcome_version` / `artifact_status` / `artifact_verified_at` / `delivery_status` / `delivery_error_code` / `delivery_error_summary` / `delivery_updated_at`）+ `cron_run_artifacts` + `cron_delivery_attempts` + `cron_wake_inbox.run_id` + 索引。
   - `041_cron_policies_and_locks.sql`：`cron_jobs` 加 6 策略列（默认逐项等于旧行为）+ `cron_run_log` 加 4 槽位账列 + `cron_resource_locks` + 三个 `idx_crlock_*` 索引。
   - `042_cron_templates.sql`：`cron_template_proposals` + `cron_template_applications` + 三个 `idx_ctp_*` / `idx_cta_*` 索引。
   - 三个迁移都只有 `ALTER TABLE … ADD COLUMN` / `CREATE TABLE` / `CREATE INDEX`，无 `UPDATE`、无回填、无 seed、无 CHECK；`runtime.db` 启动不跑 `MigrationRunner`，同一份 DDL 由 `cron/storage.py::ensure_schema()` 幂等自愈（`PRAGMA table_info` 补列 + `IF NOT EXISTS` 建表 / 索引），与迁移文件逐列同构由 `tests/test_migration_column_parity_guard.py` 钉住。
   - **旧行不 backfill 交付状态**：`cron_run_log` 旧行保持 `outcome_version=0`，读侧 `legacy=true`、产物 / 投递 `not_applicable`，`status=ok` 不会被推断成已交付。
   - 不占 flow / memory 迁移号（`migrations/` 最新仍是 077）。
4. **换包重启。** 重启网关 / 调度器与 API、MCP server 进程；`--check` / `/ready` 的 `version` 变为 `0.10.0`。
5. **配置面：唯一新键 `tools.cron.max_concurrent_runs`**（int，默认 **1**，范围 1..16，live，human）；默认 1 走原串行 tick。无新环境变量、无新 Python 依赖；`docs/design/configuration-facts.md` 随新键与行号漂移重新生成（`scripts/gen-config-table.py --check` 绿）。
6. **API 面：不变（仍 203 个操作），无新错误码 / 新权限档。** 仅 `info.version` → `0.10.0`；新增的 cron `validate` / `dry_run` / `run_once` 与 `template` 动作是 **agent tool / CLI**，不是 HTTP 操作。
7. **行为变化：**
   - **聊天回合多一条根 run**：每个真实入站聊天回合在 `flow.db.agent_runs` 写一条 `kind=manual` 根 run（+ 一个 attempt 与 create / claim / finish 事件）；聊天内调用 `subagent` 不再返回 `subagent_run_context_missing`。无发送者身份 fail closed（不建根 run、发 warning、聊天照常）；建 / 领根 run 失败降级为无上下文，不阻塞对话。
   - **cron 工具三动作**：`validate` / `dry_run` 只读无审批；`run_once` `RISK_RISKY_WRITE` + P0 审批、`request_id` 幂等、手动轮不扣额度 / 不改控制态；cron 唤起的 agent 调 `run_once` 返回 `recursion_denied`。
   - **SelfGuard 新增拦截**：agent terminal 调 `cron run-once` / `delivery-retry` / `delivery-reconcile` / `cron template adopt` 被拦；人类 shell 不受影响。
   - **cron 默认不变**：`catch_up_once`、无迟到窗口、`overlap_policy=queue`、`max_jitter_seconds=0`、无锁、并发 1；`show` / `list` 始终输出 `effective_policy`。
   - **模板只提案不激活**：`distribute` 只写 `cron_template_proposals`；`adopt` 必须显式 `--owner` / `--delivery-target`，经 `create_job` 既有闸门；跨实例模板不互斥。
8. **验证。**
   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
   # 期望 ready: true、version: 0.10.0；schema_baseline.state 为 fresh/supported、error_code 为空
   bash scripts/check-docs.sh .
   python3 scripts/adr.py check
   /opt/shepherd-flow/.venv/bin/python scripts/gen-config-table.py --check
   /opt/shepherd-flow/.venv/bin/python -m shepherd.locales check
   # 定向测试（不跑全量）：
   .venv/bin/python -m pytest tests/test_version_consistency.py \
     tests/test_api_contract_conformance.py tests/test_gateway_turn_root_run.py \
     tests/test_cron_run_outcomes.py tests/test_cron_preflight.py \
     tests/test_cron_policy.py tests/test_cron_resource_locks.py \
     tests/test_cron_scheduler_policies.py tests/test_cron_templates.py \
     tests/test_cron_agent_run_lifecycle.py \
     tests/test_migration_column_parity_guard.py -q
   bash scripts/prepush-redline-check.sh --tree
   ```

---

## 3. 用户、组与权限（照抄）

```bash
# 1) 两个组：写侧组（共用 flow.db / identity.db）、读侧组（API 自己）
sudo groupadd --system shepherd-flow
sudo groupadd --system shepherd-api

# 2) 读侧用户：系统账号、无登录 shell、无家目录
sudo useradd --system --gid shepherd-api --groups shepherd-flow \
     --no-create-home --home-dir /var/lib/shepherd-api --shell /usr/sbin/nologin shepherd-api

# 3) 数据目录与两个库（写侧属主，组可读）
sudo install -d -m 0750 -o shepherd -g shepherd-flow /var/lib/shepherd/data
sudo chown shepherd:shepherd-flow /var/lib/shepherd/data/flow.db /var/lib/shepherd/data/identity.db
sudo chmod 0640 /var/lib/shepherd/data/flow.db /var/lib/shepherd/data/identity.db
# 写侧正在跑时还有两份副文件（WAL 模式下读它们才看得到未 checkpoint 的内容）
sudo chmod 0640 /var/lib/shepherd/data/*.db-wal /var/lib/shepherd/data/*.db-shm 2>/dev/null || true
```

### 3.1 权限台账

| 路径 | 属主:组 | 模式 | API 用户 | 写侧用户 |
|---|---|---|---|---|
| `/var/lib/shepherd/data` | `shepherd:shepherd-flow` | `0750` | `r-x`（穿越 + 列目录） | `rwx` |
| `/var/lib/shepherd/data/flow.db` | `shepherd:shepherd-flow` | `0640` | `r--` | `rw-` |
| `/var/lib/shepherd/data/identity.db` | `shepherd:shepherd-flow` | `0640` | `r--`（认证要查账号） | `rw-` |
| `.../*.db-wal`、`.../*.db-shm` | `shepherd:shepherd-flow` | `0640` | `r--` | `rw-` |
| `/var/lib/shepherd-api` | `shepherd-api:shepherd-api` | `0750` | `rwx`（unit 的 `StateDirectory`） | 无 |
| `/var/lib/shepherd-api/api_audit.db` | `shepherd-api:shepherd-api` | `0600` | `rw-` | 无（要查证据用 `sudo`） |
| `/etc/shepherd/api.env` | `root:shepherd-api` | `0640` | `r--` | 无（写侧也不需要） |

### 3.2 `0640 / 0750` 为什么这样定

- **目录 0750**：组内可穿越、可列目录，但**不能创建文件**。API 用户因此不能在库里
  创建 `-shm` —— 这正是我们要的（它不该写任何东西）。
- **库 0640**：组（`shepherd-api` 在组里）能读，其他用户读不到。`0644` 是错的：
  等于把全部 Story / 权限数据给机器上任何账号。
- **`-wal` / `-shm` 也要 0640**：WAL 模式下的写入先落在 `-wal` 里，
  这两个文件由**写侧**创建，权限由创建者的 umask 决定。写侧必须 `umask 0027`
  （systemd 单元加 `UMask=0027`，手工跑就 `umask 0027`），否则它们会是 `0644`（多余暴露）。

**实测（本机复现，文件 0440 / 目录 0550，即无任何 w 位）**：

- 写侧连接在场（`-wal`、`-shm` 都在）⇒ `mode=ro` **能读**，且能读到 `-wal` 里还没
  checkpoint 的行（插入 50 行后读 50，追加 1 行后读 51）。
- 写侧一关闭（SQLite 删除 `-wal` / `-shm`）⇒ `mode=ro` 连接**能建立**，但第一条查询报
  `attempt to write a readonly database`（`SQLITE_READONLY_CANTINIT`）。
  **这是 WAL 的固有行为，不是权限配错了**；症状与修法见 §7 排障第 2 条。

所以「只读」不需要给 API 用户任何 w 位，但**代码侧**必须处理「没有副文件」的情形
（`mode=ro&immutable=1` 在本机实测可读且不会新建 `-shm`；`scripts/install.sh` 的
db doctor 已经用这个口径）。

---

## 4. 装服务

### 4.1 游标 HMAC 密钥

分页游标用 HMAC 签名。不配会用**进程内临时密钥** —— 重启后客户端手里的
`next_cursor` 全部失效（不报错，客户端从头取）。所以必须给一个稳定的：

```bash
sudo install -d -m 0750 /etc/shepherd
printf 'SHEPHERD_CURSOR_HMAC_KEY=%s\n' "$(openssl rand -hex 32)" \
  | sudo tee /etc/shepherd/api.env >/dev/null
sudo chown root:shepherd-api /etc/shepherd/api.env
sudo chmod 0640 /etc/shepherd/api.env
```

### 4.1.1 智能体自助注册（issuer 断言）密钥

`POST /v1/agent-enrollments`（见 [design/agent-enrollment.md](design/agent-enrollment.md)）
由受信任 issuer 用共享密钥签发短 TTL HS256 JWT 注册智能体。需要两个环境变量
（同一个 `api.env` 文件，权限同上；**密钥只在这里，不进日志/库/仓库**）：

```bash
# issuer → 允许的租户清单（与只读身份解析共用同一份；未配置 ⇒ 未知 issuer 一律 403）
SHEPHERD_IDENTITY_ISSUERS='{"workbench": ["acme"]}'
# "<issuer>:<tenant>" → secret 或 [新 secret, 旧 secret]（列表用于轮换）
SHEPHERD_AGENT_ENROLLMENT_SECRETS='{"workbench:acme": ["<current-secret>", "<previous-secret>"]}'
```

缺 `SHEPHERD_AGENT_ENROLLMENT_SECRETS`（或坏 JSON / 空对象 / 该 issuer:tenant 未配密钥）
⇒ 该入口整体 **fail closed**，返回 `503 enrollment_not_configured`，不影响其它接口。

**受众与换票（#93b）**：enrollment 返回的 bootstrap 凭据受众固定为
`shepherd-ownership-bootstrap`（不可通过环境变量覆盖），只被归属申请 POST、申请详情
GET（发起 agent 本人）与 `POST /v1/auth/agent-exchange` 三条路径接受；其它端点拿到它
一律 `401 unauthorized`（`details.reason=audience_mismatch`）。`POST /v1/auth/agent-exchange` 自己解析
bearer：接受 bootstrap（单次消费）或当前 `authz_revision` 的普通 agent 凭据，按当前
绑定 revision 铸一把短 TTL 内核受众票 —— 该票的 `aud` 就是服务端受众
`SHEPHERD_API_AUDIENCE`（缺省 `shepherd-kernel-api`），**两侧必须逐字相等**，
否则换到票也调不动其它接口。归属撤销（API 或 CLI `ownership revoke`，含 `--admin`）
会顺带吊销该 uid 名下未过期的 enrollment bootstrap 凭据。

> ⚠️ **写面要求**：该入口在一个事务里写 `identity.db`（建身份 + 映射）和 `flow.db`
> （铸 bootstrap 凭据）。当前 `api-render --writable` 只放开 `flow.db`、`identity.db`
> 仍 `ReadOnlyPaths`（§9.1 的「接口不能给自己铸凭据」纪律）—— 只有部署侧显式把
> `identity.db`（及其 `-wal`/`-shm`）纳入写面后，自助注册才可用；否则该入口会因只读
> 打开而失败。本仓库的默认单元渲染**未**放开这一项，部署者需自行评估后再改。

### 4.2 单元（**由生成器渲染**，不要手写）

单元与网关单元**同一个生成器**（`shepherd/deploy/service_unit.py`）。为什么不是仓库里
一个可复制的 `shepherd-api.service`：手写的 systemd 文件必然写死一个安装落点，装到别处
的机器就**直接起不来**（`systemd-analyze verify` 只会说 `Command … is not executable` ——
症状指向解释器，根因是「部署路径是常量」）。让落点成为**参数**，这类漂移才不可能发生
（与 `deploy/README.md` 里网关单元同一条理由）。

> 为什么不改成「单元里 `Environment=SHEPHERD_API_PYTHON=…` + `ExecStart=$SHEPHERD_API_PYTHON …`」：
> `systemd.service(5)` 规定 **ExecStart 的第一个参数（要执行的程序）不能是变量**。走环境变量
> 只能再套一层启动器，而启动器自己的路径又得写死（问题往后推一步），更麻烦的是「解释器
> 指错」会从*装之前 verify 就能发现*退化成*起服务时静默失败*。所以这里在**渲染时**把路径
> 钉成真值 —— verify 因此仍然是有效的闸门（详见 [ADR](ADR.md)）。

```bash
# 1) 先看会生成什么（不落盘）。这一步会跑「路径全部来自参数」的断言
.venv/bin/python -m shepherd.deploy.service_unit api-render \
    --repo /opt/shepherd-flow --venv /opt/shepherd-flow/.venv

# 2) 落盘 + daemon-reload（需 root）。幂等：内容相同 ⇒ 不动；与期望不同 ⇒ **不覆盖**
#    （判定为人手改过；确认后用 --force）。
sudo /opt/shepherd-flow/.venv/bin/python -m shepherd.deploy.service_unit api-install \
    --repo /opt/shepherd-flow --venv /opt/shepherd-flow/.venv \
    --user shepherd-api --read-group shepherd-flow \
    --data-dir /var/lib/shepherd --env-file /etc/shepherd/api.env

sudo systemctl enable --now shepherd-api.service
systemctl status shepherd-api.service --no-pager
journalctl -u shepherd-api.service -n 30 --no-pager
```

`api-install` 落盘前会核四件事，缺一件就 **exit 2 一次列全**（不进退避重试）：
代码目录在、解释器**能 `import shepherd`**、服务账号/组存在、数据目录存在。这些正是
「装了但起不来」的四种形态。

#### 路径如何改

**改路径 = 换参数重跑同一条命令**（不要手改 `/etc/systemd/system/shepherd-api.service`：
手改的那份会在下次 `--force` 时被覆盖，漂移只有出事那天才暴露）。

| 想改的 | 参数 | 默认 |
|---|---|---|
| 检出位置 / 解释器 | `--repo` / `--venv`（或直接 `--python`） | 框架根目录 / `<repo>/.venv` |
| 写侧数据落点（`flow.db` / `identity.db` 在它的 `data/` 下） | `--data-dir` | `/var/lib/shepherd` |
| 唯一可写落点（审计库在它里面） | `--state-name` | `shepherd-api` |
| 游标密钥等私有值的环境文件 | `--env-file` | `/etc/shepherd/api.env` |
| 监听地址 / 端口 / 受众 | `--host` / `--port` / `--audience` | `127.0.0.1` / `8767` / `shepherd-kernel-api` |
| 服务账号 / 主组 / 只读库组 | `--user` / `--group` / `--read-group` | `shepherd-api` / 同名 / `shepherd-flow` |
| 单元落点 | `--unit-dir` | `/etc/systemd/system`（系统级，需 root） |

> `--state-name` 只能是**名字**：实测 systemd 255 对 `StateDirectory=<绝对路径>` 会
> 「path is absolute, ignoring」。所以审计库固定落在 `/var/lib/<name>` 里；想挪出去只能
> 自己加 `ReadWritePaths=`，那等于扩大可写面 —— 本单元**刻意不给这个开关**。

改完（或排障时）用同一条断言自检，**可对已装文件跑**：

```bash
sudo /opt/shepherd-flow/.venv/bin/python -m shepherd.deploy.service_unit api-check \
    --repo /opt/shepherd-flow --venv /opt/shepherd-flow/.venv \
    --data-dir /var/lib/shepherd \
    --unit /etc/systemd/system/shepherd-api.service
# 期望：路径断言通过（exit 0）
```

它断言两件事：① 单元里**每个绝对路径**都由渲染参数派生（写死一条 ⇒ exit 2 并指出行号）；
② `ExecStart` / `WorkingDirectory` 确实是参数值（参数没流进文本也是失败）。

#### 为什么必须独立用户（`--user` 不是可选项）

`User=` / `Group=` / `SupplementaryGroups=` 是这套部署的**安全前提**，不是风格选项 ——
同用户下三条保证直接失效：写库自律退化成口头约定、只读面与铸凭据变成同一个人、
审计可写与领域只读无法分成两套权限。完整的五条理由见 [§1](#1-为什么必须独立-unix-用户)，
**上线前请读一遍**：`api-install` 会替你核对账号/组确实存在，但核不出「你为了省事改成
写侧账号」这种决定。

**为什么是系统级单元而不是 `--user`**：`--user` 单元跑的还是同一个 uid，
「独立用户」这个前提直接消失。同样，别用 `User=` 指向写侧账号做「临时上线」。

单元里的几个关键取舍：

- `ExecStartPre=... --check`：库读不到或迁移没跑完就**不起服务**（宁可没有服务，
  也不要一个 `/ready` 一直 503 的半残服务）。反复起不来时 systemd 会因
  `StartLimitBurst` 停在 failed —— 先 `--check` 找原因，修完 `systemctl reset-failed`。
- `StateDirectory=shepherd-api`：`/var/lib/shepherd-api` 由 systemd 建（0750，属主对），
  是**唯一**可写落点。`SHEPHERD_API_AUDIT_DB` 必须指在它里面（不配会退回
  `$SHEPHERD_HOME/data/` —— 那里对 API 用户只读，审计静默降级为 WARNING）。
- `ReadOnlyPaths=/var/lib/shepherd` + `ProtectSystem=strict`：除审计库外全盘只读，
  代码目录也读不到写句柄。
- `Environment=PYTHONDONTWRITEBYTECODE=1`：代码目录只读，别让解释器去 `.pyc` 上试写。
- `UMask=0077`：本进程只产出一个文件（审计库，里面有 uid），不对任何人开放。
- `ProtectHome=yes`：写侧家目录（飞书/模型密钥、Profile、SOUL、会话库）**根本不在**
  API 进程的可见范围里 —— 这也意味着 `identity.db` 不能留在家目录，必须在
  `/var/lib/shepherd`（见 §3）。

---

## 5. 装反代

```bash
sudo install -m 0644 deploy/nginx-shepherd-api.conf /etc/nginx/conf.d/shepherd-api.conf
sudo vi /etc/nginx/conf.d/shepherd-api.conf     # 把 192.0.2.10 换成内网地址
sudo nginx -t && sudo systemctl reload nginx
```

- 文件里有 `map` / `limit_req_zone` / `upstream` —— 只能出现在 `http` 上下文，
  所以落点是 `conf.d/`（或 `sites-enabled/`），**不要**塞进 `server` 块。
- **为什么不用 `0.0.0.0`**：这个面没有 TLS、没有 2FA，暴露面越小越好；
  内网地址 + 防火墙（只放调用方网段）。
- **限流**：读 60 次/分、写 20 次/分，按客户端 IP 分桶。非 `GET/HEAD` 先在
  `location /` 里 `rewrite` 到内部前缀 `/__write/`（写桶），上游看到的路径不变
  （`internal` 挡住外部直接访问该前缀）。只读面下上游对非 GET 只回 405，但限额先兜住 ——
  将来加写接口时这层不用改。
- **429 也是信封形状**（`code=rate_limited`，与 `api/errors.py` 同形）。它是 nginx
  自己出的（上游根本没被调用），`request_id` 来自同一个变量，与响应头逐字相同。
- **`X-Request-Id` 透传**：客户端带的（1–128 字符、字符集 `[A-Za-z0-9_.:-]`）原样上行并回写；
  缺失或不合规时由 nginx 生成 32 位十六进制。判据与 `api/app.py` 的 `_request_id` 一致，
  所以**响应头里的 id 与响应体里的 `request_id` 永远相同**。

---

## 6. 验证（可照抄）

先铸一把凭据（写侧身份；明文只在本次输出里出现一次）。`uid` 必须是**身份账本里
status=active 的账号**，先列出来挑一个：

```bash
sudo -u shepherd sqlite3 -readonly /var/lib/shepherd/data/identity.db \
  "SELECT uid, kind, status FROM identities WHERE status='active' LIMIT 5;"
```

```bash
# CLI（一条命令，明文只输出一次；owner-uid 是验收独立性判据的责任主体）
sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -m shepherd.flow.credentials mint \
  --db /var/lib/shepherd/data/flow.db --uid "<uid>" --owner-uid "<责任主体uid>" \
  --aud shepherd-kernel-api --label curl-once

# 或 Python（同一套函数）
sudo -u shepherd /opt/shepherd-flow/.venv/bin/python - <<'PY'
from shepherd.flow import credentials
conn = credentials.connect_for_write("/var/lib/shepherd/data/flow.db")
print(credentials.mint_key(conn, uid="<uid>", owner_uid="<责任主体uid>",
                           aud="shepherd-kernel-api", label="curl-once"))
conn.commit(); conn.close()
PY
```

🔴 **`owner_uid` 必给**：生产 `flow.db` 没有 `accounts` 表，责任主体只记在凭据行上。
不给的话令牌能过认证，但建验收 / 落结论会 `403 owner_unknown`（
`python -m shepherd.api --check` 的 `warnings` 会点名这些 uid）。

**门户换票例外（自动记归属）**：`POST /v1/auth/exchange` 铸出的人类短票会显式写
`owner_uid` —— 已登记非空归属（如运营手工登记的组织代管）则**沿用**，未登记则记
**自身**（`owner_uid = uid`，人 = 自承担）。手工 `mint` 的人类/app 凭据仍然
「不猜归属、空就是空」（fail closed），只有门户换票走这条缺省；
`--check` 的归属体检只对「active 且未过期、且同 uid 没有非空 owner 行」的凭据报缺。

**认证的三级判定会查账号**（`identities` → `accounts` → 内核身份账本）。三处都查不到
⇒ `unauthorized`（fail closed，理由 `账号不在账上`）；查到了但 `status` 不是 active
⇒ `account_disabled`。所以两件事必须同时成立，缺一就是 401：

1. 铸凭据时用的 `uid` 在账本里且 active；
2. **服务进程**能把账本读到 —— unit 的 `SHEPHERD_IDENTITY_DB` 指向它（§4.2）。

本机实测：同一个 schema 齐备的库，`uid` 不在账上 → `/v1/projects` 401；
换成账本里 active 的 uid → 200（`{"items":[],"next_cursor":null}`）。

```bash
# 1) 以 API 用户做就绪自检（同时证明「它读得到库」）
sudo -u shepherd-api /opt/shepherd-flow/.venv/bin/python -m shepherd.api --check
#    期望：{"basis":"ledger","database":true,"readonly":true,"missing":[],"missing_migrations":[],
#           "ready":true,"service":"shepherd-api","version":"0.4.3"}  退出码 0

# 2) 存活 / 就绪
curl -s http://127.0.0.1:8767/health; echo
curl -s http://127.0.0.1:8767/ready;  echo

# 3) 无凭据 => 401 信封
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8767/v1/projects

# 4) 带凭据 => 200（把 <token> 换成上一步的明文）
curl -s -H "Authorization: Bearer <token>" http://127.0.0.1:8767/v1/projects

# 5) 只读面：非 GET => 405 信封（details.read_only=true）
curl -s -o /dev/null -w '%{http_code}\n' -X POST http://127.0.0.1:8767/v1/projects

# 6) 经 nginx（换成你的内网地址）；-D 看响应头里的 X-Request-Id
curl -s -D - -H "Authorization: Bearer <token>" http://<内网地址>:8080/v1/projects -o /dev/null
```

**审计链路自测**（拒绝必须落账，且落的是真实原因）：

```bash
# 用一个「不是成员的 project id」打一次项目级读 —— 对外 404，审计里应是 403
curl -s -o /dev/null -w '%{http_code}\n' \
  -H "Authorization: Bearer <token>" http://127.0.0.1:8767/v1/projects/<别的项目>/stories

sudo -u shepherd-api sqlite3 -readonly /var/lib/shepherd-api/api_audit.db \
  "SELECT id, action, resource_id, actor_uid, json_extract(payload_json,'$.code'), request_id
     FROM domain_events ORDER BY id DESC LIMIT 5;"
```

期望一行 `read.denied | <project> | <uid> | forbidden_project | <request-id>`。
审计写不进去时**响应不变**（仍然 404，设计如此：审计失败不得把 404 变成 500），
只在 journal 留 `[api][audit][WARN]` —— 所以这一步要真的跑，别只看 `/ready`。

**写侧同样落账**（`action=write.denied`，资源是路径里的主资源 id）：

```bash
# 同一个「不是成员」的账号去打写接口（claim）—— 对外 404，审计里应是 403 + 真实原因
curl -s -o /dev/null -w '%{http_code}\n' -X POST \
  -H "Authorization: Bearer ***" -H 'Content-Type: application/json' \
  -d '{"lease_seconds":120}' \
  http://127.0.0.1:8767/v1/tasks/<别人的任务>/claims

sudo -u shepherd-api sqlite3 -readonly /var/lib/shepherd-api/api_audit.db \
  "SELECT id, action, resource_type, resource_id, actor_uid,
          json_extract(payload_json,'$.code'), json_extract(payload_json,'$.level'), request_id
     FROM domain_events ORDER BY id DESC LIMIT 5;"
```

期望一行 `write.denied | task | <task-id> | <uid> | forbidden_project | project_authorized | <request-id>`。
覆盖全部写操作（claim / release / start_run / heartbeat / block / stop-* /
delivery / acceptance / verdict / reassign / decline）—— 记账点在
`ApiApp._command_response`（**唯一**一条写侧路径），不是各 handler 自己补。
业务冲突（409）与「资源不存在」（404 `task_not_found`）**不记**：账本只记拒绝，
不记「没东西」。

---

## 7. `/health` 与 `/ready` 的判据与排障

| 端点 | 判据 | 注意 |
|---|---|---|
| `/health` | 进程能应答（**不碰库**，恒 200） | 200 只证明「线程活着」，不证明能服务 |
| `/ready` | 库能只读打开 **且** 读面齐全 **且** 迁移已应用 | 任一不成立 ⇒ 503，body 里逐项说明 |

`/ready` 的字段含义：

- `database` —— 能不能打开 `flow.db`（不存在 / 权限 / 目录穿越都会是 `false`）
- `readonly` —— 是不是**严格**只读（`mode=ro`）。`false` = 回退到了 `mode=rw` + `query_only`
- `basis` —— `ledger`（按迁移账本判定）/ `surface`（账本表不存在，按读面判定）
- `missing` —— `table:xxx` / `column:table.col` 缺什么
- `missing_migrations` —— 本包携带、库里没应用的迁移号（只从 23 起算）
- `schema_baseline` —— flow.db 迁移支持基线摘要：`state`（`fresh` / `supported` / `unsupported` / `unknown`）、`reason`、`baseline_version`（43）、`upgradable`
- `error_code` —— 稳定错误码；低于支持基线或无法判定时为 `schema_unsupported`（其余情况为空串）
- `details` —— `error_code` 的机器可读事实：`baseline_version` / `detected` / `reason` / `upgrade_hint`（不含库路径与凭据）
- `ready` —— 以上全过（含基线检查；`unsupported` / `unknown` 一律 `false`）

### 排障路径

1. **503 且 `database: false`**
   - 路径写错：`sudo -u shepherd-api test -r /var/lib/shepherd/data/flow.db && echo readable`
   - 目录穿越失败（某一级缺 `x`）：`namei -l /var/lib/shepherd/data/flow.db`
   - 组没挂上：`id shepherd-api`（应含 `shepherd-flow`），`ls -l` 看库的组
   - SELinux/AppArmor 拦了：`journalctl -k | tail -20`、`ausearch -m avc -ts recent`（装了 auditd 才有）

2. **写侧空闲 ⇒ 全盘不可读（当前代码的已知缺口，**上线前必须确认**）**
   症状（本机实测，真 schema 库 + 无 w 位 + 写侧没有打开连接）：

   - `/health` **200**（它不碰库，说明进程是活的）；
   - `/ready` **503**，`database: true`、`readonly: true`，但 `missing` 把
     `projects / project_members / issues / …` 七张表**全列了一遍**，
     `missing_migrations: []`、`basis: surface`；
   - 带凭据的读接口 **500** `internal_error`，`details.reason=OperationalError`。

   **别按「迁移没跑完」去查** —— 库是对的。根因是 WAL：`connect_readonly()` 用
   `mode=ro`，写侧一空闲 SQLite 就把 `-wal`/`-shm` 删掉，只读连接随后第一条查询报
   `attempt to write a readonly database`（`SQLITE_READONLY_CANTINIT`）。
   判定方法（一眼分真假）：

   ```bash
   ls -l /var/lib/shepherd/data/flow.db*     # 没有 -wal / -shm ⇒ 就是这个坑
   ```

   让一个写侧连接在场，症状立刻消失（同库同权限，`/ready` 变 200、`basis: ledger`）。

   **正确修法（代码侧，不属本部署件）**：`shepherd/api/db.py::connect_readonly()`
   在「没有 `-wal`」时应改用 `mode=ro&immutable=1`（本机实测：可读、且不会新建 `-shm`；
   `scripts/install.sh` 的 db doctor 已是这个口径），或在 `mode=ro` 首查失败后回退。
   **在修复落地前不要把这套服务接生产流量**。
   只想先验证链路（临时、不要长期用）：由写侧常驻一个持有连接的进程，例如

   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'import sqlite3, time; c = sqlite3.connect("/var/lib/shepherd/data/flow.db"); \
      c.execute("PRAGMA journal_mode=WAL"); c.execute("SELECT 1 FROM issues").fetchone(); \
      time.sleep(86400)'
   ```

   代价：`-wal` 会长留（写侧自动 checkpoint 仍在跑，但库目录多两个文件），
   且它一死接口就又全 500 —— 所以它只是取证/联调手段，不是运维方案。

3. **`readonly: false`**
   库层回退到了 `mode=rw`（`db.connect_readonly()` 的第二条路）。两种可能，先分清：

   - **API 用户对库/目录有写位** ⇒ 权限面松了。回去核 §3.1 的台账，
     常见原因是「为了修上一个问题，顺手给 API 用户开了写权限」。
   - **`-wal`/`-shm` 不在、而 API 用户恰好有写位** ⇒ 它替写侧新建了副文件。
     同样是权限配错（API 不该能建文件），按 §3 收紧。

   两种情况都要修成「`readonly: true`」，不接受 `false`。

4. **`ready: false` + `missing: [...]` 或 `missing_migrations: [23,…]`**
   （且 `-wal`/`-shm` 在场，排除第 2 条之后）读面缺表/缺列 = 迁移没跑完。
   在**写侧**补：

   ```bash
   sudo -u shepherd /opt/shepherd-flow/.venv/bin/python -c \
     'from shepherd.migration_runner import MigrationRunner; MigrationRunner("/var/lib/shepherd/data/flow.db").run_all()'
   ```

   （`python -m shepherd.migration_runner` 不可用 —— 该模块没有 `__main__`。）
   API 侧不要做任何写动作。

5. **`basis: "surface"`**
   迁移账本表 `schema_version` 不存在（存量库）。此时按读面判定，`ready` 可能为 true；
   但「迁移到哪一版」无从判断 —— 在写侧补齐账本（第 4 条同一条命令）后
   `basis` 才会是 `ledger`。

6. **`/ready` 200，接口却 401**
   凭据面问题，`details.reason` 直接说卡在哪一级：`missing_credentials`（没带 Bearer）、
   `unknown_key`（不是这个库铸的）、`key_revoked`、`token_expired`（含授权纪元抬高）、
   `audience_mismatch`（两侧 `aud` 不逐字相等）、账号不在账上/停用（fail closed）。
   **账号这一级最常见的原因是 `SHEPHERD_IDENTITY_DB` 没指对**（指到了空位置 ⇒
   账号查不到 ⇒ 全 401），先 `sudo -u shepherd-api test -r /var/lib/shepherd/data/identity.db`。

7. **审计查不到东西**
   先确认 `SHEPHERD_API_AUDIT_DB` 指向 StateDirectory 里的路径（不配的话默认落在
   `$SHEPHERD_HOME/data/` —— 那里对 API 用户只读，审计会以 WARNING 静默降级）。
   再 `journalctl -u shepherd-api | grep '\[api\]\[audit\]\[WARN\]'`。

8. **单元反复起不来**
   `StartLimitBurst` 用尽后 systemd 不再重启：先看
   `journalctl -u shepherd-api -n 50`（`ExecStartPre` 会把 `--check` 的 JSON 打出来），
   修完 `sudo systemctl reset-failed shepherd-api.service` 再 `start`。
   若是**路径问题**（换了检出/venv/数据目录），别手改单元：按 §4.2 换参数重跑
   `api-install`（`--force` 覆盖），再用 `api-check --unit …` 确认单元与参数同源。

---

## 8. 回滚

顺序是**先摘入口、再停进程**，避免一段 5xx 窗口：

```bash
# 1) 摘掉外部入口
sudo rm /etc/nginx/conf.d/shepherd-api.conf
sudo nginx -t && sudo systemctl reload nginx

# 2) 停服务、取消开机启动
sudo systemctl disable --now shepherd-api.service
sudo systemctl status shepherd-api.service --no-pager   # 期望 inactive (dead)

# 3) 移除单元
sudo rm /etc/systemd/system/shepherd-api.service
sudo systemctl daemon-reload

# 4) 确认端口没人听
ss -ltnp | grep 8767 || echo "8767 已无监听"
```

- **保留** `/var/lib/shepherd-api/api_audit.db` —— 拒绝审计是运行证据，不是垃圾。
  确认不再需要后再 `sudo rm -rf /var/lib/shepherd-api`。
- **保留** `flow.db` 与 023–025 迁移：它们是纯增量的，写侧照常工作；**迁移不回退**。
- `identity.db` 内容不动（部署只加了组读位 `0640`）；确认要收紧就
  `sudo chmod 0600 /var/lib/shepherd/data/identity.db`。
- 用户/组保留（删用户会让文件失去属主语义）。确认这台机器不再部署这个服务后，
  再 `sudo userdel shepherd-api && sudo groupdel shepherd-api`（先归档审计库）。
- `/etc/shepherd/api.env` 可以直接删（密钥随服务一起作废）；若客户端手里有游标，
  换密钥后它们会失效，客户端会从第一页重新取（不会报错）。

---

## 9. 已知边界

- **⚠️ 写侧空闲时接口不可用（代码侧缺口，先修再上线）**：`connect_readonly()` 只走
  `mode=ro`，没有「无 `-wal` 时改 `immutable=1`」的回退 ⇒ 写侧不开连接时 `/ready` 503、
  读接口 500。症状、判定、修法与临时手段见 §7 排障第 2 条。**这一条是本套部署件的上线前置条件**。
- **只读**：写接口尚未实现，非 `GET/HEAD` 一律 405（`invalid_argument` +
  `details.reason=method_not_allowed`、`details.read_only=true`）。
- **认证要求账号在账上**：`identity.db`（`identities` / `accounts`）里没有的 uid 一律 401，
  即使凭据本身是有效的 —— 这是 fail closed 的设计，不是 bug（§6）。
- **无 TLS**：只允许内网；对外必须再套一层 TLS 终结。
- **限流是 nginx 内存桶**：`reload`/重启后清零；多实例不共享计数。
- **`/ready` 不检查审计库可写性**：审计失败只降级为 WARNING（§6 的自测是唯一验证手段）。
- **单进程线程模型**：`ThreadingHTTPServer`，每请求一条只读连接；读够用，不是高吞吐网关。
- **未设 `IPAddressDeny/Allow`**：部分内核上不可用会让单元起不来，需要时自行写 drop-in。
- **游标密钥只在环境文件里**：换密钥 ⇒ 所有客户端游标失效（静默从头取）。
- **没有 `local_ms` 之外的时间兜底**：库里的 `*_at` 文本按本地时区解析（`db.py` 的
  `local_ms`）；机器时区变了，`*_at_ms` 的绝对值会跟着变。
- **自助注册入口需要 `identity.db` 可写**：`POST /v1/agent-enrollments` 写身份账本，
  默认 `--writable` 单元仍把 `identity.db` 置为只读（§4.1.1 的写面提示）；未放开时该
  入口不可用，其它接口不受影响。重放拒绝（`jti` 缓存）是**进程内**实现：多 worker /
  多实例横向扩展时需要粘滞会话或共享存储，单进程语义是明确的。
- **换票与撤销回收需要 `flow.db` 可写、`identity.db` 可读**：`POST /v1/auth/agent-exchange`
  会消费 bootstrap 凭据并铸造短票（写 `agent_keys`），撤销归属时 API 侧也会顺带吊销
  enrollment bootstrap（写 `agent_keys`）。只读部署（默认 `api-render`）下这两个写动作
  在 `flow.db` 只读连接上会失败 —— 与自助注册同一类写面前提，部署侧需显式评估后再放开。

---

## 10. 验证方式（自动化）

```bash
# 只读接口本身（13 用例：跨项目探测 + 分页并发）
python -m pytest tests/test_api_auth.py tests/test_api_reads.py -q

# 单元契约（生成器：路径参数化 / 零写死 / 安全面不丢 / 幂等 / verify）
python -m pytest tests/test_api_unit.py -q

# 单元语法：先按**本机路径**渲染一份再校验（交付件里没有落点 ⇒ 不再需要 sed 替换）
.venv/bin/python -m shepherd.deploy.service_unit api-render --repo "$PWD" --venv "$PWD/.venv" \
    > /tmp/shepherd-api-verify.service
systemd-analyze verify /tmp/shepherd-api-verify.service                    # 期望：零报错
systemd-analyze security --offline=true /tmp/shepherd-api-verify.service   # 期望 1.9 OK

# 路径断言：生成物里不得出现写死的安装路径（已装单元也能校验：--unit <路径>）
.venv/bin/python -m shepherd.deploy.service_unit api-check --repo "$PWD" --venv "$PWD/.venv"
grep -rn "/opt/shepherd-flow" deploy/ || echo "零命中"

# 反代语法（已装到 conf.d 之后，本机直接测）
sudo nginx -t

# 还没装也能测：拷到临时前缀，只换 listen 与日志路径（不改交付件）
T=$(mktemp -d) && mkdir -p "$T/logs" "$T/conf"
sed -e 's#listen 192.0.2.10:8080#listen 127.0.0.1:18080#' \
    -e "s#/var/log/nginx#$T/logs#g" \
    deploy/nginx-shepherd-api.conf > "$T/conf/shepherd-api.conf"
printf 'pid %s/nginx.pid;\nerror_log %s/logs/error.log;\nevents {}\nhttp { access_log off; include %s/conf/shepherd-api.conf; }\n' \
  "$T" "$T" "$T" > "$T/nginx.conf"
nginx -t -p "$T" -c "$T/nginx.conf"

# 红线：不写 home 绝对路径（模式本身不自我命中）
grep -rnE '/(home|Users)/[a-z]' deploy/ docs/api-deploy.md && echo "发现 home 路径，需改写" || echo "零命中"
```

### 本机实测记录（交付时跑的，不是推测）

| 项 | 命令/手段 | 结果 |
|---|---|---|
| 单元渲染（非 /opt 落点） | `api-render --repo $PWD --venv $PWD/.venv`（校验机上的检出不在 /opt） | exit 0，`WorkingDirectory` / `ExecStart` 全部跟着 `--repo` 走 |
| 单元语法 | 上面渲染出的单元 → `systemd-analyze verify` | 零报错（3b 的 `Command /opt/…/python is not executable` 已消失） |
| 单元安全分 | `systemd-analyze security --offline=true`（同一份渲染物） | `1.9 OK`（与 3b 一致，安全面未退化） |
| 路径断言 | `api-check`（生成物）＋ 故意注入一条 `/opt/…` 的副本 | 前者 exit 0；后者 exit 2 并指出行号 |
| `deploy/` 写死落点 | `grep -rn "/opt/shepherd-flow" deploy/` | 零命中 |
| 反代语法 | 临时前缀 `nginx -t`（nginx 1.24.0） | `syntax is ok` |
| 反代行为 | 临时 nginx + 真 API，60 次快速 GET | 32×200 后 429，body `code=rate_limited`，`X-Request-Id` 与 body `request_id` 逐字相同 |
| 写桶 | 20 次快速 POST | 6×405 后 429（`burst=5`，写桶 20r/m） |
| `X-Request-Id` 透传 | 合规 id 原样回写；`bad id !!` 被换成 32 位十六进制 | 与 body 一致 |
| 405 | `POST /v1/projects` | 405 + `details.reason=method_not_allowed, read_only=true` |
| 只读可行性 | 0440 文件 / 0550 目录 + 写侧在场 | `mode=ro` 读到未 checkpoint 的行（50 → 51） |
| 写侧空闲 | 同上，写侧关闭（`-wal`/`-shm` 消失） | `/ready` 503（`missing` 列全部表）、读接口 500 `OperationalError` ⇒ §7 排障第 2 条 的缺口 |
| 只读替代口径 | `mode=ro&immutable=1`，无 `-wal` | 读得到（30 行），且不新建 `-shm` |
| 账号账本 | `SHEPHERD_IDENTITY_DB` 指向真身份库 + active uid | `/v1/projects` 200；换未登记 uid ⇒ 401 |

---

## 9. 可写形态（`--writable`）：给外部团队调写接口时

前面 1–8 节讲的是**只读**形态 —— 那是对外推荐形态，能读不能写。当外部智能体团队
（如外部工作台）需要走 HTTP 做领取 / 交付 / 验收时，用同一份生成器加 `--writable`：

```bash
python -m shepherd.deploy.service_unit api-render  --repo <代码目录> --venv <venv> --writable
python -m shepherd.deploy.service_unit api-install --repo <代码目录> --venv <venv> --writable  # 需 root
```

### 9.1 写面只有一处：`flow.db`

- `ReadWritePaths=<data>/flow.db` 以及 `-wal` / `-shm` 两个副文件（`-` 前缀允许启动时尚不存在）
- `ReadOnlyPaths=<data>/identity.db` —— **身份账本仍然只读**
- 其余的 `ProtectSystem=strict` 全部保留；`ReadWritePaths=<data_dir>`（整个目录）是**禁止**的，
  测试 `test_render_writable_surface_is_flow_db_only` 会把这类改动判红

为什么 identity.db 一定要只读：能写身份账本的接口进程等于**能给自己铸凭据**，
「接口」与「铸凭据」必须留给不同主体（§1 的同一条理由）。

> 📌 **0.9.1 的三条开通 / key 端点与此的关系**（[api-deploy.md §2.30](#230-升级到-091)）：`POST /v1/agents/{agentUid}/keys` 只写 `flow.db` ⇒ 可写形态可用；`POST /v1/identities` 与 `POST /v1/agents/{agentUid}/keys/rotate` 还要写 `identity.db` ⇒ **可写形态默认也仍不可用**（`identity.db` 在 `ReadOnlyPaths` 里），需部署侧显式放开并自行评估（与 §4.1.1 `POST /v1/agent-enrollments` 同款要求）。

### 9.2 三个必须同时满足的前置条件

1. `flow.db` 的文件模式是 `0640`，属组为 `--read-group`（缺省 `shepherd-flow`），
   服务账号通过 `SupplementaryGroups=` 拿到组写权限
2. **可写形态的 `UMask` 是 `0007`，不是 `0077`** —— 接口进程新建的 `-wal` 必须让写侧
   （另一个用户）也能读写；`0077` 会让写侧随后打不开库
3. 数据落在 `/home` 下时 `--protect-home read-only`（缺省 `yes` 会把整个 `/home` 藏起来，
   服务起不来）；写面此时完全由 `ReadWritePaths` 决定

### 9.3 与只读形态的差别（一眼能看出）

- `Description` 从 `read-only API` 变成 `read + write: flow.db`
- 多出三行 `ReadWritePaths`（flow.db / -wal / -shm）与一行 `ReadOnlyPaths`（identity.db）
- `UMask` 从 `0077` 变 `0007`
- 其余（用户隔离、`ProtectSystem=strict`、`ExecStartPre=--check`、限流、审计）逐字相同

### 9.4 验收（装完必跑）

```bash
systemctl status shepherd-api --no-pager | head -5
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8767/ready     # 期望 200
# 写面证明：用一把真凭据 claim 一个任务（见 scripts/smoke_api.py 的调用序列）
```

只读形态下 `POST /v1/projects` 会回 `405 details.reason=method_not_allowed, read_only=true`；
可写形态下同样是 404（路由不存在），但**claims / deliveries / acceptances 这条链必须能写通** ——
否则就是权限没配好（`attempt to write a readonly database`）。

### 9.5 实机踩到的两个坑（装完才发现，写下来省下一次）

1. **`identity.db` 的 `-wal` / `-shm` 也要对服务用户可读**：认证要读账号，只读打开 WAL 库
   仍然需要 `-shm` 可读写。若这两个副文件是 `0600` 直属写侧用户，接口侧会读不到账号，
   症状是**凭据刚铸好、请求一律 401 `unauthorized`**（日志里没有任何报错）。
   最省事的解法是让服务用户与写侧同一个 unix 用户（写面仍由 `ReadOnlyPaths` 收住），
   次选是保证 `-wal/-shm` 对服务用户可读写。
2. **单元换参数后必须确认真的换了进程**：`systemctl restart` 失败会被 StartLimit 挡住，
   老进程继续在跑，于是「改了没生效」。判定方法是 `systemctl show -p MainPID -p
   ExecMainStartTimestamp`，时间戳必须是刚才。

---

## 11. MCP 客户端（0.2）：新增依赖、配置与凭据

0.2 起智能体可作为 MCP Client 连接外部 MCP Server（设计见 [design/mcp-client.md](design/mcp-client.md)）。
本节只讲部署面要跟着做/注意的事，**只读 API 服务本身不需要配置 MCP**（`shepherd-api` 不装配工具面）。

### 11.1 新增核心依赖

- `pyproject.toml` 的依赖里新增了 `mcp==2.0.0`（**核心依赖**，不是 optional extra）。
  从源码装 venv（`pip install -e .`）会自动装上；**打包 / 内置运行时（bundled runtime）
  必须把 `mcp` 发行版及其依赖闭包一起带上** —— 漏带时配了 `mcp.servers` 的 Profile 会拿到
  显式 `MCPUnavailableError`（不静默降级，也不会崩 agent turn）。
- SDK 是**延迟导入**：进程启动、无 MCP 配置的 Profile、只读 API 进程都不 import `mcp`；
  第一次真正建连才 import。

### 11.2 新增配置（per-profile，全缺省关闭）

- `profile.yaml` 的 `mcp` 块：`servers.<name>`（stdio 的 `command`/`args`/`env`/`cwd`，
  或 HTTP 的 `url`/`headers`；`transport` 缺省按 command/url 推断）、
  `mcp.idle_timeout_seconds`（缺省 300）、`mcp.connect_timeout_seconds`（缺省 30）。
- 字段清单与缺省值以生成物 [design/configuration-facts.md](design/configuration-facts.md) 为准
  （`python3 scripts/gen-config-table.py` 重新生成；`tests/test_config_facts_table.py` 钉同步）。
- **凭据只写 `${VAR}` 引用**，值放 `shared.env` → `profiles/<id>/profile.env` → 进程环境
  （与 systemd `EnvironmentFile=` 同序，后者覆盖前者）；`env`/`headers` 里的凭据型键写
  字面量会被 `profile validate` 以 `MCP_CONFIG_INVALID` 拒绝。
- `enabled: false` 的 server 不连接、不插值、不注册；`mcp.servers` 为空 ⇒ 与 v0.1.4 行为逐字一致。
- 启动不建连接：只有智能体首次需要 MCP 工具、或调用已缓存的 MCP 工具时才建连；run 期间
  持有租约保活，run 结束且无租约时按 `idle_timeout_seconds` 关闭（长任务不会被 idle 关掉）。
- **出网面**：HTTP/SSE 型 server 需要运行进程能访问配置的端点；stdio 型 server 以智能体
  用户身份起子进程，子进程环境只含 SDK 白名单继承变量 + 配置的 `env`（不透传整个环境）。

### 11.3 OAuth 与敏感落盘文件

- `auth: oauth` 的 HTTP server 把令牌与客户端注册信息存在
  `$SHEPHERD_HOME/mcp-oauth/<profile>/<server>.json`（目录 `0700` / 文件 `0600`，原子写）。
  这是**敏感凭据文件**：与 `.env` 同级对待（备份访问控制、轮换时删旧文件）。
- 非交互环境（无 TTY 的 systemd 服务）且无缓存令牌 ⇒ 显式 `MCPOAuthError` 失败，不挂起；
  需要无 TTY 完成一次授权时用行为开关 `SHEPHERD_MCP_OAUTH_INTERACTIVE=1`
  （放 systemd `Environment=` 或手工运行一次授权后令牌即落盘，之后可无交互刷新）。

### 11.4 部署后验证（定向，不跑全量）

```bash
python -m compileall -q src
pytest tests/test_mcp_client_e2e.py tests/test_mcp_client_transports.py \
       tests/test_mcp_client_oauth.py tests/test_config_facts_table.py -q
bash scripts/check-docs.sh . 
```

---

## 12. 拒绝审计（0.8.2 · #541）：`api_rejections` 表与读面

> 设计 · Design: `docs/design/issue-assigned-and-request-audit.md` §2.3–§2.7。

### 12.1 两张表、两种生命周期（同一个 `api_audit.db`）

- `domain_events`（既有，**未改**）：身份 / 角色族拒绝（`write.denied` / `read.denied`，
  404 `project_hidden` / 403 `forbidden_role` 等），带 `trg_de_no_update` /
  `trg_de_no_delete`，**追加写、删不掉**。
- `api_rejections`（新增）：**已认证写请求**被业务规则拒绝的 4xx（400 / 403 / 404 /
  409 / 412 / 415 / 422），**不带** `audit_details.reason`（身份 / 角色族不进本表 ⇒ 无重复）。
  不记 401、未路由 404/405、5xx、读请求 4xx。**没有 DELETE 触发器** —— 按 TTL / 行上限
  清理是它的设计前提。
- 库仍是 `SHEPHERD_API_AUDIT_DB`（缺省 `$SHEPHERD_HOME/api_audit.db`，0600）。**不写 flow.db**
  —— 只读部署形态（API 用户只读 `flow.db`）下仍然工作。
- 一行 = 列 + `details`（白名单标量：`reason` / `field` / `expected_revision` /
  `current_revision` / `current_fence` / `task_id` / `issue_id` / `allowed` / `hint`；
  序列化 > 1024 字符截断并加 `"truncated": true`）。**不存**请求体 / 凭据 / 响应体。
  `endpoint` 是路由模板（如 `/v1/tasks/{taskId}/claims`），`resource_id` 才是具体 id。

### 12.2 保留与清理

- TTL：`SHEPHERD_API_AUDIT_REJECTION_TTL_DAYS`（默认 **14**，夹在 1–90）。
- 行上限：`100_000`；超过时按 `id` 从旧到新删到 `≤` 上限（风暴下保留窗口自然缩短）。
- 自动：写入路径每 200 次拒绝顺带 prune 一次（摊销在写里，不另起线程）。
- 手动：

```bash
# 看最近 7 天（可 --project / --code / --request-id / --since / --until / --cursor / --limit）
shepherd audit rejections list --project project-1a2b3c4d --json
# 显式清理（缺省 --days 走 env / 14，--max-rows 缺省 100000）
shepherd audit rejections prune --days 14 --max-rows 100000
```

### 12.3 读面（HTTP）

`GET /v1/projects/{projectId}/audit/rejections` —— 项目 **maintainer / owner**
（动作 `audit:read`，所需 scope `project:read`）：

- 非成员 / 项目不存在 ⇒ 404 `project_not_found`（不泄露存在性）；成员但角色不足 ⇒
  403 `forbidden_role`；两者都按读侧既有口径落 `read.denied`（`domain_events`）。
- 参数（白名单，未知 400 `invalid_argument`，`offset` 400 `offset_not_supported`）：
  `since`（epoch ms，缺省 `now - 7d`）、`until`、`code`、`actor_uid`、`resource_type`、
  `resource_id`、`request_id`、`cursor`、`limit`（缺省 50、上限 200，超限收敛不报错）。
  `since > until` ⇒ 400 `invalid_argument`。
- 排序 `occurred_at_ms DESC, id DESC`；游标 scope 绑定项目与全部过滤条件（跨项目 /
  换过滤复用游标 ⇒ 400 `invalid_cursor`）。
- 读连接以 `mode=ro` 打开 `api_audit.db`；库 / 表不存在 ⇒ 200 + 空 `items`（不建库）。
- 记 5xx 与读侧 4xx（`invalid_cursor` 等）留待后续版本（§2.10 后续池）。

### 12.4 排障：用 `X-Request-Id` 反查

业务 409（如 `already_claimed`）现在**有痕**：让调用方把错误信封里的 `request_id`
（响应头 `X-Request-Id` 同值）报过来，然后：

```bash
shepherd audit rejections list --request-id <request_id> --json
# 或维护者直接调读接口
curl -sS "$BASE/v1/projects/$PROJECT_ID/audit/rejections?request_id=<request_id>" \
     -H "Authorization: Bearer ***"
```

### 12.5 验证（定向，不跑全量）

```bash
pytest tests/test_api_write_denial_audit.py tests/test_api_audit_rejections.py \
       tests/test_api_identity_directory.py tests/test_api_contract_conformance.py -q
bash scripts/check-docs.sh .
```
