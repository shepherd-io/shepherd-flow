# 框架库存清单 · Framework Inventory

> 生成时间：2026-09-27 15:01 | 模块 17 | 工具 31 | 技能 34

> 本文件由 `shepherd inventory --refresh` 自动生成（代码的派生物），是生成时刻的代码快照（非实时）。代码是唯一事实源，代码变了重跑生成器即可刷新；请勿手改。

## 模块 · Modules（17）

### approval — 审批模块 · Approval package — 引擎 + 适配器 + 守卫.
- approval/adapters.py: `default_home_channel`、`ApprovalCallback`、`ApprovalAdapter`、`build_approval_intent`、`intent_digest_text`、`FeishuApprovalAdapter`
- approval/engine.py: `default_db_path`、`ApprovalRequest`、`ensure_schema`、`ApprovalEngine`、`migrate_story_approvals`
- approval/guard.py: `configure`、`ApprovalDenied`、`approval_guard`

### context — Context management — Builder, Budget, Compressor, Injector, SkillIndex,
- context/append_only.py: `AppendOnlyPrefix`
- context/budget.py: `BudgetSnapshot`、`TokenBudget`
- context/builder.py: `AgentContext`、`ContextBuilder`
- context/checker.py: `ContextChecker`、`create_context_checker`
- context/comparator.py: `CheckResult`、`normalize_content`、`is_tool_chain_msg`、`is_framework_injection`、`is_non_logged_msg`、`fingerprint`、`hash_system_prompt`、`check_rule_a`、`check_rule_b`、`check_turn_step_pairing`、`check_rule_c`、`run_all_checks`、`summarize`
- context/compressor.py: `CompressionResult`、`ContextCompressor`
- context/group_aware.py: `GroupAwareInjector`
- context/injector.py: `MemoryInjector`
- context/skill_index.py: `SkillIndexEntry`、`SkillIndexBuilder`

### core — Core orchestration logic.
- core/kernel.py: `TriggerKind`、`IdentityKind`、`KernelRefused`、`PersonaRequired`、`ExecutionSpec`、`ExecutionResult`、`AssembledRound`、`build_skill_loader`、`build_tool_registry`、`validate_spec`、`assemble`、`write_output`、`result_preview`、`format_run_trace`、`status_for_exception`、`run_execution`
- core/llm.py: `LLMError`、`LLM`
- core/loop.py: `build_registry`、`resolve_max_turns`、`set_locale`、`reminder_text`、`steer_channel_note`、`format_steer`、`is_steer_marker_text`、`last_interrupt_reason`、`last_exit_reason`、`set_progress_hook`、`agent_loop`、`agent_loop_with_audit`

### cron — Cron module — scheduled job system and synchronous delegation.
- cron/delegate.py: `DelegationError`、`DelegationTimeout`、`DelegationBlocked`、`DelegateResult`、`delegate_task`
- cron/delivery.py: `is_abnormal`、`owner_home_target`、`validate_delivery_target`、`resolve_delivery_target`、`record_wake`、`list_wakes`、`wake_count_last_hour`、`claim_wake`、`CronWakePoller`、`failure_history`、`build_escalation_message`、`deliver_result`、`escalate`、`build_suspend_notice`、`notify_suspended`、`notify_suspended_now`
- cron/executor.py: `OwnerNotFound`、`OwnerEnvironment`、`load_profile_env`、`load_owner_environment`、`owner_env_scope`、`handoff_dir`、`write_handoff`、`read_handoff`、`build_agent_prompt`、`default_agent_runner`、`execute_declared`
- cron/orchestration.py: `StepFailed`、`parse_steps`、`validate_steps`、`build_step_body`、`run_steps`
- cron/scheduler.py: `validate_schedule`、`compute_next_run`、`CronLease`、`get_job`、`list_jobs`、`create_job`、`update_job`、`set_job_status`、`remove_job`、`run_trigger_source`、`result_preview`、`format_run_trace`、`CronScheduler`、`start_cron_scheduler`
- cron/storage.py: `CronError`、`normalize_trigger_kind`、`ensure_schema`、`record_job_audit`、`audit_trail`、`get_story_binding`、`put_story_binding`、`touch_story_binding`、`list_story_bindings`、`list_run_records`
- cron/story_carrier.py: `StoryUnavailable`、`StoryBinding`、`validate_story_declaration`、`window_key`、`binding_key`、`run_task_prefix`、`trigger_kind_of_title`、`resolve_story`、`story_exists`、`is_recurring_story`、`create_carrier_story`、`build_story_context`、`recent_failures`、`write_back`、`round_records`、`summarize_result`、`artifacts_of`、`bindings_json`

