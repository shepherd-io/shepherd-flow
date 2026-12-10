# 邮箱预置与首次登录认领（邀请表 · CLI · 嵌入令牌 claim）

面向「**没人登录过、也还没有 uid**」的入职场景：管理员按邮箱把人预置进项目，
本人第一次用企业 IAM 登录时由内核自动认出这个人并激活成员资格。

真源代码：`identity_invitations.py`（规则）、`identity_store.py::_SCHEMA`（表）、
`cli.py::_handle_project_invite`（人用入口）、`plugins/platforms/web/embed.py`（认领入口）。
评估与决策依据：`Obsidian 🎨 设计部/design-email-invitation-evaluation-2026-12-10.md`（D1–D8）。

## 一、机制是什么

三段，缺一段都不成立：

1. **导入**（CLI，离线）：读 CSV → 邮箱规范化 → **铸 uid** → 写租户级邮箱绑定 →
   写一行 `pending` 邀请（项目 + 角色 + 有效期 + 邀请人）。
2. **登录**（嵌入令牌）：门户在签名令牌里多带两个可选 claim —— `email`、
   `email_verified`。内核先用 `(workbench:<tenant>, user_id, sub)` 找老用户；
   找不到才看该邮箱有没有 pending 邀请。
3. **认领**（跨库 saga）：在 `identity.db` 一个 `BEGIN IMMEDIATE` 里绑 `sub` + 置
   `claimed`；提交后逐条 `authz.grant()` 落成员（`flow.db`），成功置
   `membership_state=applied`，失败置 `failed` / `needs_approval`。

**邀请不等于授予**：未认领的人没有 `project_members` 行，因此没有任何访问权。

## 二、为什么这样设计

- **邮箱是 claim，不是身份列**（D1）。身份只有 uid；邮箱是「怎么找到这个人」的一条绑定：
  `channel='workbench:<tenant>'`、`claim='email'`、`external_id=<email_norm>`、`scope='tenant'`。
  这样天然租户隔离 —— 同一邮箱在租户 A / B 是两个 uid，不会串。
- **导入时就铸 uid**（D2）。管理员能提前看到「这个人是谁」；认领时不需要再铸号，
  也就没有「并发首登铸两个号」的窗口。
- **认领是 saga 不是事务**（D3）。`project_members` 在 `flow.db`，身份在 `identity.db`，
  两库不能一个事务提交；硬做一个只会得到假原子性。崩在中间的结果是「身份已认领、
  成员待补」，由 `project invite reconcile` 补齐（授予是幂等 upsert，重试安全）。
- **只信可信签发方的 verified email**（D4）。MVP 的信任锚是嵌入令牌的租户 HS256 密钥；
  门户必须只在 IAM 明确断言 `email_verified=true` 时才写入该 claim。`email_verified`
  **只认布尔 `true`**，字符串 `"true"` 一律当未验证（解析歧义就是绕过口子）。
- **角色天花板校验两次**（D5）。导入时校验一次，认领时**再校验一次** ——
  邀请人可能在这期间被降权；那时不静默授予，置 `needs_approval` 等人类处理。

## 三、数据模型（identity.db，纯新增）

`identity_invitations`

- 身份与目标：`id` / `tenant` / `email_norm` / `email_raw` / `uid` / `project_id` / `role` / `invited_by`
- 两个状态：`state`（`pending` / `claimed` / `revoked` / `expired`）与
  `membership_state`（`pending` / `applied` / `failed` / `needs_approval`）
- 其余：`idempotency_key` / `expires_at` / `created_at` / `updated_at` /
  `claimed_at` / `claimed_sub` / `claim_issuer` / `revoked_at` / `revoked_by` / `revoke_reason`

索引：

- **部分唯一** `(tenant, email_norm, project_id) WHERE state='pending'` —— 重复导入是更新，
  而不长新行；撤销 / 过期 / 已认领的历史行必须能与新邀请并存（地址回收后重新邀请）。
- 普通 `(tenant, email_norm, state)`。
- **唯一** `idempotency_key WHERE idempotency_key <> ''` —— 批量重试不会重复建邀请。

`identity_invitation_events`（追加表）：`imported` / `claimed` / `claim_rejected` /
`revoked` / `expired` / `grant_applied` / `grant_failed`，带 `actor` 与 `detail`。

## 四、CLI

```bash
# 导入（CSV 必填列 email；role / project / expires_at 可按行覆盖；未知列只提示）
shepherd project invite import --tenant acme --project <项目> --role developer \
  --by <邀请人 uid> --expires 2026-12-24 --file people.csv [--dry-run] [--json]

# 查 / 撤销 / 补偿
shepherd project invite list --tenant acme [--project <项目>] [--state pending]
shepherd project invite revoke <invitation-id> --by <uid> --reason "..."
shepherd project invite reconcile [--limit 100]
```

