"""Flow Engine — Story/Phase/Task 数据库 + 进度报告工具.

Flow 是牧羊人智能体框架的流程引擎：
- LLM 自己规划 Phase 和 Task，通过 story_flow(action='progress') 汇报进度
- story_flow 的 advance / complete 由系统验证（L3 门禁检查）
- progress_log 表为 LLM 提供长上下文漂移的"外部记忆锚点"

Design: Flow 流程引擎优化方案 v1.0
Design: docs/design/flow-engine.md
"""