### flow — Flow Engine — Story/Phase/Task 数据库 + 进度报告工具.
- flow/avatar.py: `AvatarIncarnation`、`avatar_name`、`is_avatar_name`、`host_of`、`number_of`、`display_name`、`allocate`、`release`、`release_session`、`get`、`lookup`、`list_incarnations`、`AvatarLimits`、`load_limits`、`load_enabled`、`QuotaDecision`、`count_active`、`count_suspended`、`quota_snapshot`、`acquire`、`suspend`、`resume`、`set_locale`
- flow/avatar_handoff.py: `enabled`、`ensure_schema`、`derive_todo`、`build_summary`、`record_handoff`、`record_from_delivery`、`record_recovery`、`set_verdict`、`list_handoffs`、`lookup_by_scene`、`pending_count`、`claim_handoff`、`anchor_of`、`continuation_target`、`build_continuation`、`HandoffInboxPoller`、`wait_for_idle`
- flow/avatar_lifecycle.py: `is_managed_channel`、`StartOutcome`、`clear_toggle_freeze`、`read_toggle`、`session_enabled`、`open_incarnations`、`waiting_entry`、`has_pending_approval`、`on_session_start`、`on_session_end`、`on_session_failed`、`reclaim_orphans`
- flow/avatar_queue.py: `QueuedAvatar`、`PromotionResult`、`EndOutcome`、`enqueue`、`enqueue_deferred`、`get`、`list_entries`、`pending`、`count_waiting`、`head`、`promote_next`、`cancel`、`end_incarnation`、`set_locale`
- flow/avatar_wake.py: `new_scene_id`、`WakeResult`、`wake`、`deliver`
- flow/avatar_wake_tree.py: `WakeTreeLimits`、`load_wake_tree_limits`、`effective_wake_tree_limits`、`WakeTreeMetrics`、`WakeTreePosition`、`WakeRefusal`、`ensure_schema`、`tree_metrics`、`admit`、`record_position`、`list_tree`、`wake_chain`、`list_refusals`
- flow/db.py: `FlowStory`、`FlowPhase`、`FlowTask`、`FlowBug`、`ProgressReport`、`StoryApproval`、`incarnation_ref`、`normalize_creator`、`is_incarnation_creator`、`auto_archive_reason`、`auto_archive_delivered_story`、`ensure_schema`、`truncate_title`、`create_story`、`set_story_owner`、`set_story_flow`、`record_flow_binding`、`list_flow_bindings`、`record_story_trigger`、`find_story_by_trigger`、`list_stories`、`get_story`、`get_story_opt`、`update_story_status`、`archive_story`、`reopen_story`、`create_phase`、`get_phase`、`get_story_phases`、`create_task`、`get_task`、`update_task_status`、`get_phase_tasks`、`check_phase_done`、`check_phase_has_progress_logs`、`check_story_complete`、`refresh_phase_statuses`、`write_progress_log`、`recent_progress_logs`、`current_phase`、`delete_story`、`create_approval`、`get_approval`、`update_approval_status`
- flow/delivery.py: `normalize_status`、`Delivery`、`DeliveryOutcome`、`owner_target`、`resolve_targets`、`delivery_dedup_key`、`find_delivery`、`list_deliveries`、`find_delivery_safe`、`record_delivery_safe`、`delivery_title`、`delivery_body`、`deliver`、`story_delivery`、`flow_pending_delivery`、`make_deliverer`
- flow/phase_approval.py: `PhaseApproval`、`request_phase_approval`、`decide_phase_approval`、`expire_stale_approvals`、`resumable_approvals`、`consume_phase_approval`、`get_phase_approval`、`list_phase_approvals`、`set_locale`
- flow/project_context.py: `set_story_id_provider`、`current_story_id`、`resolve_context`、`context_dict`、`Resolution`、`resolve_paths`、`scope_suffix`、`annotate`、`audit_db_path`、`list_scope_events`
- flow/projects.py: `ProjectError`、`ProjectNotFound`、`StoryNotFound`、`ProjectConflict`、`BindingConflict`、`Project`、`ProjectPath`、`StoryProjectBinding`、`StoryProjectContext`、`normalize_path`、`create_project`、`get_project_opt`、`get_project`、`list_projects`、`update_project`、`list_paths`、`add_path`、`remove_path`、`primary_path`、`bind_story`、`unbind_story`、`active_binding`、`list_bindings`、`resolve_story_project`
- flow/story_owner.py: `owner_model_enabled`、`creation_guard_enabled`、`human_only_transfer_enabled`、`Actor`、`current_actor`、`is_host_form`、`normalize_owner`、`derive_owner_from_creator`、`Decision`、`events`、`owner_of`、`claim_owner`、`may_create_story`、`may_dispatch`、`may_transfer`、`transfer_owner`、`uniqueness_report`、`refusal_payload`、`status`
- flow/summary_mode.py: `enabled`、`narrow_tools_enabled`、`turn_timeout_seconds`、`wake_from_payload`、`mark_wake`、`describe_wake`、`allowlist_not_registered`、`target_channel`、`allows_outbound`、`tool_category`、`record_refusal`、`refusals`、`clear_refusals`、`lifecycle`、`clear_lifecycle`、`SummaryTurn`、`chat_from_payload`、`human_sender`、`inbound_kind`、`enter_turn`、`active_turn`、`touch`、`mark_reported`、`exit_turn`、`exit_for_story`、`sweep`、`open_turns`、`reset_turns`、`story_is_final`、`dispatch_binding`、`allowed`、`SummaryPolicy`、`set_locale`、`policy_for`、`policy_if_active`、`block_home_reroute`、`reroute_blocked`、`note_reroute_refused`、`on_inbound`、`on_run_finished`
- flow/templates.py: `clean_phase_title`、`resolve_flow_phases`、`create_phases_for_flow`
- flow/trigger.py: `StoryTrigger`、`StoryTriggerResult`、`match_flows`、`known_flows`、`resolve_flow_candidates`、`bind_flow`、`trigger_dedup_key`、`flute_conv_ref`、`flute_request_dedup_key`、`resolve_creator_incarnation`、`trigger_story`、`format_flow_pending_question`、`build_request_intake_prompt`

