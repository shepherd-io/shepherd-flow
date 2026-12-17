-- 047: agent run 指令消息（checkpoint 边界投递 + worker ack）
-- Run messages · 0.3.0 S2c2 · design docs/design/agent-branches.md §18.2
-- （人类 / 父 run 的指令消息：只在 checkpoint 边界或 resume 响应里投递，绝不并发推送）
--
-- 对应代码：
--   src/shepherd/flow/agent_run_messages.py（入队 / 读取 / 边界投递 / ack）
--   src/shepherd/flow/agent_branch_store.py（行读写：insert_message / list_messages / mark_messages_delivered / ack_messages）
--   src/shepherd/flow/agent_run_lifecycle.py（checkpoint 边界 / resume 投递）
--   src/shepherd/api/app.py（GET/POST /v1/agent-runs/{runId}/messages；POST .../messages:ack）
--   src/shepherd/flow/db.py（同一 DDL 的运行时自愈副本）
--
-- requires-table: agent_runs
--
-- 口径：
--   * ``status``：``queued``（已入队，未投递）→ ``delivered``（随 checkpoint / resume
--     响应交给 worker）→ ``acked``（当前 active attempt 消费后显式确认）。
--   * ``kind``：``instruction``（要求 worker 执行 / 调整）| ``note``（补充信息，不改方向）。
--   * ``delivered_checkpoint_id``：在哪一个 checkpoint 边界投递（resume 投递时记
--     恢复所用的 verified checkpoint）。
--   * ``request_id``：可选的发送方幂等键；同 run 内非空 ``request_id`` 唯一（部分唯一索引）。
--   * ``body``：发送方原文（非 CoT / 非完整对话）；上限 4000 字符，命中密钥模式整条拒绝
--     不落库。
--   * 不 append-only：status / delivered_* / acked_at_ms 需要被更新；事实事件在
--     ``agent_events``（append-only 触发器保护）。

CREATE TABLE IF NOT EXISTS agent_run_messages (
  message_id              TEXT PRIMARY KEY,
  run_id                  TEXT NOT NULL,
  sender_uid              TEXT NOT NULL DEFAULT '',
  kind                    TEXT NOT NULL DEFAULT 'instruction'
                          CHECK (kind IN ('instruction', 'note')),
  body                    TEXT NOT NULL,
  status                  TEXT NOT NULL DEFAULT 'queued'
                          CHECK (status IN ('queued', 'delivered', 'acked')),
  request_id              TEXT NOT NULL DEFAULT '',
  created_at_ms           INTEGER NOT NULL,
  delivered_at_ms         INTEGER,
  delivered_checkpoint_id TEXT,
  acked_at_ms             INTEGER,
  FOREIGN KEY (run_id) REFERENCES agent_runs(run_id) ON DELETE CASCADE
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_arm_run_request
  ON agent_run_messages(run_id, request_id) WHERE request_id != '';
CREATE INDEX IF NOT EXISTS idx_arm_run_status
  ON agent_run_messages(run_id, status, created_at_ms);
