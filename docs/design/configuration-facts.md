# 配置事实表

> **生成物 · 请勿手改** —— `python3 scripts/gen-config-table.py`。schema_version = `1`。
>
> 重新生成后 `git diff --exit-code` 必须为空（表与代码不同步就是红的）。缺省值列取自 `config_loader.DEFAULT_CONFIG`（唯一真源）；消费者列由 AST 扫描得出（`src/shepherd/config_consumers.py`）。

## 摘要

- 扫描文件: 407（`src/shepherd/**/*.py`，不含 `profile_cli/`——展示层不是消费者）
- 登记键: 172（有消费者 161 / 死键 11）
- 判据: 某键没有读取点、也不在「块级变量键」的读取范围内 ⇒ 死键；豁免命名空间（`providers.*` / `profile.*` / `deployment.<platform>.*` / `custom.*` / `x-*` / `mcp.servers.*`）按动态键查找，扫描看不见消费者 ⇒ **不判死**

## 键事实

| 键 | 类型 | 默认值 | 消费者（文件:行） | 生效时机 | writable_by | 备注 |
|---|---|---|---|---|---|---|
| `agent.handle_suffix` | str | — | src/shepherd/identity.py:457 | startup | human | 本机 handle 后缀（安装器写入） |
| `agent.tool_use_enforcement` | str | auto | src/shepherd/gateway/tool_use_enforcer.py:60 | startup | agent | gateway/tool_use_enforcer.py 会话构造期读 |
| `business_line.analyzer.agent` | str | muyangren | src/shepherd/learning/business_line_analyzer.py:130 | live | agent | learning/business_line_analyzer.py:130 每次经 load_config_value 读 |
| `business_line.analyzer.enabled` | bool | true | src/shepherd/learning/business_line_analyzer.py:135 | live | agent | learning/business_line_analyzer.py 每次经 load_feature_flag 读 |
| `business_line.analyzer.min_samples` | int | 3 | src/shepherd/learning/business_line_analyzer.py:152 | live | agent | learning/business_line_analyzer.py:152 每次经 load_config_value 读 |
| `capabilities.allowed_tools` | list | [] | src/shepherd/core/loop.py:557 | startup | human | 旧语义仍生效（写了 = 白名单，未列名 = 不可见）；core/loop.py::_apply_tool_visibility 会话构造期读。换算式：被裁掉的名字搬进 disabled_tools、默认隐藏但要保留的（含条件工具）搬进 enabled_tools，然后删掉本键 |
| `capabilities.capability_domains` | list | [] | src/shepherd/config_validator.py:892, src/shepherd/perception/capability_matrix.py:254, src/shepherd/profile_index.py:162 | live | agent | perception/capability_matrix.py::_build_from_declarations 每次 build 经 ``load_config_value`` 现读（本 Profile 声明的能力域；缺省 [] = 无声明）。声明源口径与投影规则见 docs/design/profile-registry.md §5.4 / 感知层 docs/design/perception.md §六 |
| `capabilities.disabled_tools` | list | [] | src/shepherd/config_validator.py:839, src/shepherd/core/loop.py:665 | startup | human | core/loop.py::_apply_tool_visibility 会话构造期读（可见性减法：默认全开，名单里的工具被切掉） |
| `capabilities.enabled_tools` | list | [] | src/shepherd/config_validator.py:840, src/shepherd/core/loop.py:666 | startup | human | core/loop.py::_apply_tool_visibility 会话构造期读（可见性加法：打开默认隐藏的 dangerous 工具 / 点名装上条件工具） |
| `capabilities.preload_skills` | list | [] | src/shepherd/skills/skill_index.py:69 | live | human | skills/skill_index.py 每次扫描直接读 profile.yaml（现读） |
| `capabilities.remember` | bool | false | src/shepherd/core/loop.py:332 | live | human | core/loop.py::_register_opt_in_tools 会话构造期读（灰度授予：装上自有长期记忆写入工具 remember，归属锁 = 本 Profile） |
| `capabilities.session_search_allow` | list | [] | src/shepherd/core/loop.py:406 | live | human | core/loop.py::_register_session_search 会话构造期读（跨 profile 只读会话检索的可见范围：缺省 [] = 只能查自己；列出的 profile 名才可被查，不支持通配符） |
| `capabilities.skills_dirs` | list | ["skills/"] | **—（无消费者）** | startup | human | 扫描确认无配置读取点：curator_reflector 的 dirs 由调用方传入，没人从本键取 |
| `capabilities.toolsets` | list | ["file", "terminal", "web", "messaging"] | **—（无消费者）** | never | human | 本仓 grep 零命中（历史形状声明；工具面由 disabled_tools / enabled_tools 决定） |
| `context.compression.enabled` | bool | true | src/shepherd/config_validator.py:1111, src/shepherd/context/window.py:427, src/shepherd/context/window.py:467 | startup | agent | context/builder.py 构造期取（gateway/run_feishu.py、web/runner.py 导入期解析）；false ⇒ 完全不压缩（不是换阈值）；默认 true（reasoning-replay 模型族默认同样开，只有显式 context.compression.preserve_reasoning_history: true 才跳过压缩）；与 threshold/protect_last_n 并存 ⇒ COMPRESSION_CONFLICT，运行时保守保持开（preserve_reasoning_history: true + reasoning 模型族会跳过压缩）；preserve_reasoning_history: true 时显式 true 仍优先 |
| `context.compression.preserve_reasoning_history` | bool | false | src/shepherd/config_validator.py:1120, src/shepherd/context/window.py:458 | startup | agent | 显式 opt-in（默认 false）：true ⇒ 需要 reasoning replay 的模型族（DeepSeek V4.1 / GPT-6.x，判据 providers/provider_dialect.py::requires_reasoning_history_preserved）在未显式声明 enabled: true 时跳过破坏性历史压缩，策略暴露 reasoning_history_preserved=True / disabled_reason="reasoning_replay"；显式 enabled: true 优先；非 reasoning 模型族不受影响（不报错） |
| `context.compression.protect_last_n` | int | 20 | src/shepherd/context/window.py:429 | startup | agent | 至少保留的近期人类消息 + AI 文本结论条数（工具消息不计入；按整轮对齐；context/builder.py 与 core/loop.py 回合内压缩共用 tail_turn_count；尾部另受 2.5% 窗口、10K..25K token 预算封顶） |
| `context.compression.target_ratio` | float | 0.2 | **—（无消费者）** | never | none | 已退役：无任何效果（ignored），请删除 —— 目标压缩行为由 head / 摘要 / protect_last_n / tail_token_budget 决定（#616）；保留条目只是让存量配置不变成未知键；任何身份都不许 set |
| `context.compression.threshold` | float | 0.7 | src/shepherd/context/window.py:428 | startup | agent | 声明阈值（缺省 0.70）；生效阈值见 context/window.py::effective_threshold（窗口 ≤512K = 512000 时 raise-only 上调到 0.70，含边界）；旧键 model.compress_threshold 为只读别名 |
| `context.prompt_caching.cache_ttl` | str | 5m | **—（无消费者）** | never | human | 同上：本仓 grep 零命中 |
| `context.prompt_caching.enabled` | bool | true | **—（无消费者）** | never | human | context_prompt_caching 块在本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `curator.agent` | str\|null | null | src/shepherd/knowledge/curator.py:257 | live | agent | knowledge/curator.py::resolve_curator_agent 每次读；null ⇒ 无整理者（知识只进不出，不兜底到主智能体；此时单开 curator.enabled 是 no-op）；项目角色 curator 优先于本键 |
| `curator.enabled` | bool | false | src/shepherd/rollout.py:191 | live | agent | rollout.py::curator_enabled 每次经 load_feature_flag 读；关 ⇒ 整理一轮都不跑（收件箱只进不出）；只门禁 CLI 按需 curate（无自动调度）；与 curator.agent 独立 |
| `deployment.automation.batch_size` | int | 100 | src/shepherd/flow/automation_doctor.py:226, src/shepherd/flow/automation_runner.py:1072 | startup | human | runner 每轮最多消费的事件数（缺省 100）；start_automation_runner 启动期读 |
| `deployment.automation.enabled` | bool | true | src/shepherd/flow/automation_doctor.py:180, src/shepherd/flow/automation_runner.py:1067 | startup | human | gateway 内事件自动化 runner 开关（缺省开）；flow/automation_runner.py::start_automation_runner 启动期读（后台守护线程随网关进程生灭） |
| `deployment.automation.mode` | str | embedded | src/shepherd/flow/automation_doctor.py:191, src/shepherd/flow/automation_runner.py:1069 | startup | human | runner 宿主：embedded=网关内嵌线程 / standalone=shepherd automation run 常驻进程；两种模式共用同一 lease，standalone 下网关不起内嵌线程 |
| `deployment.automation.poll_interval` | float | 2.0 | src/shepherd/flow/automation_doctor.py:206, src/shepherd/flow/automation_runner.py:1071 | startup | human | runner 轮询间隔秒（缺省 2.0）；start_automation_runner 启动期读 |
| `deployment.cron_enabled` | bool | true | src/shepherd/cron/preflight.py:360, src/shepherd/cron/scheduler.py:3234 | startup | human | cron/scheduler.py::start_cron_scheduler 启动期读 |
| `deployment.flute.flute_token` | str | — | — | startup | none | 已弃用：明文令牌入库会随备份 / git diff / cat profile.yaml 外泄；读兼容仍然生效（__init__.py::_resolve_flute_token 命中时打一次性 deprecation 警告到 journal），迁移路径 = 把值搬进 profile.env 后删本键；任何身份都不许 set。🔴 用 replaced_by 而不是 alias_of：两者**值语义不同**（明文令牌 vs 变量名），照抄 alias_of 会让读面把明文当成引用键的值来报 |
| `deployment.flute.flute_token_env` | str | — | — | startup | human | 牧笛令牌的**引用**（只写变量名，值在 profiles/<id>/profile.env 600，unit 的 EnvironmentFile 已加载）；plugins/platforms/flute/__init__.py::_resolve_flute_token 在网关**导入期**解析 ⇒ 改完要重启；变量名非法 / 变量缺失 ⇒ 启动期硬失败（不回落运行期自动登记） |
| `deployment.gateway_mode` | str | shared | src/shepherd/config_validator.py:556, src/shepherd/config_validator.py:597, src/shepherd/profile_files.py:270 | startup | human | 启动期读（决定部署形态） |
| `deployment.knock.enabled` | bool | true | src/shepherd/gateway/run_feishu.py:6944 | startup | human | gateway 内 knock 轮询线程开关（缺省开）；gateway/run_feishu.py::_start_knock_consumer 启动期读 |
| `deployment.knock.poll_interval` | int | 30 | src/shepherd/gateway/run_feishu.py:6950 | startup | human | knock 轮询间隔秒数（缺省 30）；gateway/run_feishu.py::_start_knock_consumer 启动期读 |
| `deployment.learning_review.enabled` | bool | true | src/shepherd/gateway/run_feishu.py:6560 | live | agent | 整块学习复盘开关（缺省开）；gateway/run_feishu.py 启动时读，learning_task 循环见 false 则不跑 |
| `deployment.learning_review.evidence.enabled` | bool | false | src/shepherd/learning/evidence_wiring.py:128, src/shepherd/learning/evidence_wiring.py:164 | live | agent | 证据化学习决策开关（缺省关）；evidence_wiring.load_settings 每次经 load_feature_flag 读 ⇒ 关 ⇒ Step 2.7 一步不跑、不读额外数据 |
| `deployment.learning_review.evidence.max_suggestions_per_tick` | int | 3 | src/shepherd/learning/evidence_wiring.py:132 | live | agent | 每 tick 最多几提案进收件箱（缺省 3）；evidence_wiring.run_evidence_step 读 |
| `deployment.learning_review.evidence.min_observations` | int | 2 | src/shepherd/learning/evidence_wiring.py:138 | live | agent | repeated_failure 独立观测门槛（缺省 2；下限 1，不设零门槛）；evidence_wiring 读 |
| `deployment.learning_review.evidence.provisional_ttl_days` | int | 30 | src/shepherd/learning/evidence_wiring.py:144 | live | agent | provisional 默认有效期天数（缺省 30）；evidence_wiring 传 review_claim 的 ttl_days |
| `deployment.learning_review.evidence.recheck_default_days` | int | 30 | src/shepherd/learning/evidence_wiring.py:150 | live | agent | 复查找不到具体条件时的缺省 TTL 天数（缺省 30）；evidence_wiring 读 |
| `deployment.learning_review.inject_insights` | bool | true | src/shepherd/gateway/run_feishu.py:2832, src/shepherd/gateway/run_feishu.py:6566 | live | agent | 复盘结论入收件箱开关（缺省开）；关 ⇒ 不写收件箱/不产出注入段 |
| `deployment.learning_review.inject_top_n` | int | 3 | src/shepherd/gateway/run_feishu.py:2834 | live | agent | 结论回注条数上限（缺省 3）；只影响回注侧截断，写入侧始终有界落库 |
| `deployment.learning_review.new_session_threshold` | int | 3 | src/shepherd/gateway/run_feishu.py:6561 | live | agent | 个人复盘触发阈值（缺省 3；<=0 关掉阈值层）；learning_task.decide_review 读 |
| `deployment.learning_review.team.controller_profile` | str | "" | src/shepherd/learning/skill_promotion.py:576, src/shepherd/learning/team_review.py:138, src/shepherd/learning/team_review.py:147 | live | human | 团队复盘唯一允许执行的主控 profile（显式指定；空串 ⇒ 任何 profile 调 team scope 都 fail closed）；learning/team_review.py 经 load_config_value 读 |
| `deployment.learning_review.team.enabled` | bool | false | src/shepherd/learning/team_review.py:155 | live | agent | 团队复盘（scope=team）开关（缺省关）；learning/team_review.py 每次经 load_feature_flag 读 ⇒ 关 ⇒ 回到既有 personal-only 路径 |
| `deployment.learning_review.team.interval_hours` | int | 24 | src/shepherd/learning/team_review.py:158 | live | agent | 团队复盘最小间隔小时数（缺省 24，按天最多一次）；team_review.should_run 读 |
| `deployment.learning_review.team.min_evidence` | int | 2 | src/shepherd/learning/skill_promotion.py:589, src/shepherd/learning/team_review.py:164 | live | agent | 升 L2 证据门槛（缺省 2：独立 profile 数或独立验收证据数）；skill_promotion 读 |
| `deployment.platforms` | list | ["feishu"] | src/shepherd/config_validator.py:598, src/shepherd/feishu_credentials.py:183, src/shepherd/gateway/run_feishu.py:5949, src/shepherd/identity.py:526 | startup | human | 启动期读（平台装配） |
| `deployment.subagent_worker.enabled` | bool | true | src/shepherd/gateway/subagent_worker.py:1349 | startup | human | gateway 内 subagent worker 开关（缺省开）；gateway/subagent_worker.py::start_subagent_worker 启动期读（后台循环随网关进程生灭） |
| `deployment.subagent_worker.max_concurrent` | int | 3 | src/shepherd/gateway/subagent_worker.py:1350 | startup | human | subagent worker 并发上限（缺省 3，与同一父 run 最多 3 个活跃子 run 对齐）；start_subagent_worker 启动期读 |
| `deployment.wake_subscriptions.cooldown` | int | 60 | src/shepherd/gateway/run_feishu.py:7074 | startup | human | 每次唤醒后按订阅冷却秒数（缺省 60）；gateway/run_feishu.py::_start_wake_subscription_consumer 启动期读 |
| `deployment.wake_subscriptions.enabled` | bool | true | src/shepherd/gateway/run_feishu.py:7066 | startup | human | gateway 内 wake 订阅轮询线程开关（缺省开；与 deployment.knock.enabled 无关）；gateway/run_feishu.py::_start_wake_subscription_consumer 启动期读 |
| `deployment.wake_subscriptions.max_batch` | int | 20 | src/shepherd/gateway/run_feishu.py:7075 | startup | human | 一次合并唤醒最多带几条事件（缺省 20）；gateway/run_feishu.py::_start_wake_subscription_consumer 启动期读 |
| `deployment.wake_subscriptions.poll_interval` | int | 30 | src/shepherd/gateway/run_feishu.py:7073 | startup | human | wake 订阅轮询间隔秒数（缺省 30）；gateway/run_feishu.py::_start_wake_subscription_consumer 启动期读 |
| `developer_mode` | bool | — | src/shepherd/security/roles.py:197 | startup | human | 只认显式 true（SelfGuard 开发者模式） |
| `flow.avatar.enabled` | bool | true | （块级变量键动态读取，无精确行号） | live | agent | flow/avatar.py:870 经 load_feature_flag 每次读 |
| `flow.avatar.handoff_channel_fallback` | bool | true | src/shepherd/gateway/run_feishu.py:6664 | live | agent | gateway/run_feishu.py:6060 经 load_feature_flag 每次读 |
| `flow.avatar.handoff_enabled` | bool | true | src/shepherd/flow/avatar_handoff.py:122 | live | agent | flow/avatar_handoff.py:122 经 load_feature_flag 每次读 |
| `flow.avatar.max_active_global` | int | 12 | （块级变量键动态读取，无精确行号） | live | agent | 同上；全局语义只在实例层生效（单本体不得改写） |
| `flow.avatar.max_active_per_agent` | int | 3 | （块级变量键动态读取，无精确行号） | live | agent | flow/avatar.py::load_limits 每次现读 loader（不缓存） |
| `flow.avatar.max_suspended` | int | 20 | （块级变量键动态读取，无精确行号） | live | agent | 同上 |
| `flow.avatar.max_wake_tree_depth` | int | 5 | （块级变量键动态读取，无精确行号） | live | agent | flow/avatar_wake_tree.py::load_wake_tree_limits 每次现读 |
| `flow.avatar.max_wake_tree_rounds` | int | 25 | （块级变量键动态读取，无精确行号） | live | agent | 同上 |
| `flow.avatar.max_wake_tree_width` | int | 5 | （块级变量键动态读取，无精确行号） | live | agent | 同上 |
| `flow.story.anchor_ttl_seconds` | int | 604800 | src/shepherd/tools/send_message.py:175 | live | agent | tools/send_message.py:163 经 load_config_value 每次读 |
| `flow.story.creation_guard` | bool | true | src/shepherd/flow/issue_owner.py:101 | live | agent | 同上（创建权护栏） |
| `flow.story.human_only_transfer` | bool | true | src/shepherd/flow/issue_owner.py:106 | live | agent | 同上（转让护栏） |
| `flow.story.owner_model` | bool | true | src/shepherd/flow/issue_owner.py:96 | live | agent | flow/issue_owner.py:85 经 load_feature_flag 每次读 |
| `flow.summary_mode.block_home_reroute` | bool | true | src/shepherd/flow/summary_mode.py:1361 | live | agent | flow/summary_mode.py:1352 经 load_feature_flag 每次读 |
| `flow.summary_mode.enabled` | bool | true | src/shepherd/flow/summary_mode.py:166 | live | agent | flow/summary_mode.py:121 经 load_feature_flag 每次读 |
| `flow.summary_mode.narrow_tools` | bool | true | src/shepherd/flow/summary_mode.py:174 | live | agent | flow/summary_mode.py:127 经 load_feature_flag 每次读 |
| `flow.summary_mode.turn_timeout_seconds` | int | 300 | src/shepherd/flow/summary_mode.py:188 | live | agent | flow/summary_mode.py:133 经 load_config_value 每次读 |
| `gateway.feishu.tool_display.mode` | str | cot | src/shepherd/gateway/feishu_cot.py:164 | live | agent | gateway/feishu_cot.py:159 经 load_config_value 每次读 |
| `gateway.issue_url_template` | str | "" | src/shepherd/gateway/issue_display.py:56 | live | agent | gateway/issue_display.py:56 经 load_config_value 每次读 |
| `gateway.non_self_card.enabled` | bool | true | src/shepherd/gateway/non_self_card.py:136 | live | agent | gateway/non_self_card.py:136 经 load_feature_flag 每次读 |
| `gateway.non_self_card.queue_max_wait_seconds` | int | 900 | src/shepherd/gateway/non_self_card.py:183 | live | agent | gateway/non_self_card.py:183 经 load_config_value 每次读 |
| `gateway.non_self_card.queue_reports` | bool | true | src/shepherd/gateway/non_self_card.py:170 | live | agent | 同上（:154） |
| `gateway.non_self_card.tool_digest` | bool | true | src/shepherd/gateway/tool_digest.py:217 | live | agent | gateway/tool_digest.py:217 经 load_feature_flag 每次读 |
| `gateway.non_self_card.topic_reply` | bool | true | src/shepherd/gateway/non_self_card.py:165 | live | agent | 同上（:154） |
| `gateway.silent_events.enabled` | bool | true | src/shepherd/gateway/silent_events.py:117 | live | agent | gateway/silent_events.py:117 经 load_feature_flag 每次读 |
| `gateway.silent_events.types` | list | ["im.chat.access_event.bot_p2p_chat_entered_v1", "im.message.message_read_v1", "im.message.reaction.created_v1", "im.message.reaction.deleted_v1"] | src/shepherd/gateway/silent_events.py:134 | live | agent | gateway/silent_events.py:134 经 load_config_value 每次读 |
| `gateway.storm_fuse.enabled` | bool | true | src/shepherd/gateway/storm_fuse.py:123 | live | agent | gateway/storm_fuse.py:123 经 load_feature_flag 每次读 |
| `gateway.storm_fuse.max_new_conversations` | int | 5 | src/shepherd/gateway/storm_fuse.py:161 | live | agent | 同上 |
| `gateway.storm_fuse.window_seconds` | int | 600 | src/shepherd/gateway/storm_fuse.py:156 | live | agent | gateway/storm_fuse.py:141 经 load_config_value 每次读 |
| `gateway.topic_sync.enabled` | bool | false | src/shepherd/gateway/topic_sync.py:464, src/shepherd/rollout.py:196 | live | agent | gateway/topic_sync.py::enabled 经 load_feature_flag 每次读（关 = 回到接线前：不拉历史、不写库、不加标注） |
| `hooks.enabled` | bool | false | src/shepherd/core/hooks.py:537 | startup | human | core/hooks.py 启动期读（默认关 ⇒ 行为与接线前一致） |
| `hooks.post_tool_call` | list | — | src/shepherd/core/hooks.py:542 | startup | human | 钩子 id 列表（管理员注册表内） |
| `hooks.pre_tool_call` | list | — | src/shepherd/core/hooks.py:541 | startup | human | 钩子 id 列表（管理员注册表内） |
| `knowledge.enabled` | bool | false | src/shepherd/rollout.py:181 | live | agent | rollout.py::knowledge_enabled 每次经 load_feature_flag 读；关 ⇒ scaffold/search 受门禁入口零副作用（不建目录、不检索），knowledge 工具入口返回 knowledge_disabled（不读文件） |
| `language` | str | — | src/shepherd/gateway/core.py:3327 | startup | human | 缺省 zh |
| `mcp.connect_timeout_seconds` | float | 30 | src/shepherd/mcp/config.py:572 | live | human | mcp/client.py::MCPManager 每次建连现读（连接 + 握手超时，默认 30 秒） |
| `mcp.idle_timeout_seconds` | float | 300 | src/shepherd/mcp/config.py:566 | live | human | mcp/client.py::MCPManager 每次连接/进入空闲时经 config_provider 现读；run 租约归零才计时，超过即关闭 stdio 子进程 / HTTP 会话 |
| `mcp.servers` | dict | {} | src/shepherd/mcp/config.py:578, src/shepherd/mcp/tool_registration.py:193 | startup | human | per-profile 外部 MCP server 映射（server 名 → 配置）；条目字段由 mcp/config.py::check_mcp_config 校验并挂进 validate 的 MCP_CONFIG_INVALID 档（server 名动态 ⇒ mcp.servers. 属豁免命名空间，UNKNOWN_KEY 不判它） |
| `memory.compaction.enabled` | bool | false | src/shepherd/memory/curator.py:490 | live | agent | 周整理第 8 步 compaction 总开关（默认 false，灰度）；memory/curator.py::_run_compaction_stage 每轮经 load_feature_flag 读，关 ⇒ 周整理与 0.8.3 逐字一致 |
| `memory.compaction.min_observations` | int | 3 | src/shepherd/memory/curator.py:494 | live | agent | compaction 生成 pattern 的最少观测数（默认 3；另需至少 2 个不同 object）；memory/curator.py::_run_compaction_stage 每轮经 load_config_value 读，非法 / 低于下限 ⇒ 回默认值 + warning |
| `memory.compaction.window_days` | int | 28 | src/shepherd/memory/curator.py:500 | live | agent | compaction 只看最近 N 天内更新过的观测（默认 28，按 MAX(updated_at, created_at)）；memory/curator.py::_run_compaction_stage 每轮经 load_config_value 读 |
| `memory.expiration.enabled` | bool | true | src/shepherd/memory/curator.py:201 | live | agent | 周整理第 0 步过期 sweep 总开关（默认 true：只处理显式 expires_at 的行，NULL 行行为不变）；memory/curator.py::_run_expiration_stage 每轮经 load_feature_flag 读，关 ⇒ 不扫任何行（等价 0.8.3 行为） |
| `memory.imprint.enabled` | bool | true | src/shepherd/gateway/imprint_async.py:121 | live | agent | gateway/imprint_async.py 每次经 load_feature_flag 读（上线保险开关） |
| `memory.imprint.grace_seconds` | float | 0.25 | （块级变量键动态读取，无精确行号） | startup | agent | 同上（_imprint_settings 构造期快照） |
| `memory.imprint.max_candidates` | int | 3 | （块级变量键动态读取，无精确行号） | startup | agent | 同上（_imprint_settings 构造期快照） |
| `memory.imprint.min_confidence` | float | 0.6 | （块级变量键动态读取，无精确行号） | startup | agent | 同上（_imprint_settings 构造期快照） |
| `memory.imprint.min_sessions` | int | 3 | （块级变量键动态读取，无精确行号） | startup | agent | 同上（_imprint_settings 构造期快照） |
| `memory.imprint.model` | str | "" | （块级变量键动态读取，无精确行号） | startup | agent | gateway/run_feishu.py 模块导入期读成 _imprint_settings |
| `memory.imprint.on_a2a` | bool | false | src/shepherd/gateway/imprint_async.py:131 | live | agent | gateway/core.py::_finalize_profile_session 经 imprint_async.imprint_on_a2a_enabled 每次读（A2A 回合是否刻印，默认关） |
| `memory.imprint.skill_candidates` | bool | true | src/shepherd/gateway/imprint_async.py:126 | live | agent | gateway/imprint_async.py::imprint_exit_b_enabled 每次经 load_feature_flag 读 |
| `memory.imprint.timeout_seconds` | float | 60.0 | （块级变量键动态读取，无精确行号） | startup | agent | 同上（_imprint_settings 构造期快照） |
| `memory.injection.decay` | int | 3 | src/shepherd/context/injection_config.py:82 | startup | agent | 衰减记忆段条数上限（默认 3）；同上（构造期解析成 MemoryInjectionLimits） |
| `memory.injection.group_agent` | int | 3 | src/shepherd/context/injection_config.py:88 | startup | agent | GroupAwareInjector Agent 本体记忆条数上限（默认 3）；同上 |
| `memory.injection.group_user` | int | 3 | src/shepherd/context/injection_config.py:87 | startup | agent | GroupAwareInjector 每个被 @ 用户的记忆条数上限（默认 3）；构造期解析成 MemoryInjectionLimits 后注入 |
| `memory.injection.own_long_term` | int | 8 | src/shepherd/context/injection_config.py:86 | startup | agent | 自有长期记忆段条数上限（默认 8，与 docs/design/memory-write-channel.md §5.1 一致）；同上（构造期解析成 MemoryInjectionLimits） |
| `memory.injection.shared_long_term` | int | 5 | src/shepherd/context/injection_config.py:84 | startup | agent | 共享长期记忆段条数上限（默认 5，is_shared=1）；同上下限解析，超限块尾带截断信号 |
| `memory.injection.short_term` | int | 3 | src/shepherd/context/injection_config.py:81 | startup | agent | 短期记忆段条数上限（默认 3）；context/injection_config.py::resolve_injection_limits 在构造期解析，ContextBuilder 交给 MemoryInjector；超限时块尾追加「另有 N 条未注入」 |
| `memory.keywords.auto_promote_after` | int | 2 | src/shepherd/memory/gate.py:195 | startup | agent | 候选关键词被刻印看到多少次才转正进 memories.keywords（默认 2）；MemoryGate.from_profile_config 在构造期读（网关导入期快照），改后需重启网关 |
| `memory.keywords.max` | int | 12 | src/shepherd/memory/gate.py:199, src/shepherd/tools/fact_store.py:125, src/shepherd/tools/remember.py:63 | live | agent | 单条记忆已确认关键词上限（默认 12，显式 hard cap 与自动转正共用）；remember 每次经 load_config_value 现读（即时生效），刻印侧同属构造期快照 |
| `memory.prefetch.enabled` | bool | true | src/shepherd/memory/prefetch.py:144 | live | agent | 逐轮事实预取总开关（默认 true，按 profile 可关）；memory/prefetch.py::resolve_prefetch_settings 每轮经 load_feature_flag 读，关 ⇒ 组装结果与 0.8.3 逐字节一致（Zone 3 不出现该块） |
| `memory.prefetch.limit` | int | 5 | src/shepherd/memory/prefetch.py:145 | live | agent | 单轮最多注入条数（默认 5，硬上限）；同 resolve_prefetch_settings 每轮经 load_config_value 读 |
| `memory.prefetch.max_tokens` | int | 500 | src/shepherd/memory/prefetch.py:146 | live | agent | 预取整块 token 预算（默认 500，TokenBudget.estimate_tokens 口径）；超预算直接停止加入（不截半句） |
| `memory.prefetch.min_trust` | float | 0.3 | src/shepherd/memory/prefetch.py:147 | live | agent | 候选最低 trust_score（默认 0.3）；低于此值的行不进候选池 |
| `memory.prefetch.repeat_suppress_turns` | int | 6 | src/shepherd/memory/prefetch.py:148 | live | agent | 同一 session 最近多少轮已注入的 id 不再重复（默认 6，0 = 不去重）；进程内 LRU，重启重置，不新增表 |
| `memory.profile.enabled` | bool | true | src/shepherd/memory/curator.py:383 | live | agent | 周画像阶段总开关（默认 true）；memory/curator.py::_run_profile_stage 每轮经 load_feature_flag 读，关 ⇒ 周整理不重建 user_profiles（注入读路径不变） |
| `memory.profile.max_llm_calls` | int | 3 | src/shepherd/memory/curator.py:385 | startup | agent | 每轮周整理里 (user_id, agent_profile) 的 LLM 归纳调用上限（默认 3，0 = 不调用）；memory/curator.py::_run_profile_stage 每轮经 load_config_value 读 |
| `model.api_key_env` | str | — | src/shepherd/config_validator.py:1174, src/shepherd/core/llm.py:604, src/shepherd/deploy/enable_preflight.py:77, src/shepherd/deploy/env_skeleton.py:128 | startup | none | 凭据**引用**（只写变量名，值永远在 profile.env） |
| `model.base_url` | str | — | src/shepherd/config_validator.py:383 | startup | human | 端点覆盖（缺省走 providers 注册表） |
| `model.compress_threshold` | float | — | src/shepherd/config_validator.py:1043, src/shepherd/context/window.py:437 | startup | none | 只读别名：读兼容（窗口/压缩策略在**新键未被显式声明时**才回看它）；validate 报 DEPRECATED_KEY 并给出替换命令；任何身份都不许 set |
| `model.context_length` | int\|null | null | src/shepherd/config_validator.py:1059, src/shepherd/context/window.py:248 | startup | human | 内置默认 null（窗口是模型属性，不由框架编一个数）；消费方为 context/window.py::resolve_context_window ⇒ gateway/web 导入期解析 |
| `model.context_length_verified` | bool | — | src/shepherd/config_validator.py:1058, src/shepherd/context/window.py:247 | startup | human | 人工核验标记；context/window.py::resolve_context_window 只认显式 true，为 true 时 validate 把窗口提示降为 info 并注明「人工声明」 |
| `model.default` | str | — | src/shepherd/config_validator.py:1079, src/shepherd/config_validator.py:1091, src/shepherd/config_validator.py:1123, src/shepherd/config_validator.py:283（另 11 处） | startup | human | 模型名不写进内置默认（部署信息不入库）；core/llm.py 构造期读，缺 key ⇒ 硬失败 |
| `model.fallback` | list | [] | src/shepherd/core/llm.py:662, src/shepherd/providers/model_catalog.py:697 | startup | human | core/llm.py 构造期读：同 provider / endpoint / api_key 下的 fallback 模型 id 列表（主模型可重试错误耗尽重试预算后按序各尝试一次；显式 model= 调用不走 fallback）；providers/model_catalog.py 亦作候选来源 |
| `model.max_retries` | int | 3 | src/shepherd/core/llm.py:649 | startup | human | core/llm.py 构造期读（额外重试次数；0 = 完全不重试，行为与改动前一致） |
| `model.max_tokens` | int | 4096 | src/shepherd/context/window.py:433, src/shepherd/core/llm.py:642 | startup | human | core/llm.py::_coerce_max_tokens 构造期读 |
| `model.provider` | str | deepseek | src/shepherd/config_validator.py:377, src/shepherd/context/window.py:244, src/shepherd/process/execution_body.py:368, src/shepherd/profile_files.py:269（另 1 处） | startup | human | core/llm.py 构造期解析 provider |
| `model.reasoning_effort` | str | medium | src/shepherd/core/llm.py:646 | startup | human | core/llm.py 构造期读；只有 GPT-6.x / DeepSeek V4.1 发送 reasoning_effort（DeepSeek none = 关闭 thinking），映射在 providers/provider_dialect.py；其余模型忽略 |
| `model.retry_base_delay` | float | 2.0 | src/shepherd/core/llm.py:652 | startup | human | core/llm.py 构造期读（指数退避基数秒） |
| `model.retry_max_delay` | float | 60.0 | src/shepherd/core/llm.py:655 | startup | human | core/llm.py 构造期读（指数退避上限秒） |
| `model.thinking_budget` | int\|null | null | src/shepherd/core/llm.py:644 | startup | human | core/llm.py 构造期读（null ⇒ 请求里不出现思考参数） |
| `model.timeout` | float | 60.0 | src/shepherd/core/llm.py:658 | startup | human | core/llm.py 构造期读（单次 HTTP 请求超时秒数） |
| `projects.enabled` | bool | false | src/shepherd/rollout.py:171 | live | agent | rollout.py::projects_enabled 每次经 load_feature_flag 读；gateway/core.py 用它在建会话时决定是否带项目域（关 = 会话键回落 per-user，与接线前逐字一致） |
| `providers.deepseek.api_key_env` | str | SHEPHERD_API_KEY | （块级变量键动态读取，无精确行号） | startup | human | providers.* 动态命名空间 |
| `providers.deepseek.base_url` | str | https://api.deepseek.com/anthropic | （块级变量键动态读取，无精确行号） | startup | human | providers.* 动态命名空间 |
| `providers.deepseek.type` | str | anthropic | （块级变量键动态读取，无精确行号） | startup | human | providers.* 为动态命名空间（EXEMPT_PREFIXES） |
| `providers.doubao.api_key_env` | str | DOUBAO_API_KEY | （块级变量键动态读取，无精确行号） | startup | human | providers.* 动态命名空间 |
| `providers.doubao.base_url` | str | https://ark.cn-beijing.volces.com/api/v3 | （块级变量键动态读取，无精确行号） | startup | human | providers.* 动态命名空间 |
| `providers.doubao.type` | str | openai_chat | （块级变量键动态读取，无精确行号） | startup | human | providers.* 动态命名空间 |
| `role` | str | — | src/shepherd/profile_files.py:271, src/shepherd/security/roles.py:137 | startup | human | security/roles.py::_declared_role_in 现读 profile.yaml 顶层（未知值不扩权） |
| `runtime.ack.done_prefix` | bool | true | src/shepherd/gateway/core.py:5444 | startup | agent | gateway/core.py 启动期读 |
| `runtime.ack.mode` | str | reaction | src/shepherd/gateway/run_feishu.py:3434 | startup | agent | gateway 启动期读（回执策略） |
| `runtime.ack.text_fallback` | bool | true | src/shepherd/gateway/run_feishu.py:3457 | startup | agent | gateway 启动期读 |
| `runtime.clarify_timeout` | int | 300 | **—（无消费者）** | never | agent | 本仓 grep 零命中（clarify 工具不在本仓 ⇒ 该死键待复核） |
| `runtime.closeout_turns` | int | 1 | src/shepherd/config_validator.py:420, src/shepherd/core/loop.py:950 | startup | agent | core/loop.py 每会话读（最后 N 轮不给工具，强制产出文本） |
| `runtime.gateway_timeout` | int | 600 | src/shepherd/config_validator.py:475, src/shepherd/gateway/run_feishu.py:5559, src/shepherd/gateway/run_feishu.py:6411, src/shepherd/gateway/run_feishu.py:6786 | startup | agent | gateway 启动期读 |
| `runtime.length_continuation_max` | int | 1 | src/shepherd/core/loop.py:920 | startup | agent | core/loop.py 每会话读 |
| `runtime.max_parallel_tool_calls` | int | 4 | src/shepherd/config_validator.py:455, src/shepherd/core/loop.py:1010 | startup | agent | core/loop.py 每轮调度读（并行工具组滚动池上限；1 = 串行） |
| `runtime.max_turns` | int | 120 | src/shepherd/config_validator.py:1161, src/shepherd/config_validator.py:407, src/shepherd/core/loop.py:898, src/shepherd/core/loop.py:899 | startup | agent | core/loop.py 每会话从合并配置取值（会话开始后不再变） |
| `runtime.streaming` | bool | true | **—（无消费者）** | never | agent | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `runtime.temperature` | float\|null | null | **—（无消费者）** | never | agent | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `runtime.tool_result_max_chars` | int | 65536 | src/shepherd/config_validator.py:436, src/shepherd/core/loop.py:975 | startup | agent | core/loop.py 每会话读（单个 tool_result 进入 messages 前的字符上限） |
| `security.approval_mode` | str | smart | src/shepherd/config_validator.py:1152 | startup | human | config_validator 启动/校验期读（off ⇒ 告警） |
| `security.command_allowlist` | list | [] | **—（无消费者）** | never | human | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `security.dangerous_tools_require_approval` | bool | true | **—（无消费者）** | never | human | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `security.tool_safety_level` | str | standard | **—（无消费者）** | never | human | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `tools.cron.max_concurrent_runs` | int | 1 | src/shepherd/cron/scheduler.py:1628 | live | human | 一个调度 tick 内并发执行的到期任务数上限（#123）；默认 1 = 串行（现状）；cron/scheduler.py::CronScheduler._max_concurrent_runs 每 tick 现读（不缓存）⇒ 改 profile.yaml 即生效；越界 / 非法回退默认 1 |
| `tools.cron.max_runs_limit` | int | 60 | src/shepherd/cron/preflight.py:128, src/shepherd/tools/cron_tool.py:290 | live | human | Agent 侧 cron 工具的 max_runs 硬上限（边界 4）；tools/cron_tool.py::max_runs_limit 每次现读 loader（不缓存）⇒ 改 profile.yaml 即生效 |
| `tools.file_read.direct_max_bytes` | int | 102400 | （块级变量键动态读取，无精确行号） | live | human | tools/read_file.py::_read_limits 每次现读 loader（不缓存） |
| `tools.file_read.direct_max_chars` | int | 100000 | （块级变量键动态读取，无精确行号） | live | human | 同上 |
| `tools.file_read.range_default_limit` | int | 500 | （块级变量键动态读取，无精确行号） | live | human | 同上 |
| `tools.file_read.range_max_bytes` | int | 5242880 | （块级变量键动态读取，无精确行号） | live | human | 同上 |
| `tools.file_read.range_max_limit` | int | 2000 | （块级变量键动态读取，无精确行号） | live | human | 同上 |
| `workspace.handoff_ttl_days` | int | 7 | src/shepherd/workspace/lifecycle.py:984 | startup | human | handoff 文件过期天数（默认 7）；交接产物给下一个人留出窗口。workspace/lifecycle.py::ttl_settings 每次清扫现读 |
| `workspace.mode` | str | team | src/shepherd/paths.py:211 | startup | human | 布局模式（实例级；shared.yaml 覆盖）：team=单团队共用 $SHEPHERD_HOME/workspaces/team，solo=按 profile 分目录。paths.py::get_workspace_mode 每次调用现读；网关在 import 期解析一次 ⇒ 改了要重启网关；非法值报错不静默回退 |
| `workspace.path` | str | — | src/shepherd/core/hooks.py:1113 | startup | human | 不设内置默认（SHEPHERD_WORKSPACE 可覆盖） |
| `workspace.quarantine_ttl_days` | int | 7 | src/shepherd/workspace/lifecycle.py:985 | startup | human | 隔离区存活天数（默认 7）；到期才真删 —— 知识库永不自动清理。workspace/lifecycle.py::ttl_settings 每次清扫现读 |
| `workspace.scratch_gate` | bool | true | src/shepherd/workspace/gate.py:152 | startup | human | 完成闸门开关（默认 true）：scratch 有未处置文件时拒绝 story_flow complete / 看板完成。workspace/gate.py::gate_enabled 每次完成现读 |
| `workspace.scratch_ttl_hours` | int | 24 | src/shepherd/workspace/lifecycle.py:983 | startup | human | scratch 文件过期小时数（默认 24）；过期先进 scratch/quarantine/<日期>/ 再等 quarantine_ttl_days。workspace/lifecycle.py::ttl_settings 每次清扫现读 |

