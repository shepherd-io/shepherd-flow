-- 059: 内核事件订阅定义（0.5.0 · #317 4B）
-- Event subscriptions · kernel-side subscription policy
--
-- 对应设计：docs/design/api-and-state-integrity.md §10.2（订阅定义）
--           docs/contracts/api-v1.yaml（Subscription / /v1/projects/{projectId}/subscriptions）
-- 对应代码：src/shepherd/flow/subscriptions.py（校验 / 投影）
--           src/shepherd/flow/commands.py（create/update/pause/resume/reset/delete）
--           src/shepherd/flow/db.py（RUNTIME_REQUIRED_TABLES + ensure_schema 同构建表）
--
-- 为什么需要：
--   * 0.5.0 的「无人值守协作闭环」要让人类 / 智能体声明「哪些事件值得通知或唤醒」。
--     内核只存**订阅策略**（谁订阅、订阅哪些事件、过滤条件、mode、state、epoch）；
--     投递游标 / 已发记录 / 通道目标都在 notify 桥（4C），内核一律不存 ——
--     两边各自的真源不混。
--
-- 口径：
--   * ``id``：``sub_`` + 随机十六进制（内核生成，不接受外部指定）。
--   * ``event_types``：非空 JSON 数组，元素是 ``domain_events.action`` 的 glob
--     模式（``*`` / ``?`` / 精确值）；每项 ≤128 字符、最多 50 项、去重后保存。
--   * ``filters_json``：JSON 对象，只允许 ``resource_types`` 与顶层 ``payload``
--     精确匹配；``{}`` 表示不过滤。
--   * ``mode``：``notify`` / ``wake``，创建时确定、不可变（换 mode 或换订户 =
--     删除重建 —— 避免未重新授权 owner 就被改成 wake）。
--   * ``state``：``active`` / ``paused``；``paused`` 期间定义与 epoch 保留。
--   * ``epoch``：初始 1；只有显式 reset-cursor 才 +1（桥按 epoch 判旧游标失效）。
--   * 不存 target / channel / cursor / delivered / 失败计数（那是 4C 的 notify.db）。
--   * 项目删除时清理该项目的订阅行（``commands.delete_project``）；审计事件
--     （``domain_events``）不删。
--
-- 索引：
--   * ``idx_event_sub_project(project_id, state, mode)`` —— 桥按项目取 active 订阅；
--   * ``idx_event_sub_subscriber(project_id, subscriber_uid)`` —— 按项目 + 订户查。
--
-- 旧库兼容：本文件与 ``flow/db.py::ensure_schema()`` 的 ``CREATE TABLE IF NOT EXISTS``
--   逐列一致（**改一处要改两处**）；生产 flow.db 由 ensure_schema 自愈建表，
--   本文件是同一件事的可审阅契约与 repair 基线。

CREATE TABLE IF NOT EXISTS event_subscriptions (
  id TEXT PRIMARY KEY,
  project_id TEXT NOT NULL,
  subscriber_uid TEXT NOT NULL,
  event_types TEXT NOT NULL,
  filters_json TEXT NOT NULL DEFAULT '{}',
  mode TEXT NOT NULL DEFAULT 'notify'
       CHECK (mode IN ('notify','wake')),
  state TEXT NOT NULL DEFAULT 'active'
       CHECK (state IN ('active','paused')),
  epoch INTEGER NOT NULL DEFAULT 1,
  created_by TEXT NOT NULL,
  created_at_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_event_sub_project
  ON event_subscriptions(project_id, state, mode);

CREATE INDEX IF NOT EXISTS idx_event_sub_subscriber
  ON event_subscriptions(project_id, subscriber_uid);
