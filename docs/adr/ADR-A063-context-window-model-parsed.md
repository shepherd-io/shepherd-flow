# ADR-A063: 窗口由模型解析，压缩三数分离（声明 / 生效 / 触发点）

- **ID**：ADR-A063
- **Date**：2026-12-03
- **Status**：accepted（落地 [配置与实例管理](../design/configuration.md) §2.3；决策 D8/D9）
- **Context**：压缩四键 `context.compression.*` 在 Phase 1 是**零消费者** —— 压缩恒开、阈值读的是旧键 `model.compress_threshold`，`target_ratio` / `protect_last_n` 只存在于构造参数默认值里。窗口则相反：它被写成全局默认（历史 `128000` → `131072`），等于用一只智能体的窗口套所有智能体。此外触发点用 `int(threshold × context_limit)`，**没扣输出预算**；小窗口（128K）按 0.5 触发意味着半窗就压缩；`enabled: false` 一旦被当作「换个阈值」就会静默改变语义。备选：(a) 保留全局默认窗口、只把 128000 改成更大的数 —— 否决：换模型仍然沉默地错，只是错得晚一点；(b) `enabled: false` 实现成「阈值设为 1.0」—— 否决：那仍然会压缩，只是压得晚，与「关」是两件事；(c) 未知模型直接报 error —— 否决：名单必然补不全，硬报错只会让人绕过校验；(d) 迁移脚本顺手把 `context_length` 换成新默认 —— 否决：窗口是部署者的决定，脚本替他做决定就是替部署事故埋单；(e) 三处（网关 / 网页端 / CLI）各自解析窗口 —— 否决：这是本仓反复出现的「双份真相」病。
- **Decision**：
  1. **窗口只有一个算子**（`src/shepherd/context/window.py::resolve_context_window`）：显式声明 → `model_catalog.context_window` → 内置族表（**最长前缀**）→ `256_000` + 一次性告警（按 `model+provider` 去重）。解析结果带来源（`explicit|catalog|family|fallback`），网关 / 网页端 / CLI / `get` / `doctor` 全部引用它。
  2. **有效阈值 raise-only**：窗口 `< 512_000` 时 `effective = max(threshold, 0.75)`；触发点 = `(context_length − max_tokens) × effective`，下限 `64_000`，下限绑定时封顶 `85%`。声明值与生效值**分开建模**，两者都能查。
  3. **压缩四键成为唯一真源**：`enabled: false` = 完全不压缩；`target_ratio` / `protect_last_n` 接进 `ContextCompressor`；`enabled: false` 与调参键并存 ⇒ `COMPRESSION_CONFLICT`（warning），运行时**保守保持开**等人拍。
  4. **旧键只读别名**：`model.compress_threshold` 降为 `writable_by = none`，仅在新键未被显式声明时回看；`validate` 报 `DEPRECATED_KEY`；`scripts/migrate-config-v2.py` 做同值搬迁（文本级最小 diff + 备份 + 冲突跳过 + 不动 `context_length`）。
  5. **L0 的 `null` 进 origin 账**：`model.context_length` 的默认 `None` 是**基值**（「未声明」），必须记进来源链 —— 否则 L3/L4 覆盖它时 `shadowed` 答不出「压掉了谁」。覆盖层（L1–L4）的 `null` 仍然不记（合并时它不生效）。
- **Consequences**：①**行为变化**：小窗口部署的声明阈值 0.5 实际按 0.75 触发（压缩更晚、摘要调用更少）；触发点也比旧算法略早（扣了 `max_tokens`），`524288` 窗口从 262,144 变为 260,096。②`TokenBudget(context_limit=…)` 由「有默认值」改为**必填** —— 破坏性 API 变化，已记 CHANGELOG；构造时缺窗口会直接 `TypeError`，而不是悄悄用 128K。③未知模型的兜底 `256_000` 会成为压缩基准，`validate` 每份配置报一条 warning —— 这是刻意的：宁可吵一次，也不要沉默地用错数。④族表只是「猜」，来源如实标 `family`，不伪装成厂商核验值。⑤`model.context_length_verified: true` 能把告警降为 info，但 `get` 会写明「人工声明」——压得掉提醒，压不掉痕迹。
- **Related**：[配置与实例管理](../design/configuration.md) §2.3、[配置事实表](../design/configuration-facts.md)；`src/shepherd/context/window.py`、`src/shepherd/context/budget.py`、`src/shepherd/providers/model_catalog.py`、`src/shepherd/config_validator.py`、`scripts/migrate-config-v2.py`；`tests/test_context_window.py`、`tests/test_migrate_config_v2.py`