- 导入报告分五类：`created` / `updated` / `skipped_duplicate` / `invalid` / `conflict`；
  **有 invalid 或 conflict 时退出码非 0**（脚本与 CI 据此判断）。
- `--dry-run` 走 `SAVEPOINT` + `ROLLBACK TO`：校验、解析、铸号全部照做，但**一行不落库**。
- `--by` 缺省时取默认项目唯一的 owner；没有就要求显式给（不猜）。
- `owner` 角色一律拒绝（`pending_human_approval`），提示走 `propose_grant` + 人类批准。

## 五、登录认领流程（`embed.resolve_uid`）

1. 校验令牌 → `tenant` / `sub` / `email` / `email_verified`（老令牌没有后两项 ⇒ 空 / `False`）。
2. 先查 `(workbench:<tenant>, user_id, sub)`；命中即老用户，**不碰邀请**。
3. 未命中 + 有 pending 邀请但邮箱未验证 ⇒ `email_verification_required`（403），
   **不铸新号、不绑 sub、不激活** —— 给这个 sub 另铸一个号就等于同一个人有两个身份。
4. 未命中 + 有 pending 邀请且邮箱已验证 ⇒ 认领：事务内重读邀请、校验 `sub` / `uid` 没有
   互斥绑定、绑 `sub`（`scope=tenant`）、批量置 `claimed`；提交后逐条授予。
5. 未命中 + 没有邮箱 or 没有邀请 ⇒ 走原有铸号逻辑，**行为逐字不变**；邀请保持 `pending`。
6. 任何绑定冲突（`sub` 已属别的 uid / 邀请的 uid 已绑别的 sub）⇒ `identity_conflict`（409），
   不改绑、不授予 —— 账号合并只能人工做。

本地查询：`EMBED_IDENTITY_DB` 指定身份库（缺省走 `SHEPHERD_IDENTITY_DB` / data dir）。

## 六、角色与安全

- 导入与认领都必须过「邀请人是项目有效成员，且角色不低于目标角色」；撤权即失效。
- 导入阶段**只校验不落成员**（不写 `project_members`）—— 邀请不等于授予。
- 自己邀请自己会被拦（`self_escalation`），与 `authz.grant` 的四条硬约束一致。
- 日志与报告里的邮箱**一律掩码**（`a***@example.com`）；CSV 原文件不落库；
  `email_raw` 只做展示与审计，匹配一律用 `email_norm`。
- 邮箱规范化只做 `strip()` + 整体 `lower()`（D7）：**不**去点号、**不**剥 plus tag ——
  那些规则只对部分邮箱成立，会把两个不同的人合并成一个。

## 七、过期

`expires_at` 由 `--expires` 解析（`YYYY-MM-DD` ⇒ 当天 23:59:59、`Nd` ⇒ 相对天数、
留空 ⇒ `SHEPHERD_INVITATION_TTL_DAYS`，缺省 7 天）。过期是**读时惰性判定**：
`pending` 查询自带 `expires_at > now` 条件，顺带把过期行置 `expired` 并留痕 ——
没有定时任务也能正确拒绝。

## 八、在哪里验证

- `tests/test_identity_invitations.py` —— 导入铸号 / 租户级绑定 / 幂等 / 过期 / 撤销 /
  角色天花板 / 跨库 saga 与 `reconcile` / 跨租户隔离 / dry-run / 邮箱掩码 / CLI 退出码。
- `tests/test_embed_claim.py` —— 令牌 claim 解析（`email_verified` 只认布尔 true）/
  三种登录分支（认领、拒绝、老流程）/ `sub` 冲突 / 403 与 409 的错误码。
- 回归：`tests/test_web_embed.py`（老令牌行为逐字不变）、
  `tests/test_identity_store.py`、`tests/test_flow_authz.py`。

## 九、边界（MVP 不做）

- 不发邀请邮件、不接 SMTP。
- 不做 OIDC / JWKS 直连：门户继续用现有 HS256 嵌入令牌，只是多带两个 claim。
- 不做 HTTP provisioning API、UI、批量上限与限流。
- 不做账号合并：冲突一律人工处理（`identity_conflict` / `needs_approval`）。
- 不做「邀请即授予」：成员行只在认领成功后出现。

## 十、对接方需要确认的两件事

1. 门户能否在签名令牌里带上 IAM 断言的 `email`（字符串）与 `email_verified: true`（**布尔**）。
2. 门户在邮箱未验证时**必须**不发 `email` 或把 `email_verified` 写成非 `true`；
   内核不替门户判断信任，只按 claim 执行。
