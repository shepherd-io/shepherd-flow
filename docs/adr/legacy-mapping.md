# ADR 旧条目迁移映射（legacy-mapping）

> 由迁移脚本一次生成、之后**冻结只读**：不随新条目更新。新条目只在 [docs/ADR.md](../ADR.md) 的索引里；查旧条目 → 本表。

- **源快照**：`docs/ADR.md` 迁移前 sha256 = `10fa74005037f656bba37419cc9f840329b5f6a1f84b86fc6307bfc7311d3cfe`
- **条目数**：111
- **日期区间**：2026-06-27 … 2026-12-28
- **排序规则**：`key = (Date ASC, 原文件块序号 DESC)`（最老优先；同日里位置越靠下 = 写得越早）
- **slug 规则**：小写 ASCII kebab、1–5 段、≤ 40 字符；目录内唯一；迁移时逐条填入，重跑按本表输出、不重算
- **生成方式**：由 `scripts/adr.py migrate --plan` 产出模板，人工补齐 slug 与取代解析表，再 `migrate --apply` 一次写盘；此后只读

| ID | 日期 | 原标题 | slug |
|---|---|---|---|
| ADR-A001 | 2026-06-27 | 技能三层分类 | skills-three-layers |
| ADR-A002 | 2026-06-27 | 流程优先 + 一个任务模型 | flow-first-task-model |
| ADR-A003 | 2026-06-28 | Provider 适配器按模型差异化缓存策略 | provider-cache-per-model |
| ADR-A004 | 2026-06-28 | 网关把平台差异下沉到适配器，实例按 profile 隔离部署 | gateway-adapter-profile-isolation |
| ADR-A005 | 2026-06-29 | 加工层与存储层分离（刻印 / 印记） | imprint-storage-separation |
| ADR-A006 | 2026-06-30 | 任务与需求永不删除，只归档 | task-issue-never-delete |
| ADR-A007 | 2026-07-04 | 单库共享记忆 | single-db-shared-memory |
| ADR-A008 | 2026-07-08 | 网关重启后恢复「被中断」的会话 | resume-interrupted-session |
| ADR-A009 | 2026-07-12 | 流程模板从技能文档解析（而非硬编码） | flow-template-from-skill-doc |
| ADR-A010 | 2026-07-28 | A2A 协作的状态机下沉到工具层 | a2a-state-machine-tool-layer |
| ADR-A011 | 2026-09-06 | 会话血缘用锚点，封存带原因 | session-lineage-anchor |
| ADR-A012 | 2026-09-09 | 保护必留通道（受控变更 + 角色门槛 + 审计） | protected-change-channel |
| ADR-A013 | 2026-09-10 | 引用合法性 = 能否在仓库内解析（红线 v3） | citation-must-resolve-redline |
| ADR-A014 | 2026-09-10 | 表情标记移除失败时保留句柄 | emoji-marker-keep-handle |
| ADR-A015 | 2026-09-10 | 完成前缀由工具层唯一注入，并按「首字符是否符号」幂等 | done-prefix-injected-once |
| ADR-A016 | 2026-09-10 | 回执钩子用「方法存在即启用」做平台能力协商 | capability-negotiation-method-exists |
| ADR-A017 | 2026-09-27 | 统一执行内核，身份与触发参数化 | unified-execution-kernel |
| ADR-A018 | 2026-09-27 | 实例供给标准化 —— 服务定义由生成器产出，配置类错误不按瞬时故障重试 | instance-provisioning-generator |
| ADR-A019 | 2026-10-03 | 平台注册表先行 —— 「登记」与「接线」解耦 | platform-registry-first |
| ADR-A020 | 2026-10-03 | 适配器生命周期归插件 —— 只能经 `run()/stop()` 驱动 | adapter-lifecycle-plugin |
| ADR-A021 | 2026-10-03 | 平台接线归工厂 —— 组装 / 配置 / 出站通道搬进插件目录 | platform-wiring-factory |
| ADR-A022 | 2026-10-05 | A2A 回投的判据换轴 —— 按 origin 分角度，A2A 角度无条件不回投 | a2a-reply-by-origin |
| ADR-A023 | 2026-10-06 | 给「Agent 自我记忆」开第二条写入入口 —— 新增 `remember`，闸门仍是唯一提取入口 | remember-second-write-entry |
| ADR-A024 | 2026-10-06 | 收尾归框架、意图归模型 —— 牧笛投递从「模型自己发」改为「声明 ＋ 框架写」 | flute-delivery-declared-not-sent |
| ADR-A025 | 2026-10-08 | 工具策略声明表的口径 = 未接线不声明；守卫判据 = 干净进程评估 | tool-policy-declared-unwired |
| ADR-A026 | 2026-10-08 | 迁移执行做语句级存在性预检（两本 schema 真源任意顺序共存） | migration-statement-presence-precheck |
| ADR-A027 | 2026-10-09 | 牧笛（A2A 消息总线）是**可选组件**：安装靠委派、状态靠 WARN、默认不启用 | flute-a2a-optional-component |
| ADR-A028 | 2026-10-11 | 业务线是**实体层容器**（不进技能分类）；命中统计补上「读」的腿并接置信档 | business-line-entity-container |
| ADR-A029 | 2026-10-11 | 确认闸门消费统计档（`track_level` → `confirmation_level` 改名落地）；清单归属迁移解禁 | confirm-gate-track-level-rename |
| ADR-A030 | 2026-10-12 | 业务线分析接入复盘 tick（自己的水位线 + 事件条数判据，不起第二个定时器） | business-line-tick-watermark |
| ADR-A031 | 2026-10-12 | 业务线存储分层与引用闭合（作用域由引用推导，生长不分层） | business-line-storage-layering |
| ADR-A032 | 2026-10-12 | 补列迁移在「表还不存在」时跳过（语句级预检的第三个「无事可做」形态） | add-column-skip-absent-table |
| ADR-A033 | 2026-10-13 | `outcome` 只填不猜 —— 无信号源时读数标「不可测」，并撤掉由假 0 推导的升档 | outcome-not-guessed |
| ADR-A034 | 2026-10-15 | 安装器「身份 / 模型」两问后置 + 模型一问改两级菜单 —— 名单会腐坏，所以「调不到」≠「没有」 | installer-questions-deferred |
| ADR-A035 | 2026-11-25 | 状态权威落在三处 —— 唯一写入口、数据库级唯一性、触发器门禁 | state-authority-three-places |
| ADR-A036 | 2026-11-25 | 迁移文件可声明 `requires-table` —— 表不在本库就整文件跳过 | migration-requires-table |
| ADR-A037 | 2026-11-25 | 只读接口的系统级单元也由单元生成器渲染（路径成为参数） | unit-generator-readonly-units |
| ADR-A038 | 2026-11-25 | 会话作用域键改为 (profile, user, chat) 三维；空 profile fail-closed | session-scope-profile-user-chat |
| ADR-A039 | 2026-11-25 | 路由前移到建会话之前；粘性绑定主键补语境维度（chat_type） | route-before-session-chat-type |
| ADR-A040 | 2026-11-26 | 门禁 fail-closed —— 判不了就不放行（`check_error`） | gate-fail-closed-check-error |
| ADR-A041 | 2026-11-26 | 指派三态 —— 拒绝独立成操作，撤回用 `to_uid=""` 表达 | assignment-three-states-withdraw |
| ADR-A042 | 2026-11-26 | 接管前置检查 —— 租约过期 ≠ 旧进程已停 | takeover-precheck-lease-expired |
| ADR-A043 | 2026-11-26 | 被顶替交付不可再产生结论 —— 两半取代 + 落结论前读交付态 | displaced-delivery-no-conclusion |
| ADR-A044 | 2026-11-26 | 迁移文件声明**载体库** —— 027/028 迁出基线目录，载体错配整文件跳过 | migration-carrier-db-declaration |
| ADR-A045 | 2026-11-28 | 自定义字段采用定义 / 值 / 事件三层 | custom-fields-def-value-event |
| ADR-A046 | 2026-11-28 | 版本与 Sprint 分离，Task 继承 Issue | version-sprint-separated |
| ADR-A047 | 2026-11-28 | 工作项角色与验收状态 —— 验收不是独立 Task | work-item-roles-acceptance-state |
| ADR-A048 | 2026-11-28 | 状态机并入 Flow 版本，取消独立 Workflow 聚合 | state-machine-into-flow-version |
| ADR-A049 | 2026-11-28 | 生命周期与执行 Flow 分离 | lifecycle-execution-flow-separated |
| ADR-A050 | 2026-11-28 | 联调验收与完成确认分离 | integration-acceptance-vs-completion |
| ADR-A051 | 2026-11-29 | Issue 必须有唯一主 Flow，Sub Flow 按作用域补充 | issue-single-primary-flow |
| ADR-A052 | 2026-11-29 | 阶段图用显式边表达，阶段状态是推导出来的 | phase-graph-explicit-edges |
| ADR-A053 | 2026-11-29 | 执行完成与最终完成分离；联调 Gate 结论用只追加账本 | execution-done-vs-final-done |
| ADR-A054 | 2026-11-29 | 生产库迁移先副本演练再上线；完成确认（`resolved -> done`）明确延后 | prod-migration-rehearsal-first |
| ADR-A055 | 2026-11-29 | 旧 complete 收口到 resolved，禁止旁路 done | legacy-complete-to-resolved |
| ADR-A056 | 2026-11-29 | 完成守卫先判后签、写完再兑现；Task 完成态只有一个来源 | completion-guard-sign-then-apply |
| ADR-A057 | 2026-11-30 | Hook 面的信任根是「受信任管理员属主」，不是「非 world-writable」 | hook-trust-root-admin-owner |
| ADR-A058 | 2026-12-01 | 完成确认只有一个写入者；归档只收纳、提前归档要人类授权 | completion-single-writer-archive-guard |
| ADR-A059 | 2026-12-01 | 需求生命周期通知改卡片；底部备注进意图层；去重靠进程内 LRU | requirement-notify-card-lru |
| ADR-A060 | 2026-12-02 | 配置事实模型与智能体写权限边界 | config-fact-model-write-boundary |
| ADR-A061 | 2026-12-02 | 配置读面以文件与扫描为准（`get` 契约 · list/show 让位文件系统） | config-read-file-scan |
| ADR-A062 | 2026-12-02 | 配置写面以 L3 原始文件为唯一真源（`set` 最小 diff · 三档护栏 · `restart` 就绪判据） | config-write-l3-single-source |
| ADR-A063 | 2026-12-03 | 窗口由模型解析，压缩三数分离（声明 / 生效 / 触发点） | context-window-model-parsed |
| ADR-A064 | 2026-12-03 | 单元名由角色派生，产物必须等于生成器输出 | unit-name-from-role |
| ADR-A065 | 2026-12-03 | 操作者身份 = profile 声称 + cgroup 证明；非管理员不得自改配置、不得自重启 | operator-identity-profile-cgroup |
| ADR-A066 | 2026-12-10 | 发布包的依赖契约 = 运行期闭包；doctor 判「能不能导入」而不是「cache 目录在不在」 | release-deps-runtime-closure |
| ADR-A067 | 2026-12-10 | 人员预置用「邮箱邀请 + 首次可信登录认领」，邮箱是 claim 不是身份列 | email-invitation-claim |
| ADR-A068 | 2026-12-10 | 共享记忆写入层的四件事：启动绑定 / 两源两游标 / 收件人过滤 / 失败不许记成成功 | shared-memory-write-four-things |
| ADR-A069 | 2026-12-10 | 循环出口带上类型 —— 只有 `completed` 才是完成，预算与中断走信封 | loop-exit-typed-completed |
| ADR-A070 | 2026-12-11 | 空环境变量按「未设置」处理 —— 工作区锚点不再静默落到进程 CWD | empty-env-treated-unset |
| ADR-A071 | 2026-12-12 | 归属 gate 的 legacy 过渡与 revision 语义 | ownership-gate-legacy-revision |
| ADR-A072 | 2026-12-12 | 管理型项目允许没有工作区 —— 用显式 `workspace_mode`，不从「缺 path」推断 | managed-project-workspace-mode |
| ADR-A073 | 2026-12-12 | 项目显示名与稳定键分离 —— `name` 永不改，`display_name` 只管展示 | project-name-display-name-split |
| ADR-A074 | 2026-12-12 | 实例级 AGENTS.md 走上下文注入，不是 workspace 文件 | instance-agents-md-context-injection |
| ADR-A075 | 2026-12-12 | 项目清单是生成物，落盘在首次使用（惰性） | project-list-lazy-generated |
| ADR-A076 | 2026-12-12 | 代码执行改「正证明只读」，且形态识别先于一切判据 | code-exec-positive-readonly-proof |
| ADR-A077 | 2026-12-12 | 归属级只在「申请」端点关掉，签发 gate 一律不开 | ownership-apply-only-endpoint |
| ADR-A078 | 2026-12-12 | 撤销走 HTTP 但不开放 admin；owner 反查只认自己 | revoke-http-no-admin |
| ADR-A079 | 2026-12-12 | 归属写路径加条件更新，快照只搬数据不搬判据 | ownership-write-conditional-update |
| ADR-A080 | 2026-12-12 | P4 门户不进入内核交付，归属管理只开放 API | p4-portal-not-in-core |
| ADR-A081 | 2026-12-13 | 授权级进入运行时 gate（`acting_as` + owner 天花板） | acting-as-runtime-gate |
| ADR-A082 | 2026-12-14 | 工作区落点显式化 + 临时区完成闸门 | workspace-location-explicit |
| ADR-A083 | 2026-12-15 | owner-tier 项目动作分档（归档 / 越闸 / 项目设置 → maintainer） | owner-tier-project-actions |
| ADR-A084 | 2026-12-16 | 项目成员管理走 HTTP 契约（复用 granted_at_ms 作 revision，不新增表） | project-members-http-contract |
| ADR-A085 | 2026-12-17 | agent run 生命周期：惰性过期在事务内提交，时间一律注入（S1a） | agent-run-lazy-expiry |
| ADR-A086 | 2026-12-20 | code-exec 判据统一为「行为结论 × 命中范围」（#233 / #241 / #215） | code-exec-behavior-conclusion-scope |
| ADR-A087 | 2026-12-20 | 0.4.0 设计基线：Issue 级 Review / QA 门禁、门禁开关、First Owner 与 PR 位置 | review-qa-gate-baseline |
| ADR-A088 | 2026-12-20 | own/assignee 条件层：developer 只在自己 Issue 上扩权，角色通道优先 | own-assignee-condition-layer |
| ADR-A089 | 2026-12-21 | 上下文压缩按「人类消息 + AI 文本结论」评估，工具消息不参与摘要 | context-compress-human-ai-text |
| ADR-A090 | 2026-12-22 | PR 统一 rebase 合入，main 历史保持线性 | pr-rebase-linear-history |
| ADR-A091 | 2026-12-23 | 验收通过只发完成提示，不自动归档（`done ≠ archived`）（#310） | accepted-notify-no-auto-archive |
| ADR-A092 | 2026-12-23 | owner 归属读面对所有登录用户可见，grant / 申请明细权限不变（#377） | owner-ownership-read-visible |
| ADR-A093 | 2026-12-23 | 项目级 claim 身份策略：agent 默认 / owner 代领（#378） | project-claim-identity-policy |
| ADR-A094 | 2026-12-23 | 身份新增可写 nickname，display_name 保持 IdP 真源（#386） | nickname-writable-display-name-idp |
| ADR-A095 | 2026-12-23 | Issue 列表页的任务计数走聚合读面，不再逐行 detail GET（#384） | issue-task-counts-aggregate |
| ADR-A096 | 2026-12-24 | `X-Shepherd-Acting-As: agent:<uid>` —— 人类所有者以自己 active 绑定的智能体身份行动（#393） | acting-as-owner-agent-identity |
| ADR-A097 | 2026-12-24 | 身份投影补 `owner_nickname`，owner 标签一次读拼齐（#397） | identity-projection-owner-nickname |
| ADR-A098 | 2026-12-24 | Task / Phase 标题可编辑 —— `PATCH /v1/tasks/{taskId}` 与 `/v1/phases/{phaseId}`（#401） | task-phase-title-editable |
| ADR-A099 | 2026-12-25 | `task_key` 的不可变 + 受审计改号通道（守卫表例外，#326） | task-key-immutable-renumber-audit |
| ADR-A100 | 2026-12-27 | 自定义字段 v2 —— 类型化索引、effect 绑定必填、与事件自动化读写闭环（#260） | custom-fields-typed-index |
| ADR-A101 | 2026-12-27 | 自定义字段 v3 —— 全局定义目录 + 项目选择、identity 全局属性与 `source` 优先级（#260 / #442） | custom-fields-global-definition |
| ADR-A102 | 2026-12-27 | #442 identity attributes Stage 2 —— 可见性矩阵、写权 × `source` 推导、`platform-admin` override 只在进程内、不需要 069 | identity-attributes-stage2 |
| ADR-A103 | 2026-12-28 | #425 身份枚举只做「项目范围」—— 不新造系统级角色、不绑 `last_seen_at`、扫描有上限 | identity-enum-project-scope |
| ADR-A104 | 2026-12-28 | #425 D0 —— 全局身份目录用 app 能力标签 `identity:directory:read`、`last_seen_at` 落账本一列、认证链节流写 | identity-directory-app-capability |
| ADR-A105 | 2026-12-28 | #405 D0 —— 审批人规范身份走显式身份链接（不改绑、不自动合并）、审批记录双键、旧归属可证才修 | approval-canonical-identity |
| ADR-A106 | 2026-12-28 | #296 D0 —— 项目级 / 仓库级 AGENTS.md 走同一套上下文注入：五层发现域、管理员层高于仓库层、预算按优先级倒着发 | agents-md-five-discovery-domains |
| ADR-A107 | 2026-12-28 | #213 D0 —— 审批决策带作用域 once / session / always：闭集可记忆类别 + 账本化 grant + grant 只降询问频率不改判据 | approval-decision-scope |
| ADR-A108 | 2026-12-28 | #102 D0 —— profile 元数据唯一真源 = `profile.yaml`；`memory.db::profile_registry` 是唯一派生索引（可整表重建）；另两份同名副本退役 | profile-yaml-single-source |
| ADR-A109 | 2026-12-28 | #232 D0 —— terminal 分类冻结为可复算口径；只加只读替代工具（`list_dir` / `search_files` 三参数 / 只读 `git`），写动作与 `http`/`service` 不进工具面 | terminal-classification-readonly-tools |
| ADR-A110 | 2026-12-28 | #134 D0 —— 学习审查走证据化决策：信号 ≠ 结论、意图 ≠ 事实、先比较后建议、评估只排序不越权 | learning-review-evidence |
| ADR-A111 | 2026-12-28 | #339 D0 —— ADR 改用稳定 ID（ADR-A001…Z999）与一文件一决策；旧条目最老优先映射，`docs/ADR.md` 退役为索引 | adr-stable-id-one-file |

