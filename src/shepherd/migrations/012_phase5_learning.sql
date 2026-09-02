-- 012: Phase 5 — 学习闭环数据模型
-- 
-- 为 memories 表添加：
-- - contradiction_flag: 标记被检测到矛盾的记忆
-- - superseded_by: 指向取代此记录的新记忆 ID
--
-- 新增 learning_events 表：
-- - 记录学习闭环中的关键事件（冲突裁决、技能生成、反思报告）

ALTER TABLE memories ADD COLUMN contradiction_flag INTEGER DEFAULT 0;
ALTER TABLE memories ADD COLUMN superseded_by INTEGER REFERENCES memories(id);

CREATE TABLE IF NOT EXISTS learning_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    event_type    TEXT NOT NULL,          -- 'conflict_resolved', 'skill_generated', 'reflection_run', 'contradiction_detected'
    profile_id    TEXT,                   -- 关联的 Agent Profile
    summary_json  TEXT,                   -- JSON 事件摘要
    created_at    TEXT DEFAULT (datetime('now', 'localtime'))
);

CREATE INDEX IF NOT EXISTS idx_learning_events_profile
    ON learning_events(profile_id, event_type);