### gateway — Gateway — multi-platform message ingress and egress.
- gateway/adapter_base.py: `InboundMessage`、`PlatformUser`、`SendResult`、`PlatformAdapter`、`has_edit_capability`、`edit_limit_per_message`
- gateway/card_topic.py: `bind`、`current`、`chat_id`、`bound`、`clear`
- gateway/card_trace.py: `short_hash`、`mask_id`、`mask_target`、`body_digest`、`scrub`、`message_id_of`、`current_agent`、`note`
- gateway/cli_adapter.py: `CLIAdapter`
- gateway/commands.py: `group_key`、`Command`、`render_help`
- gateway/core.py: `SessionManager`、`ContextAssembler`、`GatewayCore`、`create_gateway`
- gateway/delivery.py: `detect_markdown`、`resolve_msg_type`、`DeliveryEngine`
- gateway/delivery_channels.py: `is_permission_error`、`parse_target`、`DeliveryTransport`、`FeishuTransport`、`FluteTransport`、`default_transport_factory`、`DeliveryResult`、`ChannelDelivery`
- gateway/feishu_adapter.py: `classify_edit_response`、`FeishuAdapter`
- gateway/feishu_card.py: `build_card`、`build_non_self_card`、`build_approval_card`、`build_approval_resolved_card`、`render_rich`、`message_id_of_response`
- gateway/flow_enforcer.py: `Action`、`DomainChecklistRule`、`FlowRule`、`FlowMatch`、`sort_rules_by_priority`、`selector_label`、`build_flow_selector_options`、`mask_proper_nouns`、`build_default_rules`、`FlowEnforcer`、`build_flow_instruction`、`build_checklist_instruction`
- gateway/flow_manifest.py: `ToolCallRequirement`、`FlowManifest`、`build_manifest_from_flow`
- gateway/flute_adapter.py: `note_inbound_receipt`、`FluteAdapter`、`create_flute_adapter`
- gateway/imprint_async.py: `imprint_defaults`、`imprint_config`、`imprint_async_enabled`、`imprint_exit_b_enabled`、`ImprintDispatcher`
- gateway/knock_poller.py: `run_knock_poller`
- gateway/learning_task.py: `load_last_review_at`、`record_review_tick`、`amend_review_tick`、`trace_review_outcome`、`seconds_until_due`、`ReviewDecision`、`decide_review`、`should_review_now`、`run_learning_loop`、`review_conclusion_items`
- gateway/markdown_compat.py: `MarkdownCompat`
- gateway/non_self_card.py: `enabled`、`topic_reply_enabled`、`queue_reports_enabled`、`queue_max_wait_seconds`、`is_non_self`、`infer_source`、`resolve_source`、`kind_key`、`build_card`
- gateway/outbound_identity.py: `build_identity`、`bind_channel`、`channel`、`bind_host`、`host`、`set_avatar`、`clear`、`current`、`by`、`owner`、`identity`、`stamp`
- gateway/post_loop_guard.py: `ViolationSeverity`、`GuardDecision`、`GuardViolation`、`GuardResult`、`RefState`、`Reference`、`RefVerdict`、`extract_references`、`step_product_objects`、`claims_adjectival_completion`、`ReferenceResolver`、`trail_blob`、`covered_by_trail`、`verify_references`、`PostLoopGuard`、`AuditLogger`、`default_audit_db_path`、`get_audit_logger`
- gateway/report_card.py: `set_sinks`、`sinks_wired`、`wait_for_turn_end`、`report_title`、`report_body`、`present_report`
- gateway/review_agent.py: `ReviewResult`、`ReviewAgent`、`create_review_agent`
- gateway/review_insight_inbox.py: `ensure_schema`、`normalize_items`、`deliver`、`take_pending`、`pending_count`、`lookup`、`prune`
- gateway/router.py: `AgentRouter`
- gateway/run_feishu.py: `GatewayHardTimeout`、`on_card_action`、`on_msg`
- gateway/silent_events.py: `SilentEventData`、`SilentEventProcessor`、`enabled`、`silent_types`、`install`、`describe`
- gateway/status.py: `is_persistent_change`、`parse_tool_json`、`callback_notified`、`set_framework_event_sink`、`get_framework_event_sink`、`set_tool_group_break_sink`、`get_tool_group_break_sink`、`notify_tool_group_break`、`StatusReporter`、`CLIStatusReporter`、`FeishuStatusReporter`、`JournaldStatusReporter`、`NullStatusReporter`、`get_reporter`
- gateway/storm_fuse.py: `pair_of`、`pair_key`、`split_pair_key`、`enabled`、`window_seconds`、`max_new_conversations`、`StormDecision`、`set_alert_sink`、`alert_sink`、`build_alert_text`、`count_in_window`、`is_fused`、`open_fuses`、`note_new_conversation`、`release`、`reset_pair`、`status`
- gateway/system_message_log.py: `ensure_schema`、`record_outbound`、`lookup`、`ownership_of`、`is_system_message`、`prune`、`count`
- gateway/tool_digest.py: `set_renderer`、`renderer`、`begin`、`clear`、`note`、`records`、`total`、`enabled`、`render`、`apply`
- gateway/tool_use_enforcer.py: `EnforcementMode`、`EnforcerConfig`、`ToolUseEnforcer`

### kanban — Kanban module — task board, dispatcher, worker.
- kanban/data.py: `KanbanTask`、`KanbanComment`、`create_task`、`get_task`、`list_tasks`、`update_task_status`、`add_comment`、`add_parent_link`、`check_and_promote_children`
- kanban/dispatcher.py: `Dispatcher`
- kanban/tools.py: `kanban_show`、`kanban_list`、`kanban_create`、`kanban_complete`、`kanban_block`、`kanban_comment`、`kanban_heartbeat`、`kanban_unblock`、`kanban_link`
- kanban/worker.py: `Worker`、`main`

