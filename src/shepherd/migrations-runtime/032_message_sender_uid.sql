-- 032: 发言人统一身份 uid —— 让「名字」只是展示层，「人」有稳定键
--
-- carrier-db: runtime
--
-- 为什么需要：
--   messages.sender_id 存的是飞书 open_id，而 open_id 是**应用级**的 ——
--   同一个人在不同智能体下各有一个 open_id（实测跨 App 邀请报
--   99992361 open_id cross app）。跨智能体认人不能靠它。
--
--   union_id（tenant 范围内跨应用稳定）经 UIDRes 铸成 16 位 uid，
--   入口层已把它放在 InboundMessage.user_id 上；这里落库。
--
-- 语义：
--   sender_name  TEXT  展示名，可变、可重名 —— 只给人看，绝不当键
--   sender_id    TEXT  open_id / bot 名 / app id —— 回发与成员查询用
--   sender_uid   TEXT  统一身份 uid —— 跨智能体认人用；未识别时回落 open_id
--
-- 兼容：
--   老行一律空串（不知道就是不知道，不猜）；新行按入口身份填。
--   老库由 SessionManager._ensure_message_sender_columns 幂等补列，
--   本迁移只负责在版本链上留痕 + 建索引。

ALTER TABLE messages ADD COLUMN sender_uid TEXT NOT NULL DEFAULT '';

CREATE INDEX IF NOT EXISTS idx_messages_sender_uid
    ON messages (sender_uid);
