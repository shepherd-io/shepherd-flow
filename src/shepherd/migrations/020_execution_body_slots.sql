-- 020: 框架 SOUL 执行体的排班槽位（刻印者 / 复盘者的独立载体）
--
-- 背景：docs/design/learning-loop.md §6.3 + docs/design/scheduling.md §1.3（载体轴）。
-- 槽位触发的职责不能住在宿主进程内：宿主重启 ⇒（a）正在跑的那一轮直接丢；
-- （b）排班时钟回到起点。独立进程 ＋ **槽位落库** ＋ 漏跑补执行是这一格的答案，
-- 三件事缺一不可 —— 本表就是「槽位落库」那一件：每个槽位跑完（成功 / 失败 /
-- 补跑）都落一行，于是「停机期间欠了几轮、补了几轮、放弃了几轮」可计算。
--
-- 每行 = 一个槽位的一次执行：
--   body        执行体名（imprint / review）—— 与框架 SOUL 名、配置键同名
--   profile_id  归属 profile（身份来源；人格来自框架、身份来自部署）
--   slot_at     槽位时刻（**本地时间**，锚在网格上；不是 ran_at）
--   ran_at      实际执行时刻（停机补跑时与 slot_at 不同 —— 两者都要留）
--   status      ok / error / ...（失败也落库，绝不静默）
--   detail_json 本轮摘要（截断至 4000 字符）
--
-- ⚠️ 与 runtime.db 的关系：本文件是「新鲜安装与测试」的权威 schema；
-- 生产 runtime.db 由 process/execution_body.py::ensure_slot_schema() 自愈补齐
-- （与 cron/storage.py 同一模式）—— 两处 DDL 必须逐列一致，改一处要改两处。
--
-- ⚠️ 时间戳一律**显式写入**、不依赖列 DEFAULT（生产库的表可能是旧形态：
-- learning_events 的 created_at 就因无 DEFAULT 而落过 NULL）。

CREATE TABLE IF NOT EXISTS execution_body_slots (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    body        TEXT NOT NULL,
    profile_id  TEXT,
    slot_at     TEXT NOT NULL,
    ran_at      TEXT,
    status      TEXT,
    detail_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_execution_body_slots_lookup
    ON execution_body_slots(body, profile_id, slot_at);