### learning — 学习闭环 — Agent 自进化。
- learning/conflict_detector.py: `Conflict`、`Resolution`、`ConflictDetector`、`ConflictResolver`
- learning/contradiction_detector.py: `Contradiction`、`ContradictionDetector`
- learning/curator_reflector.py: `SessionPattern`、`SkillEvaluation`、`DuplicateGroup`、`ReflectionReport`、`CuratorReflector`
- learning/skill_autocreator.py: `SkillCandidate`、`TrajectorySession`、`SkillAutoCreator`、`TrajectoryStore`
- learning/skill_candidates.py: `SkillCandidateDraft`、`SkillCandidateRecord`、`SkillPatternExtractor`、`session_digest`、`SkillCandidateQueue`

### memory — 刻印引擎 — Gate + 容量管理 + 画像 + 三层记忆整理器 + 共享信号层 + 共享记忆作用域.
- memory/capacity.py: `CapacityManager`
- memory/curator.py: `CuratorReport`、`MemoryCurator`
- memory/cursor.py: `UnreadCursor`
- memory/gate.py: `GateCandidate`、`GateResult`、`MemoryGate`
- memory/prefilter.py: `Rule`、`is_pure_pleasantry`、`PrefilterDecision`、`PrefilterStats`、`ImprintPrefilter`、`skip_lines`
- memory/profile_builder.py: `ProfileTrait`、`CuratorResult`、`ProfileBuilder`、`ProfileCurator`
- memory/shared.py: `DuplicateError`、`InvalidScopeError`、`SharedMemory`、`SharedMemoryManager`
- memory/signal_store.py: `ContextSignal`

### migrations — 数据库迁移 · SQL migration scripts（schema 演进史）
- （无公开函数/类）

### perception — Perception layer — shared context perception and capability routing.
- perception/capability_matrix.py: `CapabilityEntry`、`MatchResult`、`CapabilityMatrix`
- perception/lens.py: `PerceptionLens`
- perception/perceiver.py: `SharedContextPerceiver`
- perception/scheduler.py: `PerceptionScheduler`
- perception/signals.py: `PerceptionSignal`、`SharedMemorySignal`、`ProcessStepSignal`、`NewSkillSignal`、`DeliverableSignal`

### process — Process Engine — unified orchestration layer.
- process/approval.py: `ApprovalRequest`、`ApprovalManager`
- process/engine.py: `StepResult`、`ProcessResult`、`ProcessEngine`
- process/execution_body.py: `BodySpec`、`BodyError`、`BodyUnknown`、`PersonaUnavailable`、`IdentityUnavailable`、`BodyDisabled`、`BodyConfig`、`body_block`、`independent_body_enabled`、`adopted_by_independent_body`、`resolve_body`、`Persona`、`load_persona`、`BodyIdentity`、`load_identity`、`ensure_slot_schema`、`load_last_slot`、`record_slot`、`load_slots`、`BodyPlan`、`plan_body_run`、`BodyContext`、`session_id_for`、`agent_turn_driver`、`register_driver`、`get_driver`、`startup_lines`、`cycle_lines`、`run_slot`、`run_body_cycle`、`run_body_loop`、`build_parser`、`main`
- process/instantiator.py: `ProcessInstance`、`InstantiationError`、`TemplateInstantiator`
- process/requirement_log.py: `RequirementLog`、`ProcessExecution`、`create_requirement_log`、`get_requirement_log`、`list_requirement_logs`、`update_requirement_status`、`write_process_execution`、`mark_execution_completed`
- process/template.py: `Parameter`、`Checkpoint`、`ProcessStep`、`ExceptionHandler`、`ProcessTemplate`、`TemplateParseError`、`parse_template`、`parse_template_file`、`parse_template_from_skill_md`、`TemplateValidationError`

### profile_cli — Profile CLI — combined profile + curator subcommands.
- profile_cli/curator.py: `register_curator_subparser`、`handle_curator_command`
- profile_cli/profile.py: `register_subparser`、`handle_command`

### providers — Provider package — registry, adapters, and cache monitoring.
- providers/_registry.py: `Provider`、`ProviderRegistry`
- providers/adapters.py: `AdapterRequest`、`AdapterResponse`、`ProviderAdapter`、`OpenAICompatibleAdapter`、`DeepSeekAdapter`、`OpenAIAdapter`、`AnthropicAdapter`、`GenericAdapter`、`get_adapter`
- providers/cache_monitor.py: `CacheMetrics`、`CacheMonitor`

### security — Shepherd Security — approval engine, audit logging, and SelfGuard.
- security/approval.py: `RiskLevel`、`ApprovalMode`、`ApprovalEngine`
- security/audit.py: `AuditLogger`、`create_audit_logger`
- security/roles.py: `env_profile_id`、`current_profile_id`、`profile_id_is_explicit`、`get_profile_role`、`can_publish_skills`、`get_profile_developer_mode`、`is_admin_role`、`list_admin_profile_ids`
- security/self_guard.py: `SelfIdentity`、`GuardResult`、`check_command`、`check_path`、`audit_db_path`、`audit_block`、`audit_allow`、`list_events`、`set_approval_deps`、`set_session`、`session_chat_id`、`session_agent_profile`、`request_code_modify_approval`、`format_block_message`、`summarize`

