# 架构决策记录（ADR）

> 记录影响架构边界、契约或跨模块交互的关键决策，以及做出该决策时的权衡。
> **面向读者**：所有贡献者。改动以下决策前，请先读对应条目。

## 为什么记录

代码说明「怎么做」，不说明「为什么这样做」。ADR 保存决策的**上下文与代价**，用于：

- 新贡献者快速理解既有设计约束，而不是靠猜
- 避免已经权衡并否决过的方案被反复提出
- 未来重构时，知道哪些看似奇怪的选择是刻意的

## 怎么找一条决策

- **按 ID**：直接打开 `docs/adr/ADR-<ID>-<slug>.md`。ID 是稳定锚点（`ADR-A001`…`Z999`，冻结不复用），改名、换 slug 都不动 ID
- **按日期**：看下方索引的「日期」列；同日多条按 ID 升序编号，索引里带 `<a id="d-<日期>">` / `-2` / `-3` 锚点，旧的「按日期」引用仍能落到具体条目
- **按旧条目**：查 [legacy-mapping.md](adr/legacy-mapping.md)（旧标题 → 新 ID，含取代解析表；迁移产物，冻结只读）
- **按状态**：索引「状态」列写 `Status` 首词；`superseded → ADR-A0xx` 表示整条被新条取代，沿 `Superseded by` 去新条看现行口径
- **按标签**：`rg -l '^- \*\*Tags\*\*：.*approval' docs/adr`（`Tags` 是开放词表，可选）
- **沿取代链**：`Superseded by`（被谁整条取代，恰 1 个）⇄ `Supersedes`（整条取代了谁，可多个）；只取代某一部分的情况写在 `Status` 的括号 note 里，指向的条目记在 `Related`

## 怎么写一条决策

1. `python3 scripts/adr.py next` — 看下一个号（只读，不占号）
2. `python3 scripts/adr.py new <slug>` — 生成骨架 `docs/adr/ADR-<ID>-<slug>.md`（`Status: proposed`，正文留 `<TODO: …>` 哨兵；不填完 `check` 会拦）
3. 填 `Context` / `Decision` / `Consequences`（必填三段），按需补 `Related` / `Tags`
4. `python3 scripts/adr.py index` — 重生成下方索引块（只改两个标记之间的内容）
5. `python3 scripts/adr.py check` — 结构自检（R1–R12；`--staged` 看 git index 视图）
6. `bash scripts/check-docs.sh` — 文档一致性四组（含 [A] 零死链）
7. 提 PR。`pre-commit` 对 `docs/adr/**` 与 `docs/ADR.md` 的改动跑 `check --staged`；`pre-push` 跑红线扫描；合并态 CI 是最终判据

**整条取代**（旧条不能只改一半）：新条写 `Supersedes: <旧 ID>`，旧条改 `Status: superseded` + `Superseded by: <新 ID>`，**同一个 PR 内两边都改**；索引交给 `adr.py index`，不要手改。

## 格式