## 取代解析表

逐行「旧条 → Status 首词 → 目标 ID → 依据」。`superseded` 的旧条填**整条取代**它的目标 ID（`Superseded by` 机器字段 + 目标条 `Supersedes`）；`accepted` / `proposed` 的旧条是**部分取代**（只写在 note 里）——填 note 指向的 ADR ID（记进该条 `Related`），指向设计文档则填 `—`。工具不猜，由人填。

| 旧条 ID | Status 首词 | 目标 ID | 依据 |
|---|---|---|---|
| ADR-A038 | accepted | ADR-A039 | 被引标题「路由前移到建会话之前；粘性绑定主键补语境维度」（同日） |
| ADR-A045 | proposed | ADR-A100 | 被引标题「自定义字段 v2」（2026-12-27） |
| ADR-A047 | superseded | ADR-A049 | 被引标题「生命周期与执行 Flow 分离」（2026-11-28） |
| ADR-A048 | superseded | ADR-A049 | 被引标题「生命周期与执行 Flow 分离」（2026-11-28） |
| ADR-A058 | accepted | ADR-A091 | 被引标题「验收通过只发完成提示，不自动归档（done ≠ archived）」（2026-12-23） |
| ADR-A062 | superseded | ADR-A065 | 被引标题「操作者身份 = profile 声称 + cgroup 证明；非管理员不得自改配置、不得自重启」（2026-12-03） |
| ADR-A076 | superseded | ADR-A086 | 被引标题「code-exec 判据统一为「行为结论 × 命中范围」」（2026-12-20） |
| ADR-A080 | accepted | — | 引设计文档 `agent-ownership.md`（指向设计文档，无 ADR 目标） |
| ADR-A100 | accepted | ADR-A101 | 被引标题「自定义字段 v3」（2026-12-27） |
| ADR-A101 | accepted | ADR-A100 | 被引标题「自定义字段 v2」（2026-12-27） |
| ADR-A103 | accepted | ADR-A104 | 被引标题「#425 D0 —— 全局身份目录用 app 能力标签 `identity:directory:read`、`last_seen_at` 落账本」（同日） |
| ADR-A104 | accepted | ADR-A103 | 被引标题「#425 身份枚举只做『项目范围』」（同日） |