### skills — Skills system — load, match, and inject skill content into agent context.
- skills/contract_validator.py: `KnowledgeContract`、`CapabilityContract`、`ProcessContract`、`SkillUsageTracker`、`ValidationIssue`、`ValidationReport`、`ContractValidator`
- skills/discoverer.py: `SkillFormat`、`SourceType`、`DuplicateLevel`、`DiscoverySource`、`SkillCandidate`、`DuplicationReport`、`DiscoveryReport`、`scan_clawhub`、`scan_anthropic_skills`、`scan_local_profiles`、`SkillFormatDetector`、`SkillAdapter`、`SkillDuplicationDetector`、`SkillDiscoverer`、`build_default_sources`、`discover_all`
- skills/flow_scanner.py: `ScannedTrigger`、`ScanIssue`、`FlowScanReport`、`load_proper_nouns`、`TriggerValidator`、`FlowScanner`
- skills/flow_validator.py: `FlowSkillValidator`
- skills/injector.py: `inject_skills`
- skills/loader.py: `validate_skill_conflicts`、`Skill`、`SkillLoader`
- skills/skill_index.py: `build_skill_index`、`write_skill_index`、`load_skill_index`
- skills/usage_tracker.py: `UsageTracker`

### tools — Built-in tools for Shepherd agents.
- tools/cron_tool.py: `set_approval_deps`、`set_cron_remove_context`、`set_locale`、`handler`
- tools/db_query.py: `validate_sql`、`format_table`、`db_query`
- tools/gen_inventory.py: `InventoryResult`、`collect_modules`、`collect_tools`、`collect_skills`、`collect_migrations`、`generate_inventory`、`build_compact_summary`、`run_cli`、`main`
- tools/memory.py: `create_memory_tool`
- tools/patch_tool.py: `patch`
- tools/project_tool.py: `set_approval_deps`、`set_project_context`、`create_handler`、`list_handler`
- tools/read_file.py: `ReadLimits`
- tools/registry.py: `ToolCallRecord`、`ToolRegistry`
- tools/search_tool.py: `reset_unbound_scope_hints`、`unbound_scope_hint`、`search_files`
- tools/send_message.py: `set_delivery_sink`、`delivery_sink`
- tools/skill_manage.py: `create_skill_manage_tool`
- tools/skill_publish.py: `create_skill_publish_tool`
- tools/skill_view.py: `skill_view_handler`
- tools/skills_list.py: `skills_list_handler`
- tools/story_approval.py: `set_locale`、`handler`
- tools/story_archive.py: `set_archive_callbacks`、`set_bind_context`、`set_approval_deps`、`set_approval_context`、`set_locale`、`story_age_minutes`、`archive_gate`、`handler`
- tools/story_bind.py: `set_bind_callbacks`、`set_bind_context`、`handler`
- tools/story_create.py: `handler`
- tools/story_delete.py: `set_approval_deps`、`set_delete_context`、`set_locale`、`handler`
- tools/story_flow_bind.py: `set_locale`、`handler`
- tools/story_list.py: `handler`
- tools/story_ownership.py: `handler`
- tools/story_phase.py: `set_profile`、`set_advance_callbacks`、`story_advance_handler`、`story_complete_handler`
- tools/story_progress.py: `handler`
- tools/story_view.py: `handler`
- tools/syntax_check.py: `check_syntax`、`error_fingerprints`
- tools/todo_tool.py: `set_locale`、`TodoStore`、`reset_store`
- tools/write_signal.py: `set_backend`

## 工具 · Tools（31）

### cron（cron_tool.py）
- 登记 / 管理本智能体自己的周期任务 · Register and manage this agent's own periodic jobs. action: list | show | create | update | enable | disable | remove. 创建周期任务等于获得持续执行权（一次动作会重复发生），因此边界在工具层强制： - 归属 = 调用者自己（不得代他人登记）

### db_query（db_query.py）
- Use this instead of sqlite3 in terminal. 只读数据库查询 · Read-only SQLite query against whitelisted framework databases (flow/memory/runtime/audit/registry). SQL must start with SELECT/WITH; write operation

### list_flute_agents（list_flute_agents.py）
- 列出牧笛 Agent 目录 · List Flute agent directory — Query all registered agents in the Flute Post system. Returns agent_id, display_name, framework, and online status for each agent. Use optional `name` para

### memory（memory.py）
- 保存持久记忆。主动判断，不要等被要求。 WHEN TO SAVE: - 用户纠正了你 - 用户分享了偏好/习惯/个人信息 - 你发现了环境事实（OS、工具、路径） - 你学到了新的工作流或API用法 - 用户说'记住' PRIORITY: 用户纠正 > 偏好 > 环境事实 > 流程知识 ACTION: add(新增), update(更新已有), remove(删除)

### patch（patch_tool.py）
- Use this instead of sed/awk in terminal. Targeted find-and-replace edits in files. Uses fuzzy matching (4 strategies) so minor whitespace/indentation differences won't break it. 项目上下文 · Project contex

### project_create（project_tool.py）
- 创建「项目」（业务范围的声明）· Create a project (a business-scope declaration).\n🔴 **本工具需人类授权**：调用后通过审批引擎发送飞书授权卡并等待用户确认，未批准（含拒绝 / 超时 / 无审批通道）**不创建任何东西**。\n项目建好后 `story_create(project="<name>")` 即可把 Story 绑到该范围。\n参数

### project_list（project_tool.py）
- 列出全部「项目」及其路径 · List projects and their paths (read-only).\n只读、无需授权 —— 用来确认「有哪些项目 / 项目在哪些路径上」，结果可直接用于 story_create(project=...) 与路径类工具的作用域。

