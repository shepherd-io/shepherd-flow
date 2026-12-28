# ADR-A021: 平台接线归工厂 —— 组装 / 配置 / 出站通道搬进插件目录

- **ID**：ADR-A021
- **Date**：2026-10-03
- **Status**：accepted
- **Context**：注册表（上一阶段）只被**写入**：网关仍在自己的接线块里**字面量 `import` 具体适配器、逐键解析平台配置、手工 `new`**，出站通道选路也仍硬编码。后果是「注册表」与「真实接线」两套描述并存 —— 清单退化成装饰，改一处要改两处；平台代码继续散在核心目录里，网关仍是唯一知道「怎么组装牧笛」的地方。备选方案：(a) 网关仍手工组装、只把参数改从清单读 —— 已否决：仍要改网关，等于把硬编码挪了个位置；(b) 组装、配置解析、通道实现一并搬进插件目录，网关只「问注册表 + 调工厂」（本次采用）。
- **Decision**：`src/shepherd/plugins/platforms/flute/` 成为牧笛平台的**全部**：`adapter.py`（原 `gateway/flute_adapter.py`，对外接口签名不变）、`transport.py`（原 `delivery_channels.FluteTransport`）、`plugin.yaml`、`__init__.py`（登记适配器工厂 / 通道工厂）。网关那一段收敛为一行工厂调用：`entry = registry.get_platform("flute")` 后 `entry.build(profile=PROFILE, config=<本 profile 的 deployment.flute 块>)` —— 配置按清单 `config_schema` 解析后注入（未声明的键不进插件视野），出站身份 `shepherd:<profile>` 也由插件拼装。`default_transport_factory` 保留老路径兜底（尚未迁移的平台），并**同时捕获 `PluginLoadError`**：插件坏了只打 ERROR 日志、选道结果逐字不变（此前一个清单的 YAML 错误会打掉**全平台**出站选道，含飞书人类回复）。老落点删除，不留别名并存。
- **Consequences**：新增一个平台 = 新目录 + 清单 + 登记，核心不改；平台与核心的边界从「约定」变成可机器判定的「目录 + 零字面量」（导入路径、`FluteAdapter(` 字面量、核心是否仍持有通道类）。守住的不变量：`DeliveryEngine` 仍是唯一出口（插件只提供**通道**，不提供直发句柄，登记面不授予 `send_handler`）；牧笛通道**不进** `system_message_log`、**不留** `card_trace`（搬迁 = 换位置，不改语义）。代价：适配器模块路径变更，按路径直接导入的调用方（测试）同步跟改；`FluteTransport` 仍按环境变量取端点，配置面收口属后续阶段。
- **Related**：[适配器契约](../contracts/adapter-contract.md)、[网关与消息管线](../design/gateway.md)、`src/shepherd/plugins/platforms/flute/`、`src/shepherd/gateway/delivery_channels.py`