## 死键（无消费者，改了不生效）

| 键 | 默认值 | 生效时机（声明值，实际不生效） | 备注 |
|---|---|---|---|
| `capabilities.skills_dirs` | ["skills/"] | startup | 扫描确认无配置读取点：curator_reflector 的 dirs 由调用方传入，没人从本键取 |
| `capabilities.toolsets` | ["file", "terminal", "web", "messaging"] | never | 本仓 grep 零命中（历史形状声明；工具面由 disabled_tools / enabled_tools 决定） |
| `context.compression.target_ratio` | 0.2 | never | 已退役：无任何效果（ignored），请删除 —— 目标压缩行为由 head / 摘要 / protect_last_n / tail_token_budget 决定（#616）；保留条目只是让存量配置不变成未知键；任何身份都不许 set |
| `context.prompt_caching.cache_ttl` | 5m | never | 同上：本仓 grep 零命中 |
| `context.prompt_caching.enabled` | true | never | context_prompt_caching 块在本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `runtime.clarify_timeout` | 300 | never | 本仓 grep 零命中（clarify 工具不在本仓 ⇒ 该死键待复核） |
| `runtime.streaming` | true | never | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `runtime.temperature` | null | never | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `security.command_allowlist` | [] | never | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `security.dangerous_tools_require_approval` | true | never | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |
| `security.tool_safety_level` | standard | never | 本仓 grep 零命中（该死键待 DEAD_CONFIG 基线） |

> 死键是本版本的事实，不是判决：接线（消费点落地）后重跑本脚本，它们会自己离开这一段。实例级的「未知键」不在本表（那取决于实例配置），用 `shepherd profile get <id> --all` 看。

## 进程矩阵

（本版没有声明 `processes` 的键：`process` 态暂无成员）
