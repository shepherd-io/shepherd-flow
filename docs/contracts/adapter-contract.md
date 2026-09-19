# 适配器契约

> 框架的两类适配器接口：**平台适配器**（消息进出）与**模型 Provider 适配器**（模型接入与缓存策略）。扩展框架时按本文实现。
> **面向读者**：接入新平台或新模型厂商的贡献者。
> **前置阅读**：[架构总览](../architecture.md)、[网关与消息管线](../design/gateway.md)、[回执与状态表达](../design/ack-and-status.md)

---

# 第一部分：平台适配器

## 一、调用管线

网关以**固定顺序**调用适配器方法：

```
① verify_request(raw) → bool          认证与合法性校验
② extract_message(raw) → InboundMessage   解析为统一消息
③ extract_user(raw) → PlatformUser        识别发送者
   …（核心处理：路由 → 上下文 → Agent 循环）…
④ send_message(target, content, msg_type) → SendResult   发送回复
   send_reaction(message_id, emoji) → SendResult         附加表情（可选动作）
```

①–③ 属于**入站**路径，④ 属于**出站**路径。适配器不感知核心的处理逻辑，核心不感知平台的协议细节。

## 二、必备方法

| 方法 | 语义 |
|---|---|
| `verify_request(raw)` | 校验请求真实性（签名、令牌）。返回 `True` 表示应继续处理 |
| `extract_message(raw)` | 把平台原始负载解析为 `InboundMessage` |
| `extract_user(raw)` | 提取发送者标识为 `PlatformUser`（至少填充 `user_id`） |
| `send_message(target, content, msg_type)` | 发送消息。`msg_type` 取 `text` / `post` / `interactive` |
| `send_reaction(message_id, emoji)` | 给既有消息附加表情。成功时返回的平台反应 ID 放在 `SendResult.message_id` |
| `platform_name()` | 平台标识字符串 |

**`send_reaction` 的失败约定**：平台不支持表情时，返回 `SendResult(success=False, ...)`，**不抛异常**。上层据此走降级链（见[回执与状态表达](../design/ack-and-status.md)）。

## 三、统一数据结构

- **`InboundMessage`** — 入站消息：`platform`、`message_id`、`user_id`、`chat_id`、`chat_type`、`content`、`content_type`、`mentions`、`reply_to`、`raw_payload`、`suppress_reply`、`timestamp`
- **`PlatformUser`** — 平台用户标识（映射到统一 `user_id` 用）
- **`SendResult`** — 发送结果：`success`、`message_id`（平台返回的消息/反应 ID）、`error`、`raw`

**要求**：`message_id` 必须是平台内的**唯一标识**（用于去重与后续操作）；`raw_payload` 保留原始负载供排障，不参与业务逻辑。

## 四、可选能力：处理状态钩子

两个**默认空实现**的钩子，用于表达处理状态：

- `on_processing_start(inbound)` — 消息开始处理（如附加「正在输入」表情）
- `on_processing_complete(inbound, outcome)` — 处理结束；`outcome` 取 `success` / `failure` / `cancelled`

**能力协商规则**：

1. **方法存在即启用**：覆盖了钩子就有效果，没覆盖就静默（框架不维护平台能力清单）
2. **钩子失败不得影响主流程**：编排层会吞掉钩子异常
3. **缺省即降级**：不实现 = 该平台无此反馈，不会报错

## 五、接入新平台的清单

1. 实现 `PlatformAdapter` 的六个必备方法
2. 把平台事件映射为 `InboundMessage`（注意 `mentions` 用于群聊归属判定）
3. 按需覆盖状态钩子（多数平台建议实现 `on_processing_start`）
4. 在网关注册该适配器，并按平台配置提供凭据
5. 补测试：入站解析（正常/异常负载）、出站发送（成功/失败）、钩子行为、降级路径

---

# 第二部分：模型 Provider 适配器

## 六、动机

不同模型厂商的**缓存机制**差异很大，直接用同一套请求策略会白白丢掉成本优势。Provider 适配器层负责「按模型特性组装请求 + 追踪缓存收益」。

## 七、各厂商缓存策略

| 机制 | 说明 | 适配要点 |
|---|---|---|
| 字节级前缀缓存 | 请求前缀与上次**逐字节相同**即自动命中 | 前缀必须完全不变（改一个空格即全失效） |
| 显式缓存 API | 通过标记缓存断点指定可缓存内容 | 为系统提示与静态工具定义打锚点 |
| 缓存控制标记 | 按内容块声明临时缓存 | 给系统提示与工具定义打标记 |
| 无缓存 | 厂商不支持 | 保持标准行为（成本更高，功能正常） |

**共同前提**：无论哪种机制，**会话内的前缀必须保持不变**。

## 八、前缀不可变约束

上下文装配必须保证系统提示前缀在会话中**永不改变**：

```
固定区（前缀，冻结后不可改）
├── 人格基底
├── 工具定义（JSON Schema）
└── 技能索引
──────────────────────────
动态区（可变，不影响前缀）
├── 记忆注入
└── 对话历史（只追加）
```

**实现约束**：

- 前缀在会话开始时**冻结**（记录哈希）；后续装配时校验；发现变化则告警
- 违反约束的常见操作（**反面清单**）：
  - 系统提示中拼接时间戳或每次变化的动态内容
  - 把技能全文按需加载进系统提示（正确做法：技能内容放消息体，不放系统提示）
  - 工具定义列表在会话中途变化

## 九、缓存收益可见

每次模型调用后提取缓存指标并累计：

- **指标**：输入 token 数、命中缓存 token 数、命中率、新写入缓存 token 数、节省成本
- **来源**：各厂商响应中的用量字段（字段名不同，由适配器归一化）
- **用途**：会话结束时可输出成本摘要；命中率过低时告警（前缀策略可能有 bug）

## 十、接入新模型厂商的清单

1. 实现 Provider 适配器：请求组装（含缓存标记/锚点）、响应解析（含用量与缓存字段归一化）
2. 声明该厂商的缓存机制类型；若为前缀缓存类，接入前缀冻结与校验
3. 注册到 Provider 注册表（厂商 → 适配器）
4. 无缓存能力的厂商使用通用适配器（降级路径）
5. 补测试：请求组装、缓存指标解析、无缓存降级

---

## 十一、代码位置

- `src/shepherd/gateway/adapter_base.py` — 平台适配器契约与统一数据结构（`PlatformAdapter`、`InboundMessage`、`PlatformUser`、`SendResult`）
- `src/shepherd/gateway/feishu_adapter.py`、`cli_adapter.py`、`flute_adapter.py` — 平台实现
- `src/shepherd/providers/_registry.py` — Provider 注册表
- `src/shepherd/providers/adapters.py` — Provider 适配器与各厂商实现
- `src/shepherd/providers/cache_monitor.py` — 缓存指标收集与告警
- `src/shepherd/context/append_only.py` — 前缀冻结与校验

---

## 十二、验证方式

```bash
# 平台适配器契约与实现
python3 -m pytest tests/test_gateway_adapters.py -q

# Provider 适配器与缓存监控
python3 -m pytest tests/ -k provider -q

# 前缀不可变
python3 -m pytest tests/ -k append_only -q

# 全量
python3 -m pytest tests/ -q
```

---

## 十三、兼容性说明

- **新增必备方法属于破坏性变更**：会使既有适配器无法实例化。扩展能力请优先用**可选钩子**（默认空实现），而不是往必备集合里加方法
- **`SendResult` 字段只增不改**：下游依赖它判断成功与否
- **协议字段命名稳定**：`InboundMessage` 的字段名是跨平台契约，重命名需同步所有适配器与测试