```markdown
# ADR-A001: 技能三层分类

- **ID**：ADR-A001
- **Date**：2026-06-27
- **Status**：accepted（可带括号 note，逐字保留）
- **Supersedes**：ADR-A0xx          # 可选：整条取代了谁（可多个）
- **Superseded by**：ADR-A0yy       # 可选：被谁整条取代（⇒ Status 必为 superseded）
- **Related**：ADR-A0zz
- **Tags**：skills, classification   # 可选，小写 kebab，逗号分隔

- **Context**：为什么需要决定、备选有哪些
- **Decision**：决定了什么
- **Consequences**：代价与后果
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `ID` | 是 | `ADR-<字母><3 位>`，与文件名、H1 三处一致 |
| `Date` | 是 | 记录当天，合法日历日；**不回填**（R9 要求 ID 升序 ⇒ 日期非递减） |
| `Status` | 是 | 首词闭集：`accepted` / `proposed` / `superseded` / `deprecated`；其后可跟括号 note |
| `Supersedes` | 否 | ID 列表（逗号分隔）；仅 `accepted` / `superseded` 可用（`proposed` 不能取代已接受的决策） |
| `Superseded by` | 条件 | 恰 1 个 ID；存在 ⇔ `Status` 首词是 `superseded`；与 `Supersedes` 双向互指 |
| `Related` | 是 | 相关 ADR / 设计文档（相对链接相对条目文件 `docs/adr/` 写，如 `../design/approval.md`）；`Related` 是单向指针 |
| `Tags` | 否 | 开放词表，迁移不回填 |
| `Context` / `Decision` / `Consequences` | 是 | 三段正文，内容格式不变 |

其它 `- **…**：` bullet（如 `被否决的备选`、`后续（补正）`）原样保留（pass-through）。
文件内相对链接相对 `docs/adr/`（比原单文件多一层 `../`）。

## 规则

- **ID 冻结**：`ADR-A001`…`Z999` 按序分配、永不复用；`A999` 之后进位 `ADR-B001`，不拓宽宽度；`Z999` 用尽需新设计。改号窗口只限未上 `main` 的条目（`adr.py renumber`）
- **一文件一决策**：文件名 `ADR-<ID>-<slug>.md`；slug 小写 ASCII kebab、1–5 段、≤ 40 字符、目录内唯一
- **整条取代**：`Superseded by` 恰 1 个、`Supersedes` 可多个、双向互指、禁自指、禁环、目标必须存在；部分取代写 note + `Related`，不填机器字段
- **不预分配**：`next` 只读不占号；`proposed` 也可以先落文件，但 `check` 会拦住未填完的 `<TODO` 与断掉的索引
- **不回填日期**：`Date` 写记录当天（`new --date` 只接受今天）
- **拆分提示**：单文件 > 120 行或 > 10 KB 时 `check` 输出 `[i]` 提示（不判错）——优先整条取代；**不要**加子编号，不要拆成 `ADR-A001-1.md`
- **废弃不删**：`deprecated` / `superseded` 都留在原地；只有从 `main` 移除已存在的 ADR 文件时才在 [tombstones.md](adr/tombstones.md) 追加一行（`next` 计入墓碑、`check` 允许被墓碑覆盖的空洞）

## 校验要求（被什么拦）

- `python3 scripts/adr.py check`：R1 目录白名单与文件名 · R2 ID 三处一致 · R3 唯一（同 ID / 归一化标题 / 正文哈希） · R4 必填字段与 `<TODO` 哨兵 · R5 Status 闭集 · R6 取代链（互指 / 自指 / 环 / 目标存在） · R7 结构化字段引用可解析 · R8 序号连续（空洞须墓碑） · R9 ID 升序 ⇒ 日期非递减 · R10 索引逐字节同步 + 链接可解析 · R11 墓碑格式 · R12 规模提示（仅 `[i]`）
- `bash scripts/check-docs.sh` 的 [D] 是 `adr.py check` 的薄壳；[A] 另查全部相对链接（含 `docs/adr/` 与两个映射文件）
- 设计与规则来源：[design/adr-stable-id.md](design/adr-stable-id.md)；迁移映射：[legacy-mapping.md](adr/legacy-mapping.md)

## 索引

<!-- ADR-INDEX:START -->
| ID | 日期 | 标题 | 状态 |
|---|---|---|---|
| [ADR-A113](adr/ADR-A113-in-turn-compression-action-ledger.md) | <a id="d-2027-01-01-2"></a>2027-01-01 | 回合内压缩动作账本 —— 当前用户回合与早期历史二分，确定性账本 + 计数守恒 | accepted |
| [ADR-A112](adr/ADR-A112-provisioning-agent-identity-http.md) | <a id="d-2027-01-01"></a>2027-01-01 | HTTP 开通智能体身份与长期 key（owner 创建 / mint / 无旧 key 重置 + B1 credential_revision） | accepted |
| [ADR-A111](adr/ADR-A111-adr-stable-id-one-file.md) | <a id="d-2026-12-28-9"></a>2026-12-28 | #339 D0 —— ADR 改用稳定 ID（ADR-A001…Z999）与一文件一决策；旧条目最老优先映射，`docs/ADR.md` 退役为索引 | accepted |
| [ADR-A110](adr/ADR-A110-learning-review-evidence.md) | <a id="d-2026-12-28-8"></a>2026-12-28 | #134 D0 —— 学习审查走证据化决策：信号 ≠ 结论、意图 ≠ 事实、先比较后建议、评估只排序不越权 | accepted |
| [ADR-A109](adr/ADR-A109-terminal-classification-readonly-tools.md) | <a id="d-2026-12-28-7"></a>2026-12-28 | #232 D0 —— terminal 分类冻结为可复算口径；只加只读替代工具（`list_dir` / `search_files` 三参数 / 只读 `git`），写动作与 `http`/`service` 不进工具面 | accepted |
| [ADR-A108](adr/ADR-A108-profile-yaml-single-source.md) | <a id="d-2026-12-28-6"></a>2026-12-28 | #102 D0 —— profile 元数据唯一真源 = `profile.yaml`；`memory.db::profile_registry` 是唯一派生索引（可整表重建）；另两份同名副本退役 | accepted |
| [ADR-A107](adr/ADR-A107-approval-decision-scope.md) | <a id="d-2026-12-28-5"></a>2026-12-28 | #213 D0 —— 审批决策带作用域 once / session / always：闭集可记忆类别 + 账本化 grant + grant 只降询问频率不改判据 | accepted |
| [ADR-A106](adr/ADR-A106-agents-md-five-discovery-domains.md) | <a id="d-2026-12-28-4"></a>2026-12-28 | #296 D0 —— 项目级 / 仓库级 AGENTS.md 走同一套上下文注入：五层发现域、管理员层高于仓库层、预算按优先级倒着发 | accepted |
| [ADR-A105](adr/ADR-A105-approval-canonical-identity.md) | <a id="d-2026-12-28-3"></a>2026-12-28 | #405 D0 —— 审批人规范身份走显式身份链接（不改绑、不自动合并）、审批记录双键、旧归属可证才修 | accepted |
| [ADR-A104](adr/ADR-A104-identity-directory-app-capability.md) | <a id="d-2026-12-28-2"></a>2026-12-28 | #425 D0 —— 全局身份目录用 app 能力标签 `identity:directory:read`、`last_seen_at` 落账本一列、认证链节流写 | accepted |
| [ADR-A103](adr/ADR-A103-identity-enum-project-scope.md) | <a id="d-2026-12-28"></a>2026-12-28 | #425 身份枚举只做「项目范围」—— 不新造系统级角色、不绑 `last_seen_at`、扫描有上限 | accepted |
| [ADR-A102](adr/ADR-A102-identity-attributes-stage2.md) | <a id="d-2026-12-27-3"></a>2026-12-27 | #442 identity attributes Stage 2 —— 可见性矩阵、写权 × `source` 推导、`platform-admin` override 只在进程内、不需要 069 | accepted |
| [ADR-A101](adr/ADR-A101-custom-fields-global-definition.md) | <a id="d-2026-12-27-2"></a>2026-12-27 | 自定义字段 v3 —— 全局定义目录 + 项目选择、identity 全局属性与 `source` 优先级（#260 / #442） | accepted |
| [ADR-A100](adr/ADR-A100-custom-fields-typed-index.md) | <a id="d-2026-12-27"></a>2026-12-27 | 自定义字段 v2 —— 类型化索引、effect 绑定必填、与事件自动化读写闭环（#260） | accepted |
| [ADR-A099](adr/ADR-A099-task-key-immutable-renumber-audit.md) | <a id="d-2026-12-25"></a>2026-12-25 | `task_key` 的不可变 + 受审计改号通道（守卫表例外，#326） | accepted |
| [ADR-A098](adr/ADR-A098-task-phase-title-editable.md) | <a id="d-2026-12-24-3"></a>2026-12-24 | Task / Phase 标题可编辑 —— `PATCH /v1/tasks/{taskId}` 与 `/v1/phases/{phaseId}`（#401） | accepted |
| [ADR-A097](adr/ADR-A097-identity-projection-owner-nickname.md) | <a id="d-2026-12-24-2"></a>2026-12-24 | 身份投影补 `owner_nickname`，owner 标签一次读拼齐（#397） | accepted |
| [ADR-A096](adr/ADR-A096-acting-as-owner-agent-identity.md) | <a id="d-2026-12-24"></a>2026-12-24 | `X-Shepherd-Acting-As: agent:<uid>` —— 人类所有者以自己 active 绑定的智能体身份行动（#393） | accepted |
| [ADR-A095](adr/ADR-A095-issue-task-counts-aggregate.md) | <a id="d-2026-12-23-5"></a>2026-12-23 | Issue 列表页的任务计数走聚合读面，不再逐行 detail GET（#384） | accepted |
| [ADR-A094](adr/ADR-A094-nickname-writable-display-name-idp.md) | <a id="d-2026-12-23-4"></a>2026-12-23 | 身份新增可写 nickname，display_name 保持 IdP 真源（#386） | accepted |
| [ADR-A093](adr/ADR-A093-project-claim-identity-policy.md) | <a id="d-2026-12-23-3"></a>2026-12-23 | 项目级 claim 身份策略：agent 默认 / owner 代领（#378） | accepted |
| [ADR-A092](adr/ADR-A092-owner-ownership-read-visible.md) | <a id="d-2026-12-23-2"></a>2026-12-23 | owner 归属读面对所有登录用户可见，grant / 申请明细权限不变（#377） | accepted |
| [ADR-A091](adr/ADR-A091-accepted-notify-no-auto-archive.md) | <a id="d-2026-12-23"></a>2026-12-23 | 验收通过只发完成提示，不自动归档（`done ≠ archived`）（#310） | accepted |
| [ADR-A090](adr/ADR-A090-pr-rebase-linear-history.md) | <a id="d-2026-12-22"></a>2026-12-22 | PR 统一 rebase 合入，main 历史保持线性 | accepted |
| [ADR-A089](adr/ADR-A089-context-compress-human-ai-text.md) | <a id="d-2026-12-21"></a>2026-12-21 | 上下文压缩按「人类消息 + AI 文本结论」评估，工具消息不参与摘要 | accepted |
| [ADR-A088](adr/ADR-A088-own-assignee-condition-layer.md) | <a id="d-2026-12-20-3"></a>2026-12-20 | own/assignee 条件层：developer 只在自己 Issue 上扩权，角色通道优先 | accepted |
| [ADR-A087](adr/ADR-A087-review-qa-gate-baseline.md) | <a id="d-2026-12-20-2"></a>2026-12-20 | 0.4.0 设计基线：Issue 级 Review / QA 门禁、门禁开关、First Owner 与 PR 位置 | accepted |
| [ADR-A086](adr/ADR-A086-code-exec-behavior-conclusion-scope.md) | <a id="d-2026-12-20"></a>2026-12-20 | code-exec 判据统一为「行为结论 × 命中范围」（#233 / #241 / #215） | accepted |
| [ADR-A085](adr/ADR-A085-agent-run-lazy-expiry.md) | <a id="d-2026-12-17"></a>2026-12-17 | agent run 生命周期：惰性过期在事务内提交，时间一律注入（S1a） | accepted |
| [ADR-A084](adr/ADR-A084-project-members-http-contract.md) | <a id="d-2026-12-16"></a>2026-12-16 | 项目成员管理走 HTTP 契约（复用 granted_at_ms 作 revision，不新增表） | accepted |
| [ADR-A083](adr/ADR-A083-owner-tier-project-actions.md) | <a id="d-2026-12-15"></a>2026-12-15 | owner-tier 项目动作分档（归档 / 越闸 / 项目设置 → maintainer） | accepted |
| [ADR-A082](adr/ADR-A082-workspace-location-explicit.md) | <a id="d-2026-12-14"></a>2026-12-14 | 工作区落点显式化 + 临时区完成闸门 | accepted |
| [ADR-A081](adr/ADR-A081-acting-as-runtime-gate.md) | <a id="d-2026-12-13"></a>2026-12-13 | 授权级进入运行时 gate（`acting_as` + owner 天花板） | accepted |
| [ADR-A080](adr/ADR-A080-p4-portal-not-in-core.md) | <a id="d-2026-12-12-10"></a>2026-12-12 | P4 门户不进入内核交付，归属管理只开放 API | accepted |
| [ADR-A079](adr/ADR-A079-ownership-write-conditional-update.md) | <a id="d-2026-12-12-9"></a>2026-12-12 | 归属写路径加条件更新，快照只搬数据不搬判据 | accepted |
| [ADR-A078](adr/ADR-A078-revoke-http-no-admin.md) | <a id="d-2026-12-12-8"></a>2026-12-12 | 撤销走 HTTP 但不开放 admin；owner 反查只认自己 | accepted |
| [ADR-A077](adr/ADR-A077-ownership-apply-only-endpoint.md) | <a id="d-2026-12-12-7"></a>2026-12-12 | 归属级只在「申请」端点关掉，签发 gate 一律不开 | accepted |
| [ADR-A076](adr/ADR-A076-code-exec-positive-readonly-proof.md) | <a id="d-2026-12-12-6"></a>2026-12-12 | 代码执行改「正证明只读」，且形态识别先于一切判据 | superseded → ADR-A086 |
| [ADR-A075](adr/ADR-A075-project-list-lazy-generated.md) | <a id="d-2026-12-12-5"></a>2026-12-12 | 项目清单是生成物，落盘在首次使用（惰性） | accepted |
| [ADR-A074](adr/ADR-A074-instance-agents-md-context-injection.md) | <a id="d-2026-12-12-4"></a>2026-12-12 | 实例级 AGENTS.md 走上下文注入，不是 workspace 文件 | accepted |
| [ADR-A073](adr/ADR-A073-project-name-display-name-split.md) | <a id="d-2026-12-12-3"></a>2026-12-12 | 项目显示名与稳定键分离 —— `name` 永不改，`display_name` 只管展示 | accepted |
| [ADR-A072](adr/ADR-A072-managed-project-workspace-mode.md) | <a id="d-2026-12-12-2"></a>2026-12-12 | 管理型项目允许没有工作区 —— 用显式 `workspace_mode`，不从「缺 path」推断 | accepted |
| [ADR-A071](adr/ADR-A071-ownership-gate-legacy-revision.md) | <a id="d-2026-12-12"></a>2026-12-12 | 归属 gate 的 legacy 过渡与 revision 语义 | accepted |
| [ADR-A070](adr/ADR-A070-empty-env-treated-unset.md) | <a id="d-2026-12-11"></a>2026-12-11 | 空环境变量按「未设置」处理 —— 工作区锚点不再静默落到进程 CWD | accepted |
| [ADR-A069](adr/ADR-A069-loop-exit-typed-completed.md) | <a id="d-2026-12-10-4"></a>2026-12-10 | 循环出口带上类型 —— 只有 `completed` 才是完成，预算与中断走信封 | accepted |
| [ADR-A068](adr/ADR-A068-shared-memory-write-four-things.md) | <a id="d-2026-12-10-3"></a>2026-12-10 | 共享记忆写入层的四件事：启动绑定 / 两源两游标 / 收件人过滤 / 失败不许记成成功 | accepted |
| [ADR-A067](adr/ADR-A067-email-invitation-claim.md) | <a id="d-2026-12-10-2"></a>2026-12-10 | 人员预置用「邮箱邀请 + 首次可信登录认领」，邮箱是 claim 不是身份列 | accepted |
| [ADR-A066](adr/ADR-A066-release-deps-runtime-closure.md) | <a id="d-2026-12-10"></a>2026-12-10 | 发布包的依赖契约 = 运行期闭包；doctor 判「能不能导入」而不是「cache 目录在不在」 | accepted |
| [ADR-A065](adr/ADR-A065-operator-identity-profile-cgroup.md) | <a id="d-2026-12-03-3"></a>2026-12-03 | 操作者身份 = profile 声称 + cgroup 证明；非管理员不得自改配置、不得自重启 | accepted |
| [ADR-A064](adr/ADR-A064-unit-name-from-role.md) | <a id="d-2026-12-03-2"></a>2026-12-03 | 单元名由角色派生，产物必须等于生成器输出 | accepted |
| [ADR-A063](adr/ADR-A063-context-window-model-parsed.md) | <a id="d-2026-12-03"></a>2026-12-03 | 窗口由模型解析，压缩三数分离（声明 / 生效 / 触发点） | accepted |
| [ADR-A062](adr/ADR-A062-config-write-l3-single-source.md) | <a id="d-2026-12-02-3"></a>2026-12-02 | 配置写面以 L3 原始文件为唯一真源（`set` 最小 diff · 三档护栏 · `restart` 就绪判据） | superseded → ADR-A065 |
| [ADR-A061](adr/ADR-A061-config-read-file-scan.md) | <a id="d-2026-12-02-2"></a>2026-12-02 | 配置读面以文件与扫描为准（`get` 契约 · list/show 让位文件系统） | accepted |
| [ADR-A060](adr/ADR-A060-config-fact-model-write-boundary.md) | <a id="d-2026-12-02"></a>2026-12-02 | 配置事实模型与智能体写权限边界 | accepted |
| [ADR-A059](adr/ADR-A059-requirement-notify-card-lru.md) | <a id="d-2026-12-01-2"></a>2026-12-01 | 需求生命周期通知改卡片；底部备注进意图层；去重靠进程内 LRU | accepted |
| [ADR-A058](adr/ADR-A058-completion-single-writer-archive-guard.md) | <a id="d-2026-12-01"></a>2026-12-01 | 完成确认只有一个写入者；归档只收纳、提前归档要人类授权 | accepted |
| [ADR-A057](adr/ADR-A057-hook-trust-root-admin-owner.md) | <a id="d-2026-11-30"></a>2026-11-30 | Hook 面的信任根是「受信任管理员属主」，不是「非 world-writable」 | accepted |
| [ADR-A056](adr/ADR-A056-completion-guard-sign-then-apply.md) | <a id="d-2026-11-29-6"></a>2026-11-29 | 完成守卫先判后签、写完再兑现；Task 完成态只有一个来源 | accepted |
| [ADR-A055](adr/ADR-A055-legacy-complete-to-resolved.md) | <a id="d-2026-11-29-5"></a>2026-11-29 | 旧 complete 收口到 resolved，禁止旁路 done | accepted |
| [ADR-A054](adr/ADR-A054-prod-migration-rehearsal-first.md) | <a id="d-2026-11-29-4"></a>2026-11-29 | 生产库迁移先副本演练再上线；完成确认（`resolved -> done`）明确延后 | accepted |
| [ADR-A053](adr/ADR-A053-execution-done-vs-final-done.md) | <a id="d-2026-11-29-3"></a>2026-11-29 | 执行完成与最终完成分离；联调 Gate 结论用只追加账本 | accepted |
| [ADR-A052](adr/ADR-A052-phase-graph-explicit-edges.md) | <a id="d-2026-11-29-2"></a>2026-11-29 | 阶段图用显式边表达，阶段状态是推导出来的 | accepted |
| [ADR-A051](adr/ADR-A051-issue-single-primary-flow.md) | <a id="d-2026-11-29"></a>2026-11-29 | Issue 必须有唯一主 Flow，Sub Flow 按作用域补充 | proposed |
| [ADR-A050](adr/ADR-A050-integration-acceptance-vs-completion.md) | <a id="d-2026-11-28-6"></a>2026-11-28 | 联调验收与完成确认分离 | proposed |
| [ADR-A049](adr/ADR-A049-lifecycle-execution-flow-separated.md) | <a id="d-2026-11-28-5"></a>2026-11-28 | 生命周期与执行 Flow 分离 | proposed |
| [ADR-A048](adr/ADR-A048-state-machine-into-flow-version.md) | <a id="d-2026-11-28-4"></a>2026-11-28 | 状态机并入 Flow 版本，取消独立 Workflow 聚合 | superseded → ADR-A049 |
| [ADR-A047](adr/ADR-A047-work-item-roles-acceptance-state.md) | <a id="d-2026-11-28-3"></a>2026-11-28 | 工作项角色与验收状态 —— 验收不是独立 Task | superseded → ADR-A049 |
| [ADR-A046](adr/ADR-A046-version-sprint-separated.md) | <a id="d-2026-11-28-2"></a>2026-11-28 | 版本与 Sprint 分离，Task 继承 Issue | accepted |
| [ADR-A045](adr/ADR-A045-custom-fields-def-value-event.md) | <a id="d-2026-11-28"></a>2026-11-28 | 自定义字段采用定义 / 值 / 事件三层 | proposed |
| [ADR-A044](adr/ADR-A044-migration-carrier-db-declaration.md) | <a id="d-2026-11-26-5"></a>2026-11-26 | 迁移文件声明**载体库** —— 027/028 迁出基线目录，载体错配整文件跳过 | accepted |
| [ADR-A043](adr/ADR-A043-displaced-delivery-no-conclusion.md) | <a id="d-2026-11-26-4"></a>2026-11-26 | 被顶替交付不可再产生结论 —— 两半取代 + 落结论前读交付态 | accepted |
| [ADR-A042](adr/ADR-A042-takeover-precheck-lease-expired.md) | <a id="d-2026-11-26-3"></a>2026-11-26 | 接管前置检查 —— 租约过期 ≠ 旧进程已停 | accepted |
| [ADR-A041](adr/ADR-A041-assignment-three-states-withdraw.md) | <a id="d-2026-11-26-2"></a>2026-11-26 | 指派三态 —— 拒绝独立成操作，撤回用 `to_uid=""` 表达 | accepted |
| [ADR-A040](adr/ADR-A040-gate-fail-closed-check-error.md) | <a id="d-2026-11-26"></a>2026-11-26 | 门禁 fail-closed —— 判不了就不放行（`check_error`） | accepted |
| [ADR-A039](adr/ADR-A039-route-before-session-chat-type.md) | <a id="d-2026-11-25-5"></a>2026-11-25 | 路由前移到建会话之前；粘性绑定主键补语境维度（chat_type） | accepted |
| [ADR-A038](adr/ADR-A038-session-scope-profile-user-chat.md) | <a id="d-2026-11-25-4"></a>2026-11-25 | 会话作用域键改为 (profile, user, chat) 三维；空 profile fail-closed | accepted |
| [ADR-A037](adr/ADR-A037-unit-generator-readonly-units.md) | <a id="d-2026-11-25-3"></a>2026-11-25 | 只读接口的系统级单元也由单元生成器渲染（路径成为参数） | accepted |
| [ADR-A036](adr/ADR-A036-migration-requires-table.md) | <a id="d-2026-11-25-2"></a>2026-11-25 | 迁移文件可声明 `requires-table` —— 表不在本库就整文件跳过 | accepted |
| [ADR-A035](adr/ADR-A035-state-authority-three-places.md) | <a id="d-2026-11-25"></a>2026-11-25 | 状态权威落在三处 —— 唯一写入口、数据库级唯一性、触发器门禁 | accepted |
| [ADR-A034](adr/ADR-A034-installer-questions-deferred.md) | <a id="d-2026-10-15"></a>2026-10-15 | 安装器「身份 / 模型」两问后置 + 模型一问改两级菜单 —— 名单会腐坏，所以「调不到」≠「没有」 | accepted |
| [ADR-A033](adr/ADR-A033-outcome-not-guessed.md) | <a id="d-2026-10-13"></a>2026-10-13 | `outcome` 只填不猜 —— 无信号源时读数标「不可测」，并撤掉由假 0 推导的升档 | accepted |
| [ADR-A032](adr/ADR-A032-add-column-skip-absent-table.md) | <a id="d-2026-10-12-3"></a>2026-10-12 | 补列迁移在「表还不存在」时跳过（语句级预检的第三个「无事可做」形态） | accepted |
| [ADR-A031](adr/ADR-A031-business-line-storage-layering.md) | <a id="d-2026-10-12-2"></a>2026-10-12 | 业务线存储分层与引用闭合（作用域由引用推导，生长不分层） | accepted |
| [ADR-A030](adr/ADR-A030-business-line-tick-watermark.md) | <a id="d-2026-10-12"></a>2026-10-12 | 业务线分析接入复盘 tick（自己的水位线 + 事件条数判据，不起第二个定时器） | accepted |
| [ADR-A029](adr/ADR-A029-confirm-gate-track-level-rename.md) | <a id="d-2026-10-11-2"></a>2026-10-11 | 确认闸门消费统计档（`track_level` → `confirmation_level` 改名落地）；清单归属迁移解禁 | accepted |
| [ADR-A028](adr/ADR-A028-business-line-entity-container.md) | <a id="d-2026-10-11"></a>2026-10-11 | 业务线是**实体层容器**（不进技能分类）；命中统计补上「读」的腿并接置信档 | accepted |
| [ADR-A027](adr/ADR-A027-flute-a2a-optional-component.md) | <a id="d-2026-10-09"></a>2026-10-09 | 牧笛（A2A 消息总线）是**可选组件**：安装靠委派、状态靠 WARN、默认不启用 | accepted |
| [ADR-A026](adr/ADR-A026-migration-statement-presence-precheck.md) | <a id="d-2026-10-08-2"></a>2026-10-08 | 迁移执行做语句级存在性预检（两本 schema 真源任意顺序共存） | accepted |
| [ADR-A025](adr/ADR-A025-tool-policy-declared-unwired.md) | <a id="d-2026-10-08"></a>2026-10-08 | 工具策略声明表的口径 = 未接线不声明；守卫判据 = 干净进程评估 | accepted |
| [ADR-A024](adr/ADR-A024-flute-delivery-declared-not-sent.md) | <a id="d-2026-10-06-2"></a>2026-10-06 | 收尾归框架、意图归模型 —— 牧笛投递从「模型自己发」改为「声明 ＋ 框架写」 | accepted |
| [ADR-A023](adr/ADR-A023-remember-second-write-entry.md) | <a id="d-2026-10-06"></a>2026-10-06 | 给「Agent 自我记忆」开第二条写入入口 —— 新增 `remember`，闸门仍是唯一提取入口 | accepted |
| [ADR-A022](adr/ADR-A022-a2a-reply-by-origin.md) | <a id="d-2026-10-05"></a>2026-10-05 | A2A 回投的判据换轴 —— 按 origin 分角度，A2A 角度无条件不回投 | accepted |
| [ADR-A021](adr/ADR-A021-platform-wiring-factory.md) | <a id="d-2026-10-03-3"></a>2026-10-03 | 平台接线归工厂 —— 组装 / 配置 / 出站通道搬进插件目录 | accepted |
| [ADR-A020](adr/ADR-A020-adapter-lifecycle-plugin.md) | <a id="d-2026-10-03-2"></a>2026-10-03 | 适配器生命周期归插件 —— 只能经 `run()/stop()` 驱动 | accepted |
| [ADR-A019](adr/ADR-A019-platform-registry-first.md) | <a id="d-2026-10-03"></a>2026-10-03 | 平台注册表先行 —— 「登记」与「接线」解耦 | accepted |
| [ADR-A018](adr/ADR-A018-instance-provisioning-generator.md) | <a id="d-2026-09-27-2"></a>2026-09-27 | 实例供给标准化 —— 服务定义由生成器产出，配置类错误不按瞬时故障重试 | accepted |
| [ADR-A017](adr/ADR-A017-unified-execution-kernel.md) | <a id="d-2026-09-27"></a>2026-09-27 | 统一执行内核，身份与触发参数化 | accepted |
| [ADR-A016](adr/ADR-A016-capability-negotiation-method-exists.md) | <a id="d-2026-09-10-4"></a>2026-09-10 | 回执钩子用「方法存在即启用」做平台能力协商 | accepted |
| [ADR-A015](adr/ADR-A015-done-prefix-injected-once.md) | <a id="d-2026-09-10-3"></a>2026-09-10 | 完成前缀由工具层唯一注入，并按「首字符是否符号」幂等 | accepted |
| [ADR-A014](adr/ADR-A014-emoji-marker-keep-handle.md) | <a id="d-2026-09-10-2"></a>2026-09-10 | 表情标记移除失败时保留句柄 | accepted |
| [ADR-A013](adr/ADR-A013-citation-must-resolve-redline.md) | <a id="d-2026-09-10"></a>2026-09-10 | 引用合法性 = 能否在仓库内解析（红线 v3） | accepted |
| [ADR-A012](adr/ADR-A012-protected-change-channel.md) | <a id="d-2026-09-09"></a>2026-09-09 | 保护必留通道（受控变更 + 角色门槛 + 审计） | accepted |
| [ADR-A011](adr/ADR-A011-session-lineage-anchor.md) | <a id="d-2026-09-06"></a>2026-09-06 | 会话血缘用锚点，封存带原因 | accepted |
| [ADR-A010](adr/ADR-A010-a2a-state-machine-tool-layer.md) | <a id="d-2026-07-28"></a>2026-07-28 | A2A 协作的状态机下沉到工具层 | accepted |
| [ADR-A009](adr/ADR-A009-flow-template-from-skill-doc.md) | <a id="d-2026-07-12"></a>2026-07-12 | 流程模板从技能文档解析（而非硬编码） | accepted |
| [ADR-A008](adr/ADR-A008-resume-interrupted-session.md) | <a id="d-2026-07-08"></a>2026-07-08 | 网关重启后恢复「被中断」的会话 | accepted |
| [ADR-A007](adr/ADR-A007-single-db-shared-memory.md) | <a id="d-2026-07-04"></a>2026-07-04 | 单库共享记忆 | accepted |
| [ADR-A006](adr/ADR-A006-task-issue-never-delete.md) | <a id="d-2026-06-30"></a>2026-06-30 | 任务与需求永不删除，只归档 | accepted |
| [ADR-A005](adr/ADR-A005-imprint-storage-separation.md) | <a id="d-2026-06-29"></a>2026-06-29 | 加工层与存储层分离（刻印 / 印记） | accepted |
| [ADR-A004](adr/ADR-A004-gateway-adapter-profile-isolation.md) | <a id="d-2026-06-28-2"></a>2026-06-28 | 网关把平台差异下沉到适配器，实例按 profile 隔离部署 | accepted |
| [ADR-A003](adr/ADR-A003-provider-cache-per-model.md) | <a id="d-2026-06-28"></a>2026-06-28 | Provider 适配器按模型差异化缓存策略 | accepted |
| [ADR-A002](adr/ADR-A002-flow-first-task-model.md) | <a id="d-2026-06-27-2"></a>2026-06-27 | 流程优先 + 一个任务模型 | accepted |
| [ADR-A001](adr/ADR-A001-skills-three-layers.md) | <a id="d-2026-06-27"></a>2026-06-27 | 技能三层分类 | accepted |
<!-- ADR-INDEX:END -->