### read_file（read_file.py）
- Use this instead of cat/head/tail in terminal. Read the contents of a file in the workspace. Returns the file content as a string, or an error message. 三层访问分层 · Three-tier access: ① ≤100 KB is returne

### search_files（search_tool.py）
- Use this instead of grep/rg/find in terminal. 搜索文件内容或文件名 · Search file contents or find files by name. Runs OUT-OF-PROCESS: content search uses ripgrep (rg), falling back to grep; file-name search use

### send_message（send_message.py）
- Send a message. Use target='flute:agent_id' for Flute (牧笛) agents, or target='feishu:chat_id' for Feishu chats. For Flute: flute_type=chat (FYI), task (multi-round), query (one-shot ask), answer (one-

### skill_manage（skill_manage.py）
- 管理技能（持久化的流程知识）。 CREATE WHEN (主动，不要等被要求): - 复杂任务成功（5+工具调用） - 克服了错误/踩了坑 - 用户纠正后找到了正确做法 - 发现了非平凡的工作流 - 同一工具组合在多次会话中出现 UPDATE WHEN: - 技能指南过时或错误 - 使用了技能但发现缺失步骤 SKIP: 简单一次性操作、已覆盖的内容 created_by=agent 表示智能体自主

### skill_publish（skill_publish.py）
- 发布/更新共享层公共技能（L2）· Publish shared skills. 仅限 skill-admin / platform-admin 角色使用；无权限调用会被拒绝且不产生写操作。 Restricted to skill-admin / platform-admin roles; unauthorized calls are denied with no writes performed

### skill_view（skill_view.py）
- Load the full content of a specific skill by name. Use this after skills_list to read a skill's complete instructions. The name must match a skill directory name (e.g. 'my-skill').

### skills_list（skills_list.py）
- Scan the configured skills directory and return a markdown index of all available skills with name, description, and trigger conditions. Use this to discover what skills are installed without loading 

### story_advance（story_phase.py）
- 申请推进到下一阶段 · Request phase advancement.\n当完成当前 Phase 的所有 Task 后调用。\n系统会检查所有 Task 是否 done + 有 progress_log。\n通过 → 当前 Phase → Done，下一 Phase → In Progress。\n不通过 → 返回拒绝原因 + 缺失项列表。

### story_approval（story_approval.py）
- B 类审批（人类决策）通道 · Class-B approval channel (human decisions).\n用于「能等小时/天级」的放行请求（如 Phase 2 PRD / Phase 3 方案请人类确认）——与「秒级危险动作」的 A 类工具审批（story_delete / cron remove 的 600s 同步挂起）不同。\naction=request: 登记 pendin

### story_archive（story_archive.py）
- 归档/恢复 Story · Archive or reopen a Story.\n归档（action='archive'）：标记 archived + 解绑会话焦点 + 记录归档时间 —— 话题真正终结时用，done 之后仍可继续对话（补充/复盘），只有归档才结束话题。\n⚠️ 归档闸门：目标未完成（open / in_progress）或为本会话新建时，归档需人类授权 —— 调用后发授权卡等待

### story_bind（story_bind.py）
- 绑定/解绑当前会话到 Story · Bind/unbind session to Story.\naction='bind': 绑定到指定 Story（需要 story_id）\naction='unbind': 解除绑定

### story_complete（story_phase.py）
- 申请完成 Story · Request story completion (L3 硬拦截).\n所有 Phase 所有 Task 完成后调用。\n系统强制检查：所有 Task 有 progress_log + 无未处理 Bug。\n不通过 → 硬拒绝（hard reject），必须修复缺失项后重试。

### story_create（story_create.py）
- 创建 Story 结构 · Create Story entity (Story/Phase/Task).\n必须先创建 Story → Phase → Task，按层级顺序。\nentity='story': title = 需求的一句话摘要（建议 ≤50 字，超 50 自动截断），完整需求描述放 content 参数（可选）；可选 flow 参数自动创建 Phase；可选 project 参数

### story_delete（story_delete.py）
- 删除 Story · Delete Story (requires user approval).\n调用后通过审批引擎发送飞书授权卡并等待用户确认，不直接删除。\nSends a Feishu approval card via the approval engine and waits — does NOT delete directly.

### story_flow_bind（story_flow_bind.py）
- 把 Story 显式绑定到某个流程并按其模板建立阶段 · Bind a Story to a flow. 用途：Story 处于「流程待选 / 未绑定流程」状态（如牧笛 request 吸入的需求）时， 由智能体在流程确定后机械绑定 —— 可审计、可幂等，不再需要手工建 Phase。 flow 必须是**已知流程型流程**（未知名称会被拒绝并返回可选清单）—— 不要臆造流程名、不要让本工具代替匹配

### story_list（story_list.py）
- 列出 Story · List all Stories.\n可选 status 过滤（open/in_progress/done/archived）；\norder_by=created_at|updated_at（默认 updated_at），order_dir=asc|desc（默认 desc，找最老的用 asc）；\nverbose=false（默认）精简输出：title 截断 40 字、不

### story_owner（story_ownership.py）
- 查看或转让 Story 的所有权 · Inspect or transfer Story ownership. 每条 Story **有且仅有一个所有者**，且**只有所有者可以调度**（派发 / 拆解 / 推进）；所有者**必须是本体**（分身不得担任）。 action='view' → 只读：所有者 / 我有没有调度权 / 最近判定留痕 action='transfer' → 转让所有权（**

### story_progress（story_progress.py）
- 汇报 Task 进度 · Report task progress.\n在开始一个 Task 时调用（status='in_progress'），在 Task 完成时调用（status='done'）。\n如果被阻塞，在 blockers 中列出阻塞原因。\n系统会记录到 progress_log 并在 story_advance/story_complete 时验证。

### story_view（story_view.py）
- 查看 Story 详情 · View Story with Phases and Tasks.\n返回 Story 信息 + 所有 Phase + 每个 Phase 的 Task 列表。\n含 project_scope（本次范围）：已绑定项目 ⇒ project / paths / primary；未绑定 ⇒ 明确标注「未绑定项目（搜索范围 = 未限定）」

### terminal（terminal.py）
- Execute shell commands on a Linux environment. Do NOT use cat/head/tail to read files — use read_file instead. Do NOT use grep/rg/find to search — use search_files instead. Do NOT use ls to list direc

### todo（todo_tool.py）
- Manage task list for complex multi-step work. Call with no params to read current list. Writing: todos array to create/update. merge=true updates by id. Status: pending|in_progress|completed|cancelled

### web_search（web_search.py）
- Fetch the content of a web page URL and return it as plain text. HTML pages are stripped of tags for readability. Results are truncated at 50000 characters. Use this to read documentation, API referen

### write_file（write_file.py）
- Use this instead of echo/cat heredoc in terminal. Write content to a file in the workspace. Creates parent directories if needed. Automatically checks syntax for .py/.json/.yaml/.yml/.toml files and r

### write_signal（write_signal.py）
- 向共享层写入一条信号，供其他 Agent 通过共享感知发现。用于 Agent 间协作。

## 技能 · Skills（34）

### architecture-review-flow · process
- 架构巡检 · Architecture Review (Side B). 只分析不修改，输出改进建议清单。用户说「架构」「代码质量」「巡检」时触发。 Read-only analysis. Outputs a review report with prioritized recommendations.

### backend-debug-checklist · capability
- 后端接口/服务 bug 排查检查清单。使用场景：接口报错、500、超时、 日志异常、中间件/缓存/DB 相关问题。与 bug-fix-flow 配合使用。 Use when debugging backend/API/service issues — errors, 5xx, timeouts, slow queries, cache or DB problems. Companion to bu

### bug-fix-flow · process
- 通用代码 Bug 修复 · General Code Bug Fix. 复现 → 根因 → 修复 → 回归。先理解再动手，绝不盲改。用户说「修 bug」「修复」「排查」「fix」「debug」时触发。 Reproduce → root cause → fix → regression. Understand before changing — never blind-fix.

### code-review-flow · process
- 代码审查标准流程 · Standard code review workflow. 4-step checklist: design conformance → interface contracts → test coverage → compliance. Engine-driven with checkpoint verification at each step. Results repo

### coding-flow · process
- 5 阶段编程管线 · 5-Phase Coding Pipeline. 对齐→规划→分解→TDD→交接。每个阶段有明确检查点，跳过=违规。 Align→Plan→Decompose→TDD→Handoff. Checkpoint-gated phases.

### coding-philosophy · capability
- 写码哲学——何时复用、何时造轮子的决策指南。 当 coding-flow Step 1 提示「可能已有等价实现」、或你准备新增函数/模块/工具时加载。 按决策树判断：业务交付→复用优先；基建/性能→允许造轮子须附基准测试；无法判断→不改。

### concurrency-debug-checklist · capability
- 并发问题 bug 排查检查清单。使用场景：死锁、竞态条件、线程/进程问题、 数据竞争、偶发且难以复现的 bug。与 bug-fix-flow 配合使用。 Use when debugging concurrency issues — deadlocks, race conditions, thread/process problems, data races, flaky bugs. Compan

### create-agent-flow · process
- 从零创建 Shepherd 智能体（新 agent）的流程：Profile 骨架 → soul 人格 → 飞书 Bot → 团队注册 → 启动验证。 Create a new Shepherd agent profile from scratch: skeleton → soul → Feishu bot → team registration → launch. 当用户说「创建/新建一个智能体/

### create-feishu-doc-flow · process
- 创建飞书云文档的标准流程 · Create Feishu cloud document workflow. 5-step process: confirm doc info → preprocess content → create doc → handle permissions → report results. Engine-driven with checkpoint verificati

### create-flow · process
- 新增 Flow（流程型技能）的标准流程：需求确认 → 模板生成 → 内容填充 → 自动校验 → 触发注册 → 测试交付。当用户要「新建流程」「流程固化」「create-flow」等时触发。 Standard process for creating a new Flow (process-type skill): confirm → scaffold → fill → validate → reg

### data-debug-checklist · capability
- 数据/数据库 bug 排查检查清单。使用场景：数据不一致、查询结果错误、 数据迁移问题、脏数据、校验失败。与 bug-fix-flow 配合使用。 Use when debugging data/DB issues — inconsistent data, wrong query results, migration problems, dirty data, validation failure

### flow-selector · process
- 为裸 Story 选择合适的 Flow 模板 — Select the right Flow for a bare Story

### frontend-debug-checklist · capability
- 前端页面/UI bug 排查检查清单。使用场景：页面白屏、渲染异常、样式错乱、 交互失效、浏览器控制台报错。与 bug-fix-flow 配合使用。 Use when debugging frontend/UI issues — white screen, rendering bugs, broken styles, dead interactions, console errors. Compa

### git-workflow · capability
- Git version control workflow for Shepherd development. Covers branch strategy (develop/master), Conventional Commits, version tagging, commit-msg hooks, and release process. Use when working with git,

### kanban-create-task-flow · process
- 流程化看板任务创建 · Process-driven kanban task creation. 4-step process: clarify requirements → assign executor → create task → verify creation. Ensures tasks are created with proper assignee, body, and notif

### kanban-protocol · capability
- Multi-agent collaboration protocol via Kanban boards in the Shepherd framework. Defines handoff formats, task status usage, comment conventions, and subtask creation. Use when coordinating work betwee

### lark-cli-guide · capability
- Guide for using lark-cli to interact with Feishu/Lark platform APIs, documents, wikis, and messaging. Teaches agents how to create docs, move content to wikis, send messages (text and post format), an

### lark-markdown-format · knowledge
- Feishu/Lark message Markdown rendering compatibility rules. All agents must follow these output format constraints when replying in Feishu. Covers the table prohibition, correct format alternatives, s

### memory-confirm-flow · process
- 记忆确认 · Confirm memory. 查找候选记忆 → 用户确认 → 晋升 long_term → 告知。用户说「确认记忆」「记住这个」「锁定这条记忆」时触发。 Find candidate memory → user confirms → promote to long_term → notify.

### migrate-agent-flow · process
- 把已有智能体（Hermes/其他框架）完整迁移到 Shepherd 的流程：资产盘点 → profile 就绪 → 切换 → 收尾。 Migrate an existing agent (Hermes/other framework) into Shepherd as a full migration: inventory → profile → cutover → wrap-up. 当用户说「迁

### ops-flow · process
- 运维/维护类简单任务流程。使用场景：删除废弃 Story、清理遗留数据、处理掉线告警、 批量维护操作等日常运维工作。比 coding-flow 轻量，不涉及代码开发。 Ops/maintenance workflow for simple recurring tasks — cleanup, deletion, offline alerts, batch maintenance. Lighter 

### performance-debug-checklist · capability
- 性能问题 bug 排查检查清单。使用场景：响应慢、卡顿、耗时高、延迟大、 瓶颈定位。与 bug-fix-flow 配合使用。 Use when debugging performance issues — slow responses, lag, high latency, bottleneck hunting. Companion to bug-fix-flow.

### plan · capability
- Plan mode — write actionable markdown plans before coding. Research codebase, design approach, create bite-sized tasks. Use when building multi-step features or breaking down complex requirements.

### prototype-flow · process
- 快速原型 · Quick Prototype (Side A). 在临时目录验证想法，不进入主代码库。用户说「先试试」「能不能做」时触发。 Temp-dir validation. No context/PRD/tests — just build, run, decide.

### shared-memory-read-flow · process
- 共享记忆读取 · Read shared memory. 查询共享感知层并汇报——禁止编造，只汇报实际读取内容。用户说「共享层有什么」「其他羊知道吗」「查共享」时触发。 Query the shared perception layer and report only what was actually read — never fabricate.

### shared-memory-write-flow · process
- Standard workflow for writing to shared memory in the Shepherd team. Determines scope, extracts content, writes with fallback, and verifies. Notification is handled automatically by each agent's unrea

### shepherd-agent · unknown
- Self-awareness meta-skill for Shepherd agents. Describes agent identity, capabilities, boundaries, configuration sources, runtime constraints, and multi-agent collaboration rules. This is a prerequisi

### shepherd-flute · knowledge
- 牧笛跨智能体通信 — 向其他智能体发送消息、上报问题、分配任务（统一使用 send_message 工具）

### shepherd-skill-creator · unknown
- Meta-skill teaching Shepherd agents how to create new skills from execution traces. Covers when to create a skill (repeated patterns, accumulated pitfalls, user corrections, cross-agent reuse), the ag

### shepherd-skill-discoverer · unknown
- Meta-skill for discovering skills from the external ecosystem (ClawHub, Anthropics skills repo, Cursor/Copilot community, other Shepherd agents) and importing or adapting them into the Shepherd skill 

### shepherd-story · knowledge
- Flow Story 完整操作 — 创建/查看/绑定/推进/完成流程实例

### systematic-debugging · capability
- 4-phase root cause debugging. Understand bugs before fixing — reproduce, isolate, hypothesize, fix with a regression test. Use for test failures, unexpected behavior, performance problems, and build/i

### test-driven-development · capability
- Test-Driven Development — RED-GREEN-REFACTOR cycle. Write tests first, watch them fail, then write minimal code to pass. Use for new features, bug fixes, and behavior changes.

### test-flow · process
- 独立测试与验证 · Independent Testing & Verification. 验证已有功能是否按预期工作，只报告不修改生产代码。用户说「测试」「验证」「验收」「回归」时触发。 Verify existing functionality against expectations. Report only — never change production code.

## 迁移 · Migrations（20）

- 001_initial_schema.sql
- 002_memories.sql
- 003_context_blocks.sql
- 004_compression.sql
- 005_token_budget.sql
- 006_profile_registry.sql
- 007_requirement_tickets.sql
- 008_cache_metrics.sql
- 009_kanban_tables.sql
- 010_cron_tables.sql
- 011_requirement_progress.sql
- 012_learning_loop.sql
- 013_perception_layer.sql
- 014_shared_memory_v12.sql
- 015_tiered_memory.sql
- 016_session_lineage.sql
- 017_cron_lifecycle.sql
- 018_cron_ownership_delivery.sql
- 019_cron_story_orchestration.sql
- 020_execution_body_slots.sql
