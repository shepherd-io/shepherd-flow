-- 对外 API 凭据 · agent_keys（一机一把、只存哈希）· 迁移编号 025
--
-- 对应设计：docs/design/api-and-state-integrity.md §4.1（API 凭据）/ §4.4（撤权三粒度）
-- 对应契约：docs/contracts/api-v1.yaml `components.securitySchemes.bearerAuth`
--
-- 为什么在 flow.db 而不在身份账本（identity.db）：
--   * 内核身份账本把库文件收到 0600（identity_store._restrict_permissions），
--     而本卡要求「API 进程与 CLI 不同用户」——两个要求同时成立时，API 进程**读不到**
--     identity.db。凭据表必须落在 API 进程可读的那一侧（flow.db 0640 + 目录 0750）。
--   * 归属关系仍只有一处：uid 是 identity.db 的 uid，这里只放「凭据 → uid」的映射。
--
-- 三条纪律（结构上落死，不靠调用方自觉）：
--   1. **只存哈希**：key_hash = sha256(明文)，明文永不落库、永不回显。
--   2. **uid 只来自这一列**：验凭据时不得从 token 文本 / 请求体 / 普通 Header 取身份。
--   3. **aud 精确匹配**：aud 是受众字符串，服务端按自己配置的 audience 做**整体相等**
--      比较（不认前缀、不认包含）。aud 不符与过期是两件事，错误码分开。
--
-- requires-table: flow_stories
--
-- 🔴 运行时由 ensure_schema 落地：本文件是**可审阅的契约与 repair 基线**；生产
--    ``flow.db`` 不跑 MigrationRunner，``agent_keys`` 表由
--    ``src/shepherd/flow/db.py::_ensure_state_integrity_schema()`` 在运行时幂等补齐
--    （同 migrations/020 的口径）。**改本文件必须同步改那里**，否则 api/ 认证会
--    因为「迁移有表、生产库没有」而永远 503。
--
-- 幂等：全部 IF NOT EXISTS；不插任何数据行（没有默认凭据 = 装完谁也进不来，
-- 必须显式铸一把，这是有意的「默认拒绝」）。

CREATE TABLE IF NOT EXISTS agent_keys (
  key_hash      TEXT PRIMARY KEY,               -- sha256(明文) 十六进制
  uid           TEXT NOT NULL,                  -- 凭据所属主体（identity 账本的 uid）
  label         TEXT NOT NULL DEFAULT '',        -- 机器标识（一机一把：换机另铸）
  aud           TEXT NOT NULL,                  -- 受众：必须与服务端 audience 精确相等
  status        TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active','revoked')),
  authz_epoch   INTEGER NOT NULL DEFAULT 0,     -- 签发时的授权纪元（账号侧抬高 ⇒ 作废）
  created_at_ms INTEGER NOT NULL,
  expires_at_ms INTEGER,                        -- NULL = 不过期（吊销靠 revoke）
  revoked_at_ms INTEGER                         -- 非 NULL = 已吊销（留痕，不删行）
);

CREATE INDEX IF NOT EXISTS idx_agent_keys_uid ON agent_keys(uid, status);
