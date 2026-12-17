-- 046: agent wake inbox（子 run 终态 / 可操作 waiting → 父 run 唤醒收件箱）
-- Wake inbox · 0.3.0 S2c1 · design docs/design/agent-branches.md §18.2（状态是唯一真相；终态 /
-- 可操作 waiting 写 event，按 parent_run_id 投递父 run wake inbox；可重放、可去重）
--
-- 对应代码：
--   src/shepherd/flow/agent_wake_inbox.py（投递 / 补齐 / 读 / ack / 消费）
--   src/shepherd/flow/agent_branch_store.py（行读写：insert_wake / list_wake_inbox / ack_wake_inbox）
--   src/shepherd/flow/agent_run_lifecycle.py（finish / cancel 投递；claim / resume 补齐 + 消费）
--   src/shepherd/api/app.py（GET /v1/agent-runs/{runId}/wake-inbox；POST .../wake-inbox:ack）
--   src/shepherd/flow/db.py（同一 DDL 的运行时自愈副本）
--
-- requires-table: agent_runs
--
-- 口径：
--   * 唯一键 ``(run_id, source_run_id, event_id)``：同一条子 run 终态 / waiting 事件
--     重复投递、重试、父崩溃后扫描补齐都只落一行（INSERT OR IGNORE 去重）。
--   * ``run_id`` = **接收方**（父 run）；``source_run_id`` = 触发唤醒的子 run；
--     ``event_id`` 指向子 run 的 ``agent_events.event_id``（``run.succeeded`` /
--     ``run.failed`` / ``run.cancelled`` / ``run.waiting``）。
--   * ``consumed_at_ms``：接收方 worker claim / resume 时消费（NULL = 未消费可读）。
--   * ``acked_at_ms``：显式 ack 后置位（NULL = 未 ack；默认读取只返回未 ack）。
--   * ``payload_json`` 只放摘要事实（状态 / waiting_reason / attempt no / error_code
--     等），不含密钥与完整对话；写入前经脱敏（密钥模式替换成 ``[redacted]``）。
--   * 不 append-only：consumed / acked 两列需要被更新；事件事实本身在
--     ``agent_events``（append-only 触发器保护）。

CREATE TABLE IF NOT EXISTS agent_wake_inbox (
  wake_id        TEXT PRIMARY KEY,
  run_id         TEXT NOT NULL,
  source_run_id  TEXT NOT NULL,
  event_id       TEXT NOT NULL,
  kind           TEXT NOT NULL,
  payload_json   TEXT NOT NULL DEFAULT '{}',
  created_at_ms  INTEGER NOT NULL,
  consumed_at_ms INTEGER,
  acked_at_ms    INTEGER,
  UNIQUE (run_id, source_run_id, event_id),
  FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_awi_run_created
  ON agent_wake_inbox(run_id, created_at_ms);
CREATE INDEX IF NOT EXISTS idx_awi_run_acked
  ON agent_wake_inbox(run_id, acked_at_ms);
CREATE INDEX IF NOT EXISTS idx_awi_source
  ON agent_wake_inbox(source_run_id);
