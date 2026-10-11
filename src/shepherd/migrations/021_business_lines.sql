-- 021: 业务线（实体层容器）登记表
--
-- 背景：docs/design/business-line.md §三.2（存储与版本）+ docs/ADR.md 2026-10-11。
--
-- 业务线定义**落仓库、可审阅、可 diff**（``src/shepherd/flow/business_lines/*.yaml``）；
-- 本表是运行期**登记 + 版本**面：每次改动产生**新版本号**，命中事件模型的
-- ``rule_version`` 与之对应 —— 没有这一步，「当时生效的是哪一版规则」无法回溯，
-- 统计闭环的验证（对比改动前后窗口）就无从比对。
--
-- 列语义：
--   key              稳定标识（人类可读，如 ops-check）
--   name             显示名
--   definition_json  定义快照（BusinessLine.to_dict 的 JSON 序列化，键序固定）
--   version          定义版本号（每次 upsert 递增）
--   created_by       登记方（留痕）
--   created_at       首次登记时间
--   updated_at       最近一次改动时间
--
-- ⚠️ 与 flow.db 的关系：本文件是「新鲜安装与测试」的权威 schema；生产 flow.db
--（可随时重建、**不走 MigrationRunner**）由 ``flow/db.py::ensure_schema()`` 幂等自愈
-- 补齐（与 migrations/020 execution_body_slots 同一模式）—— 两处 DDL 必须**逐列一致**，
-- 改一处要改两处。
--
-- ⚠️ 时间戳一律**显式写入**，不依赖列 DEFAULT（生产库的表可能是旧形态）。

CREATE TABLE IF NOT EXISTS business_lines (
    key             TEXT PRIMARY KEY,
    name            TEXT NOT NULL DEFAULT '',
    definition_json TEXT NOT NULL DEFAULT '{}',
    version         INTEGER NOT NULL DEFAULT 1,
    created_by      TEXT NOT NULL DEFAULT '',
    created_at      TEXT,
    updated_at      TEXT
);
