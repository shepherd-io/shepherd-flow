"""Gateway-scoped agent tools · 只在网关语境下才有意义的工具.

这里的工具依赖**当前消息上下文**（chat_id / 发言人 / 会话），由网关在每条消息
处理前注入；CLI / cron 场景没有该上下文 ⇒ 工具内 fail-closed 拒绝。

- :mod:`project_admin` —— ``bind_project``（群 → 项目绑定 / 解绑）。
"""
