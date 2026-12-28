# ADR-A061: 配置读面以文件与扫描为准（`get` 契约 · list/show 让位文件系统）

- **ID**：ADR-A061
- **Date**：2026-12-02
- **Status**：accepted（落地 [配置与实例管理](../design/configuration.md) §2.1「读面」）
- **Context**：事实模型（同日的另一条 ADR）解决了「四个问题有没有字段」，但**谁来回答、答案从哪来**仍是空的。三个具体缺口：①没有命令能回答「这个键现在生效的值、来自哪一层」—— 只能读代码 + 猜 + 重启试试；②`profile show/validate` 认 registry 为真，而 registry 与 `profiles/` 长期不同步（真实实例里 7 个有配置的 Profile 全部没有登记，唯一的登记是一条没有配置的 orphan），于是「查自己」查不到；③死键只能靠人记（`capabilities.toolsets` 的零消费者写在代码注释里，`context.compression.threshold` 被误当成已接线）。备选：(a) `get` 从 registry 解析身份 —— 否决：那正是 ② 的病根，把过期索引当真相；(b) `dead` 由 schema 手写标记 —— 否决：同一个事实有了第二份来源，且已经有错（`context.compression.threshold` 的 note 声称 run_feishu 在读它，实际读的是旧键 `model.compress_threshold`）；(c) 三个 profile 命令各读一半（show 读 registry、list 读 registry、get 读文件）—— 否决：同一条事实三种答案；(d) 「末段不存在就新建」继续留着 —— 否决：拼错的键名会变成永远没人读的死键。
- **Decision**：
  1. **身份真源 = `profiles/<id>/profile.yaml` 存在**。`get` 完全不读 registry；`list` 分三区（有配置 / 只有 `device_id` / registry orphan）；`show` 以 YAML 为身份字段，registry 只作派生元数据注解，不一致时打 `PROFILE_METADATA_STALE` 到 stderr（**一条事实，不造第二份真相**）。
  2. **`dead` / `refs` 由扫描得出**（`src/shepherd/config_consumers.py`：AST + 三个读入口 + 常量/包装函数/子树选择器识别），豁免命名空间与「块级变量键」读取的块**不判死**；展示层（`profile_cli/`）不算消费者 —— 否则每个键都会被自己判活。
  3. **`get` 契约固定**：人读一行 + `--json` 固定字段（含 `schema_version`）/ 前缀 ⇒ 子树 / `--all` 全量 + 末尾「未知键 / 死键」/ `--only-alive` 给脚本；退出码 `0/1/2/3`（命中 / 键不存在 / 配置读不了或校验失败 / profile 不存在）。
  4. **事实表是构建产物**：`scripts/gen-config-table.py` 生成 `docs/design/configuration-facts.md`，CI 以 `--check` 比对；不手改。
  5. **`registry sync` 本阶段只有 `--dry-run`**：打印「将插入 N 条 + orphan」不写盘；写入面随 `set` 接线。
- **Consequences**：四个问题第一次有命令可查、有字段可核；死键与未知键从「注释里的自述」变成「可复现的扫描结果」。代价：①扫描是**静态与保守**的 —— 变量键、跨模块常量只能记「动态读取」而不能给行号，宁可说「不能判死」也不谎报死键；②`dead` 依赖扫描器准确性，扫描器本身成为被测对象（`tests/test_config_consumers.py` 用合成样本钉住五种形态）；③`profile show` 的输出形态变了（字段来源改为 YAML），依赖旧 registry 字段的脚本会看到变化；④`registry sync` 的写入面缺席期间，登记仍会落后于文件 —— 但**落后不再影响任何读命令的正确性**，这正是本次决策的目的。
- **Related**：[配置与实例管理](../design/configuration.md)（§2.1 事实模型 / 读面）、[配置事实表](../design/configuration-facts.md)、`src/shepherd/config_consumers.py`、`src/shepherd/profile_cli/get.py`、`src/shepherd/profile_cli/facts.py`、`src/shepherd/profile_cli/filesystem.py`、`src/shepherd/profile_cli/registry_sync.py`、`scripts/gen-config-table.py`
