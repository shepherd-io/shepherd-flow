# ADR-A060: 配置事实模型与智能体写权限边界

- **ID**：ADR-A060
- **Date**：2026-12-02
- **Status**：accepted（落地 [配置与实例管理](../design/configuration.md) §2.1–§2.4）
- **Context**：配置**能跑**，但回答不了四个问题：这个键现在生效的值是多少、来自哪一层、改了哪个进程什么时候生效、它到底有没有消费者。三处具体症状：①`SHEPHERD_OVERRIDE_*` 用单下划线切分路径，`MODEL_CONTEXT_LENGTH` 被切成 `model.context.length` 后静默丢弃，且路径不存在时也静默返回 —— 部署期覆盖**看起来配了、实际没生效**；②同一个「压缩阈值」有两个名字（`context.compression.threshold` 与 `model.compress_threshold`），其中一个零消费者，而消费方读的是另一个；③`profile show/validate` 依赖一张与文件系统不同步的注册表，真实实例查不到自己。备选：(a) 只补 `get`/`set` 两个命令 —— 否决：命令只是入口，回答不了「来源 / 生效 / 死键」，问题会原样搬到新命令里；(b) 在 schema 里人工登记每个键的消费点行号 —— 否决：行号必然漂移，漂移的事实表比没有更危险；(c) 把某个模型族的窗口写成全局默认 —— 否决：换模型即错，且错得没有声音；(d) 用 `set` 里的 if-else 黑名单表达写权限 —— 否决：权限口径散在代码里，无法被测试与文档引用。
- **Decision**：
  1. **默认值只有一份**（`DEFAULT_CONFIG`）。`CONFIG_SCHEMA` 只存「无法从代码推导」的元数据（类型 / 生效时机 / 可写角色 / 弃用别名），**不存值**，也不设兼容常量。
  2. **消费者不登记**，由 `scripts/gen-config-table.py` 扫描生成 `docs/design/configuration-facts.md`，CI 以 `git diff --exit-code` 比对。
  3. **读入口只有两个**（`load_config_value` / `load_feature_flag`）：对未声明路径 `raise`；裸 `.get()` 链视为违规。`live` 语义因此由读取形态保证，不靠人手声明。
  4. **生效四态** `startup | live | process | never`；`never` 用于死键。`restart` 的单元名取单一真源，默认拒绝自重启，就绪判据是「单元 active + 就绪文件时间戳晚于重启时刻」，不是 `active` 本身。
  5. **窗口是模型属性**：`model.context_length` 默认 `None`，解析顺序 显式 → 模型目录 → 内置族表 → `256_000` + 一次性告警；低于 `64_000` 或高于已知窗口一律 error。**有效阈值与声明阈值分开**：窗口 `< 512_000` 时有效阈值 `max(threshold, 0.75)`（只上调），触发点按 `(窗口 − max_tokens) × 有效阈值` 计。
  6. **写权限三档**（`agent` / `human` / `none`）写在 schema 里；凭据只许写 `*_env` 引用。
- **Consequences**：配置从「能跑」变成「可解释」—— 四个问题各自有命令与字段可查；死键与未知键第一次可被机器发现。代价：①`KeySpec` 需要人工维护两列（生效时机 / 可写角色），腐坏风险用「覆盖度测试 + 死键快照」兜，而不是靠自觉；②`TokenBudget(context_limit=…)` 由带默认改为必填（构造签名破坏，记 CHANGELOG）；③解析链引入一次「兜底 256K」的假设，对小窗口模型是偏大的值 —— 用一次性告警把它喊出来，不静默；④**三档写权限是护栏不是鉴权**：同 OS 用户下 CLI 拦不住有意越权，价值在「误触被挡、越权留痕」，真正的边界在单元环境文件权限、审批引擎与工具执行层。
- **Related**：[配置与实例管理](../design/configuration.md)（§2.1 事实模型 / §2.2 生效语义 / §2.3 窗口与预算 / §2.4 权限边界）、`src/shepherd/config_loader.py`、`src/shepherd/config_schema.py`、`src/shepherd/config_validator.py`、`src/shepherd/providers/model_catalog.py`、`src/shepherd/context/budget.py`
