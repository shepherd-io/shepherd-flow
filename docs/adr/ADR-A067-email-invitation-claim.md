# ADR-A067: 人员预置用「邮箱邀请 + 首次可信登录认领」，邮箱是 claim 不是身份列

- **ID**：ADR-A067
- **Date**：2026-12-10
- **Status**：accepted（落地 [邮箱邀请与首次登录认领](../design/email-invitations.md) · `src/shepherd/identity_invitations.py`、`src/shepherd/plugins/platforms/web/embed.py`）
- **Context**：接入方的项目里常常是「人还没登录过」。需要提前把这个人放进项目、分好角色，等他第一次用企业 IAM 登录时自动接上。备选：(a) 让管理员等到人先登录、拿到 uid 再授予 —— 否决：入职第一天没人能进项目，而且管理员得盯着；这一条就是最初的需求来源。(b) 用邮箱当身份主键 —— 否决：邮箱会改、会回收，同一个人在多个租户本来是两个身份，把邮箱写进 `identities` 会让「换租户 = 换人」这件事无法表达。(c) 发邀请邮件、点链接注册 —— 否决：接入方已有 IAM，多一套注册是重复造轮子，还会造出「未登录却可访问」的账号。(d) 预置一个「空账号」占位 —— 否决：任何未登录的账号都是可被抢注的风险面。
- **Decision**：
  1. **邮箱只是 claim**：绑定键 `(workbench:<tenant>, email, <email_norm>)`、`scope='tenant'`，同一邮箱在两个租户是两个 uid；`identities` 表不加邮箱列（D1）。
  2. **导入即铸 uid**，邀请行自带这个 uid；认领只绑 `sub`、不铸号，所以没有「并发首登铸两个号」的窗口（D2）。
  3. **认领是 saga 不是事务**：邀请行在身份库、成员在业务库，先在一个 `BEGIN IMMEDIATE` 里绑 `sub` + 置 `claimed`，提交后逐条 `authz.grant()`；失败留 `failed` / `needs_approval`，由 `project invite reconcile` 重放（授予是幂等 upsert）（D3）。
  4. **只信可信签发方断言的 verified email**：`email_verified` 只接受布尔 `true`；未验证就拒绝自动认领（`email_verification_required`），**不**为这个 `sub` 另铸号（否则一人两身份）（D4）。
  5. **角色天花板校验两次**（导入 + 认领）；`owner` 一律拒绝，必须走 `propose_grant` + 人类批准（D5）；绑定冲突不改绑（`identity_conflict`），账号合并只能人工做（D6）。
  6. **邀请 ≠ 授予**：未认领的人没有成员行，因此没有任何访问权。
- **Consequences**：老令牌（不带 `email` / `email_verified`）行为逐字不变，接入方可以分批升级门户；代价是「有邀请但令牌没带邮箱」时人会按老流程铸新号、邀请留在 `pending` —— 这是可接受的降级，不需要额外机制。跨库 saga 意味着崩溃后短暂出现「已认领、未授予」，靠 `reconcile` 收敛而不是追求假原子性。未做：发信、OIDC/JWKS 直连、provisioning HTTP API、账号合并、邀请即授予。
- **Related**：[邮箱邀请与首次登录认领](../design/email-invitations.md) · [统一身份](../design/unified-uid.md) §4.6 · [嵌入式对话](../design/embed-chat.md) 令牌 claim · `src/shepherd/identity_invitations.py` · `src/shepherd/plugins/platforms/web/embed.py`
