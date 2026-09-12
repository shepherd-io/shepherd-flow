-- 019: cron Story 触发 + 多智能体协作
--
-- 背景：010 建了 cron_jobs（任务定义），017 补了运行态与租约，018 补了归属/执行体
-- 分级/结果交付。本批（docs/design/scheduling.md §2.3 + §五）需要：
--   1) 任务定义可声明引用 **Flow 模板 + 技能集**（§五 5.2 编排声明；skills 列已存在，
--      本批补 flow 引用）—— 让接手的智能体知道自己处于哪个阶段，而非各自重新推断
--   2) **Story 绑定模式**（§2.3）：单例 / 每次新建 / 窗口期 —— 定时任务作为 Story 的
--      定时触发器，到点执行时定位/复用 Story 实例，而不是每次新建
--   3) **静态编排**（§五 5.3）：任务定义时确定「步骤 + 承接者」，依赖由看板父任务关系
--      表达（steps = JSON 数组）；本批不支持动态编排
--
-- 与 runtime.db 的关系：本文件是「新鲜安装与测试」的权威 schema；
-- 生产 runtime.db 由 cron/storage.py 的 ensure_schema() 自愈补齐。

-- 参与程度为 hybrid / agent 的任务可引用 Flow 模板（script 任务不建 Story，§十二）
ALTER TABLE cron_jobs ADD COLUMN flow TEXT;

-- Story 绑定模式：none（不建 Story，默认，向后兼容）/ singleton（单例复用）/
-- per_run（每次新建）/ window（窗口期滚动）
ALTER TABLE cron_jobs ADD COLUMN story_binding TEXT NOT NULL DEFAULT 'none';

-- 窗口期粒度（仅 story_binding='window'）：day | week | month
ALTER TABLE cron_jobs ADD COLUMN story_window TEXT;

-- 静态编排步骤（仅 hybrid / agent）：JSON 数组 [{title, assignee, body?}, ...]
-- 顺序 = 执行顺序；依赖由看板父任务关系表达（第 N 步的父 = 第 N-1 步的任务）
ALTER TABLE cron_jobs ADD COLUMN steps TEXT;

-- Story 实例绑定索引（§2.3）：任务声明绑定模式，运行时「定位/复用」而非每次新建。
-- binding_key 由绑定模式派生：singleton → ''（恒定）；per_run → 运行标记（每次唯一）；
-- window → 窗口键（如 week:2026-W37，同一窗口内复用）。
CREATE TABLE IF NOT EXISTS cron_story_bindings (
    job_id       TEXT NOT NULL,
    binding_key  TEXT NOT NULL,
    story_id     TEXT NOT NULL,
    mode         TEXT NOT NULL,
    window_key   TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    last_used_at TEXT,
    PRIMARY KEY (job_id, binding_key)
);

CREATE INDEX IF NOT EXISTS idx_csb_story ON cron_story_bindings(story_id);
