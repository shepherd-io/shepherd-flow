# 框架库存清单 · Framework Inventory

> 生成时间：2027-01-01 01:01 | 模块 25 | 工具 28 | 技能 35

> 本文件由 `shepherd inventory --refresh` 自动生成（代码的派生物），是生成时刻的代码快照（非实时）。代码是唯一事实源，代码变了重跑生成器即可刷新；请勿手改。

## 模块 · Modules（25）

### api — 对外 API · 只读接口包（设计：``docs/design/api-and-state-integrity.md``）。
- api/__main__.py: `build_parser`、`main`
- api/app.py: `RouteSpec`、`WriteRequest`、`Response`、`Config`、`ApiApp`、`build_write_request`、`contract_path`、`openapi_document`、`contract_operations`、`served_operations`、`implemented_write_operations`、`routed_operations`、`pending_operations`、`contract_coverage`
- api/audit.py: `audit_db_path`、`rejection_ttl_days`、`prune_rejections`、`sanitize_rejection_details`、`dumps_rejection_details`、`insert_rejection`、`list_rejections`、`record_denial`
- api/auth.py: `Authenticated`、`expected_audience`、`bearer_token`、`acting_as_header`、`resolve_credential`、`authenticate`
- api/branch_audit.py: `sanitize`、`sanitize_fingerprint`、`sanitize_route_snapshot`、`sanitize_context_manifest`、`audit_branch`、`audit_run`、`audit_handoff`、`audit_acceptance`、`audit_merge`、`audit_event`、`page_branch_events`、`latest_discard_record`
- api/db.py: `local_ms`、`connect_readonly`、`close_quietly`、`missing_surface`、`shipped_migration_versions`、`applied_versions`、`agent_key_owner_report`、`gate_report`、`readiness`
- api/errors.py: `ApiError`、`unauthorized`、`account_disabled`、`token_expired`、`project_hidden`、`forbidden_role`、`ownership_denied`、`grant_denied`、`acting_as_denied`、`grant_exceeds_owner`、`expected_revision_required`、`acting_as_invalid`、`acting_as_not_owner`、`acting_as_not_supported`、`from_ownership_error`、`from_ownership_store_error`、`story_hidden`、`invalid_argument`、`identity_not_found`、`project_name_immutable`、`invalid_cursor`、`offset_not_supported`、`unsupported_media_type`、`not_implemented`、`method_not_allowed`、`operation_not_found`、`internal_error`、`schema_unsupported`、`identity_lookup_error`、`from_subject_code`
- api/reads.py: `roles_at_least`、`decode_keyset`、`authorized_project_ids`、`role_in_project`、`project_of_story`、`issue_exists`、`list_projects`、`list_members`、`get_member`、`list_project_identities`、`list_directory_identities`、`member_events`、`project_events`、`list_subscriptions`、`get_subscription`、`list_versions`、`get_version`、`list_sprints`、`get_sprint`、`list_issues`、`issue_task_counts`、`resolve_issues`、`get_issue`、`resolve_issue_id`、`get_issue_by_project_number`、`get_story_flow`、`story_events`、`issue_gate_decisions`、`operation_result`、`list_agent_branches`、`get_agent_branch`、`list_agent_branch_acceptances`、`list_agent_branch_merges`、`get_agent_branch_audit`、`list_agent_runs`、`get_agent_run_handoff`、`get_agent_run`、`get_agent_run_tree`、`get_agent_branch_tree`、`task_execution_access_info`、`get_task_execution`、`issue_field_context`
- api/server.py: `ApiServer`、`ApiRequestHandler`、`serve`
- api/status_semantics.py: `payload`

### approval — 审批模块 · Approval package — 引擎 + 适配器 + 守卫.
- approval/adapters.py: `default_home_channel`、`ApprovalCallback`、`ApprovalAdapter`、`cache_body_main`、`cached_body_main`、`clear_body_main_cache`、`build_approval_body`、`build_approval_intent`、`intent_digest_text`、`FeishuApprovalAdapter`
- approval/decider_identity.py: `DeciderIdentity`、`resolve_decider`、`ApprovalActor`、`resolve_approval_actor`
- approval/engine.py: `ApprovalStorageError`、`default_db_path`、`ApprovalRequest`、`ensure_schema`、`ensure_schema_on`、`effective_scope_for`、`ApprovalEngine`、`migrate_story_approvals`
- approval/grants.py: `Grant`、`ensure_schema`、`add_always`、`lookup`、`revoke`、`list_active`、`list_by_use_count`、`grant_usage_by_scope`、`prune`、`session_add`、`session_lookup`、`touch_session`、`forget_session`、`clear_session_grants`、`session_grant_count`
- approval/guard.py: `configure`、`ApprovalDenied`、`approval_guard`
- approval/identity_repair.py: `RepairError`、`inventory`、`repair_approval_ownership`
- approval/pattern.py: `ScopeHint`、`derive_scope_hint`
- approval/project_actions.py: `ApprovalError`、`requires_owner_approval`、`get_request`、`list_requests`、`requester_status`、`account_name`、`active_human_owner_uids`、`has_active_human_owner`、`decider_check`、`build_snapshot`、`create_request`、`decide_request`

### context — Context management — Builder, Budget, Compressor, Injector, SkillIndex,
- context/agents_md.py: `load_agents_md`
- context/append_only.py: `AppendOnlyPrefix`
- context/budget.py: `BudgetSnapshot`、`TokenBudget`
- context/builder.py: `LegacySignal`、`render_date_anchor`、`AgentContext`、`ContextBuilder`
- context/checker.py: `ContextChecker`、`create_context_checker`
- context/comparator.py: `CheckResult`、`normalize_content`、`is_tool_chain_msg`、`is_framework_injection`、`is_non_logged_msg`、`fingerprint`、`hash_system_prompt`、`check_rule_a`、`check_rule_b`、`check_turn_step_pairing`、`check_rule_c`、`run_all_checks`、`summarize`
- context/compressor.py: `split_message_turns`、`tail_token_budget`、`tail_turn_count`、`CompressionResult`、`ContextCompressor`
- context/group_aware.py: `GroupAwareInjector`
- context/injection_config.py: `MemoryInjectionLimits`、`require_positive_int`、`resolve_injection_limits`
- context/injector.py: `MemoryInjector`
- context/skill_index.py: `SkillIndexEntry`、`SkillIndexBuilder`
- context/window.py: `reset_window_warnings`、`WindowResolution`、`known_window`、`resolve_context_window`、`CompressionPolicy`、`effective_threshold`、`trigger_tokens`、`compression_policy`、`declared_config_paths`

### core — Core orchestration logic.
- core/hooks.py: `HookConfigError`、`trusted_admin_uid`、`HookSpec`、`HookSelection`、`HookBinding`、`HookPlan`、`HookDecision`、`HookRun`、`default_registry_path`、`bin_dir_for`、`load_hook_registry`、`resolve_hook_plan`、`parse_hook_decision`、`digest_value`、`HookRunner`
- core/kernel.py: `TriggerKind`、`IdentityKind`、`KernelRefused`、`PersonaRequired`、`ExecutionSpec`、`ExecutionResult`、`AssembledRound`、`build_skill_loader`、`build_tool_registry`、`validate_spec`、`assemble`、`write_output`、`result_preview`、`format_run_trace`、`status_for_exception`、`run_execution`
- core/llm.py: `LLMError`、`LLM`
- core/loop.py: `build_registry`、`resolve_allowed_tools`、`ToolVisibility`、`resolve_tool_visibility`、`visible_tool_names`、`resolve_max_turns`、`resolve_length_continuation_max`、`resolve_closeout_turns`、`resolve_tool_result_max_chars`、`resolve_max_parallel_tool_calls`、`cap_tool_result_content`、`set_locale`、`reminder_text`、`length_continuation_text`、`steer_channel_note`、`format_steer`、`is_steer_marker_text`、`last_interrupt_reason`、`stop_reason_for_exit_reason`、`malformed_text_only_kind`、`NormalizedContent`、`normalize_assistant_content`、`wrapper_event_counts`、`reset_wrapper_event_counts`、`wrapper_event_meta`、`record_wrapper_event`、`malformed_text_retry_text`、`current_outcome`、`reset_current_outcome`、`last_exit_reason`、`RunOutcome`、`tool_summary_text`、`ContextBudgetCheck`、`RunContextBudget`、`check_context_budget`、`resolve_run_context_budget`、`context_overflow_text`、`context_budget_unresolved_text`、`empty_reply_text`、`closeout_nudge_text`、`abnormal_exit_envelope`、`empty_response_explanation`、`set_progress_hook`、`sweep_background_notifications`、`agent_loop_outcome`、`agent_loop`、`agent_loop_with_audit`
- core/tool_loop_guard.py: `ToolLoopLimits`、`limits_from_config`、`canonical_args`、`ToolLoopVerdict`、`ToolLoopGuard`
- core/tool_scheduler.py: `ToolCallGroup`、`plan_tool_groups`、`ToolCallSequencer`、`RegistryOrderFence`

### cron — Cron module — scheduled job system and synchronous delegation.
- cron/agent_run_link.py: `is_stale_attempt`、`FlowUnavailableError`、`FlowLockedError`、`create_run`、`claim_run`、`heartbeat`、`finish_run`、`cancel_run`、`reconcile_run`
- cron/cross_owner.py: `is_valid_owner`、`CrossOwnerApprovalError`、`approval_target`、`verify_approval`、`is_consumed`、`consume_approval`
- cron/delegate.py: `DelegationError`、`DelegationTimeout`、`DelegationBlocked`、`DelegateResult`、`delegate_task`
- cron/delivery.py: `is_abnormal`、`owner_home_target`、`validate_delivery_target`、`resolve_delivery_target`、`record_wake`、`list_wakes`、`wake_count_last_hour`、`claim_wake`、`CronWakePoller`、`failure_history`、`build_escalation_message`、`deliver_result`、`escalate`、`build_suspend_notice`、`notify_suspended`、`notify_suspended_now`、`build_exhausting_notice`、`notify_exhausting`、`notify_exhausting_now`、`build_exhausted_notice`、`notify_exhausted`、`notify_exhausted_now`、`build_expired_notice`、`notify_expired`、`notify_expired_now`
- cron/executor.py: `OwnerNotFound`、`OwnerEnvironment`、`load_profile_env`、`load_owner_environment`、`owner_env_scope`、`noninteractive_execution_scope`、`handoff_dir`、`write_handoff`、`read_handoff`、`build_agent_prompt`、`default_agent_runner`、`execute_declared`
- cron/issue_carrier.py: `StoryUnavailable`、`StoryBinding`、`validate_story_declaration`、`window_key`、`binding_key`、`run_task_prefix`、`trigger_kind_of_title`、`resolve_story`、`issue_exists`、`is_recurring_story`、`create_carrier_story`、`build_story_context`、`recent_failures`、`write_back`、`round_records`、`summarize_result`、`artifacts_of`、`bindings_json`
- cron/limits.py: `review_date`、`runs_remaining`、`estimated_exhaustion_at`、`limit_view`、`review_due`、`get_grant`、`get_grant_by_request`、`list_grants`、`claim_request`、`finalize_request`、`apply_grant`、`revoke_grant`
- cron/orchestration.py: `StepFailed`、`parse_steps`、`validate_steps`、`build_step_body`、`run_steps`
- cron/read_view.py: `project_run_record`、`project_run_records`、`list_run_view`、`latest_run_view`
- cron/scheduler.py: `lease_name_for`、`validate_schedule`、`compute_next_run`、`CronLease`、`get_job`、`list_jobs`、`create_job`、`update_job`、`set_job_status`、`remove_job`、`run_trigger_source`、`result_preview`、`format_run_trace`、`CronScheduler`、`start_cron_scheduler`
- cron/storage.py: `CronError`、`normalize_trigger_kind`、`ensure_schema`、`record_job_audit`、`audit_trail`、`get_story_binding`、`put_story_binding`、`touch_story_binding`、`list_story_bindings`、`open_run_log`、`list_run_records`、`latest_run_records`
- cron/time_bounds.py: `UntilError`、`normalize_until`、`ensure_future`、`is_expired`

### deploy — 部署供给 · Deployment provisioning.
- deploy/agent_provisioning.py: `AgentProvisioningError`、`validate_suffix`、`read_handle_suffix`、`ensure_handle_suffix`、`build_parser`、`main`
- deploy/enable_preflight.py: `Check`、`check_model_key`、`check_feishu_credentials`、`check_interpreter`、`run_preflight`、`build_parser`、`main`
- deploy/env_skeleton.py: `KeySpec`、`expected`、`env_path`、`sibling_path`、`inspect`、`plan`、`repair`、`FileScan`、`scan`、`report`、`build_parser`、`main`
- deploy/extensions.py: `ExtensionError`、`ExtensionUsageError`、`ExtensionConflictError`、`extensions_dir`、`extension_dir`、`manifest_path`、`auto_env_value`、`detect_kind`、`read_contract`、`tree_digest`、`ExtensionEntry`、`read_manifest`、`write_manifest`、`install`、`list_extensions`、`remove`、`build_parser`、`main`
- deploy/profile_role.py: `ProfileRoleError`、`read_top_level_role`、`ensure_top_level_role`、`build_parser`、`main`
- deploy/service_unit.py: `UnitConfigError`、`resolve_unit_candidates`、`resolve_unit_name`、`read_profile_display_name`、`check_unit_name`、`UnitParams`、`render`、`validate_for_install`、`install_unit`、`systemctl_user_available`、`daemon_reload`、`enable_unit`、`unit_dropin_paths`、`effective_exec_start_post`、`notify_interpreter`、`check_notify_interpreter`、`UnitAudit`、`declared_profile_in`、`unit_kind`、`units_by_declared_profile`、`audit_installed_units`、`ApiUnitParams`、`assert_paths_derived_from_params`、`render_api`、`validate_api_params`、`install_api_unit`、`system_daemon_reload`、`api_check`、`api_params_from_args`、`write_completion_marker`、`finalize`、`git_field`、`build_parser`、`describe_extension_env`、`params_from_args`、`main`

### flow — Flow Engine — Story/Phase/Task 数据库 + 进度报告工具.
- flow/_schema_cache.py: `schema_fingerprint`、`table_names`、`has_table`、`table_columns`、`cached_value`、`clear_cache`、`cache_stats`
- flow/_sqlite_guard.py: `flow_db_path`、`connect_existing`、`has_table`、`table_columns`、`now_ms`、`dumps`、`loads`、`close_quietly`
- flow/agent_branch_acceptance.py: `AcceptanceError`、`resolve_branch`、`producer_run_ids`、`list_acceptance_tasks`、`create_acceptance_task`、`record_review`、`request_rework`
- flow/agent_branch_discard.py: `DiscardError`、`grant_allows_discard`、`authorize_discard`、`discard_branch`
- flow/agent_branch_env.py: `EnvError`、`EnvRecipe`、`default_recipes_path`、`parse_recipe`、`load_recipe_catalog`、`resolve_recipe`、`branch_recipe`、`build_child_env`、`env_presence`、`StepRun`、`run_step`、`run_recipe_steps`、`steps_summary`、`canonical_json`、`collect_lockfiles`、`detect_runtimes`、`compute_fingerprint`、`fingerprint_digest`、`fingerprint_matches`、`find_visible_branch`、`verify_branch_env`、`cleanup_branch_env`、`grant_allows_rebaseline`、`parent_run_ids`、`authorize_rebaseline`、`RebaselinePlan`、`compute_rebaseline_plan`、`apply_rebaseline_plan`、`rebaseline_branch_env`、`ensure_claimable`
- flow/agent_branch_intervention.py: `BranchInterventionError`、`resolve_branch`、`resolve_operable_run`、`pause_branch`、`resume_branch`、`cancel_branch`
- flow/agent_branch_lifecycle.py: `BranchError`、`create_branch`
- flow/agent_branch_merge.py: `MergeError`、`grant_allows_merge`、`authorize_merge`、`project_rebase_revalidation`、`resolve_target_ref`、`merge_branch`
- flow/agent_branch_store.py: `StoreError`、`VersionConflict`、`NotFound`、`new_branch_id`、`new_run_id`、`new_attempt_id`、`new_checkpoint_id`、`new_effect_id`、`new_event_id`、`new_merge_id`、`new_wake_id`、`new_message_id`、`new_acceptance_id`、`branch_to_dict`、`run_to_dict`、`attempt_to_dict`、`checkpoint_to_dict`、`effect_to_dict`、`event_to_dict`、`wake_to_dict`、`message_to_dict`、`merge_to_dict`、`handoff_to_dict`、`acceptance_to_dict`、`branch_visibility_clause`、`create_branch`、`get_branch`、`get_visible_branch`、`list_branches`、`update_branch`、`create_run`、`get_run`、`list_runs`、`update_run`、`create_attempt`、`list_attempts`、`get_attempt`、`get_active_attempt`、`update_attempt`、`create_checkpoint`、`get_checkpoint`、`list_checkpoints`、`get_checkpoint_by_idempotency_key`、`mark_checkpoint_verified`、`mark_checkpoint_invalid`、`record_effect_intent`、`resolve_effect`、`list_effects`、`get_effect`、`has_unknown_effect`、`append_event`、`list_events`、`submit_handoff`、`get_handoff`、`list_handoffs`、`list_acceptances`、`get_acceptance`、`create_acceptance`、`decide_acceptance`、`update_handoff_state`、`record_merge`、`list_merges`、`find_merge_by_request_id`、`insert_wake`、`list_wake_inbox`、`count_pending_wake`、`mark_wake_consumed`、`ack_wake_inbox`、`insert_message`、`get_message`、`get_message_by_request_id`、`list_messages`、`count_messages_by_status`、`mark_messages_delivered`、`ack_messages`
- flow/agent_branch_workspace.py: `WorkspaceError`、`normalize_file_scope`、`paths_overlap`、`file_scopes_overlap`、`branch_occupies_scope`、`run_occupies_write_scope`、`active_scope_branches`、`find_scope_conflicts`、`probe_worktree`、`resolve_project_repo`、`git_repo_root`、`resolve_base_commit`、`create_snapshot_commit`、`current_head`、`default_workspace_root`、`worktree_branch_name`、`worktree_path_for`、`remove_worktree`、`create_worktree`
- flow/agent_run_context.py: `ContextError`、`canonical_json`、`compute_digest`、`normalize_ref_digest`、`detect_secret_pattern`、`normalize_ref`、`build_manifest`、`verify_manifest`、`require_valid_manifest`、`verify_run_manifest`、`ContextResolution`、`resolve_context`
- flow/agent_run_handoff.py: `HandoffError`、`canonical_json`、`compute_manifest_digest`、`normalize_patch_digest`、`validate_manifest`、`compute_patch_digest`、`submit_handoff`、`handoff_view`
- flow/agent_run_lifecycle.py: `LifecycleError`、`require_provider`、`require_live_attempt`、`create_run`、`active_child_count`、`create_subagent_run`、`record_run_prompt`、`read_run_prompt`、`record_run_result`、`read_run_result`、`record_run_branch_outcome`、`read_run_branch_outcome`、`preview_run`、`preview_context`、`attach_context`、`claim_run`、`heartbeat_run`、`finish_attempt`、`cancel_run`、`cron_owner_uid`、`cron_request_id`、`create_cron_run`、`claim_cron_run`、`heartbeat_cron_run`、`finish_cron_run`、`cancel_cron_run`、`reconcile_cron_run`、`has_unknown_effect`、`create_checkpoint`、`verify_checkpoint`、`invalidate_checkpoint`、`record_effect_intent`、`resolve_effect`、`reconcile_effect`、`pause_run`、`resume_run`、`record_progress`
- flow/agent_run_messages.py: `MessageError`、`require_visible_run`、`create_message`、`list_messages`、`deliver_pending`、`ack_messages`
- flow/agent_run_routes.py: `RouteError`、`RouteDef`、`RouteCatalog`、`route_authorized`、`load_profile_routes`、`load_route_catalog`、`builtin_catalog`、`normalize_overrides`、`RouteResolution`、`resolve_route`、`verify_snapshot`
- flow/agent_wake_inbox.py: `is_wake_state`、`sanitize_payload`、`visible_run`、`deliver_for_run`、`backfill_for_parent`、`inbox`、`ack`、`mark_consumed`
- flow/authz.py: `AuthzError`、`Decision`、`role_of`、`has_role`、`may`、`own_condition`、`may_own`、`owner_uid_of`、`is_sub_agent`、`owns_agent`、`role_exceeds_owner`、`acceptance_independence`、`permitted_actions_for_role`、`list_members`、`revoke_member`、`bootstrap_members`、`bootstrap_owner`、`grant`、`propose_grant`、`approve_grant`、`repair_owner`
- flow/automation_actions.py: `ParamSpec`、`ActionSpec`、`get_action_spec`、`action_specs`、`validate_action`、`validate_actions`、`referenced_status_keys`、`referenced_role_keys`
- flow/automation_condition.py: `ConditionContext`、`validate_path`、`role_key_of_path`、`custom_field_ref_of_path`、`custom_field_key_of_path`、`validate_condition`、`custom_field_value_type`、`validate_custom_field_literal`、`evaluate`、`evaluate_with_reason`、`condition_leaves`、`condition_paths`
- flow/automation_config.py: `list_rules`、`read_rule_row`、`get_rule`、`event_catalog`
- flow/automation_context.py: `EventContext`、`read_issue_row`、`read_task_row`、`issue_projection`、`task_projection`、`project_projection`、`resolve_resource`、`build_event_context`
- flow/automation_doctor.py: `tick_stale_ms`、`automation_config_view`、`automation_inventory`
- flow/automation_errors.py: `AutomationRuleError`、`dumps_canonical`、`loads_json`、`is_scalar`、`scalar_of`
- flow/automation_events.py: `PayloadField`、`EventType`、`list_event_types`、`get_event_type`、`is_registered`、`catalog`、`matching_event_types`、`normalize_event`、`is_automation_actor`、`payload_field_names`、`actions_matching`
- flow/automation_exec.py: `ActionError`、`ActionContext`、`register_action`、`handler_for`、`registered_actions`、`resolve_transition_edge`、`execute_action`、`plan_action`
- flow/automation_principal.py: `AutomationGrant`、`is_automation_uid`、`rule_id_of`、`principal_uid`、`credential_for`、`is_automation_credential`、`verify`、`denial_details`
- flow/automation_refs.py: `ReferenceChecker`、`ProjectReferenceChecker`、`referenced_status_keys`、`referenced_role_keys`、`referenced_custom_field_keys`、`referenced_custom_field_refs`、`FieldReferenceScanError`、`find_field_rule_references`、`action_entity_type`、`validate_references`、`find_rule_ids_referencing`、`reference_conflict_error`
- flow/automation_rules.py: `new_rule_id`、`new_run_id`、`is_rule_id`、`is_run_id`、`validate_trigger`、`ValidatedRule`、`validate_rule_input`、`merge_rule_patch`、`is_enable_transition`、`rule_from_row`、`dumps_trigger`、`dumps_condition`、`dumps_actions`、`dumps_rule_components`、`loads_trigger`、`loads_condition`、`loads_actions`、`activate_cursor`
- flow/automation_runner.py: `RunnerSettings`、`default_owner`、`acquire_lease`、`release_lease`、`lease_holder`、`read_cursor`、`ensure_cursor`、`runner_state`、`fetch_events_after`、`fetch_event_by_id`、`trigger_matches`、`AutomationRunner`、`runner_settings_from_config`、`start_automation_runner`、`dry_run_rule`
- flow/avatar.py: `AvatarIncarnation`、`avatar_name`、`is_avatar_name`、`host_of`、`number_of`、`display_name`、`allocate`、`release`、`release_session`、`get`、`lookup`、`list_incarnations`、`AvatarLimits`、`load_limits`、`load_enabled`、`QuotaDecision`、`count_active`、`count_suspended`、`quota_snapshot`、`acquire`、`suspend`、`resume`、`set_locale`
- flow/avatar_handoff.py: `enabled`、`ensure_schema`、`derive_todo`、`build_summary`、`record_handoff`、`record_from_delivery`、`record_recovery`、`set_verdict`、`list_handoffs`、`lookup_by_scene`、`pending_count`、`claim_handoff`、`anchor_of`、`continuation_target`、`build_continuation`、`HandoffInboxPoller`、`wait_for_idle`
- flow/avatar_lifecycle.py: `is_managed_channel`、`StartOutcome`、`clear_toggle_freeze`、`read_toggle`、`session_enabled`、`open_incarnations`、`waiting_entry`、`has_pending_approval`、`on_session_start`、`on_session_end`、`on_session_failed`、`reclaim_orphans`
- flow/avatar_queue.py: `QueuedAvatar`、`PromotionResult`、`EndOutcome`、`enqueue`、`enqueue_deferred`、`get`、`list_entries`、`pending`、`count_waiting`、`head`、`promote_next`、`cancel`、`end_incarnation`、`set_locale`
- flow/avatar_wake.py: `new_scene_id`、`WakeResult`、`wake`、`deliver`
- flow/avatar_wake_tree.py: `WakeTreeLimits`、`load_wake_tree_limits`、`effective_wake_tree_limits`、`WakeTreeMetrics`、`WakeTreePosition`、`WakeRefusal`、`ensure_schema`、`tree_metrics`、`admit`、`record_position`、`list_tree`、`wake_chain`、`list_refusals`
- flow/business_line.py: `BusinessLineError`、`BusinessLine`、`default_definitions_dir`、`definition_dirs`、`definition_layers`、`DefinitionSource`、`trace_definition_override`、`load_layered`、`load_all`、`definition_sources`、`load_definition`、`definitions_fingerprint`、`definition_digest`、`validate_reference_closure`、`Assembly`、`resolve`、`Candidate`、`BusinessLineHit`、`match_candidates`、`build_hit`
- flow/business_line_events.py: `hit_keys`、`Retention`、`default_events_path`、`BusinessLineEventLog`、`ts_epoch`、`default_log`、`record_hit`
- flow/business_line_store.py: `BusinessLineRecord`、`upsert`、`register`、`register_all`、`get`、`list_all`、`delete`、`Diagnosis`、`diagnose`、`report`、`main`
- flow/claim_identity.py: `ClaimIdentityError`、`normalize_claim_identity`、`claim_identity_of`、`project_claim_identity`
- flow/claim_lease_expiry.py: `ClaimLeaseExpiryError`、`normalize_claim_lease_expiry`、`claim_lease_expiry_of`、`project_claim_lease_expiry`、`is_lazy`、`project_lease_expires_implicitly`、`issue_lease_expires_implicitly`、`task_lease_expires_implicitly`、`lazy_task_ids`、`active_claim_where`、`effective_claim_state`
- flow/commands.py: `http_status_for`、`CommandResult`、`create_issue`、`update_project`、`update_task_settings`、`set_project_display_name`、`create_version`、`update_version`、`start_version`、`archive_version`、`release_version`、`set_target_version`、`clear_target_version`、`create_sprint`、`update_sprint`、`start_sprint`、`close_sprint`、`set_issue_sprint`、`clear_issue_sprint`、`batch_delete_issues`、`delete_project`、`create_subscription`、`update_subscription`、`pause_subscription`、`resume_subscription`、`reset_subscription_cursor`、`delete_subscription`、`put_project_member`、`delete_project_member`、`dispatch`、`assign_issue`、`update_issue`、`update_task_title`、`update_phase_title`、`update_issue_gate_policy`、`reassign`、`decline`、`append_task`、`move_task`、`cancel_task`、`refuse_task`、`rekey_task`、`backfill_task_keys`、`record_task_resolved`、`complete_task`、`claim`、`start_run`、`takeover_silence_ms`、`heartbeat`、`block_run`、`request_stop`、`confirm_stop`、`submit_delivery`、`create_acceptance`、`record_verdict`、`record_gate_decision`、`accept`、`start`、`complete`、`verify`、`correct_issue_status`、`gate_decision`、`record_late_gate_verdict`、`archive`、`release_claim`、`revoke_claims`、`bind_flow`、`supersede_binding`、`transition_issue`、`create_agent_run`、`create_agent_branch`、`verify_agent_branch_env`、`cleanup_agent_branch_env`、`rebaseline_agent_branch_env`、`preview_agent_run`、`preview_agent_run_context`、`attach_agent_run_context`、`claim_agent_run`、`heartbeat_agent_run`、`finish_agent_run`、`cancel_agent_run`、`create_agent_checkpoint`、`verify_agent_checkpoint`、`invalidate_agent_checkpoint`、`record_agent_effect`、`resolve_agent_effect`、`reconcile_agent_effect`、`pause_agent_run`、`resume_agent_run`、`record_agent_progress`、`ack_agent_wake_inbox`、`create_agent_message`、`ack_agent_messages`、`submit_agent_handoff`、`create_agent_branch_acceptance`、`review_agent_branch`、`rework_agent_branch`、`merge_agent_branch`、`discard_agent_branch`、`send_agent_branch_message`、`pause_agent_branch`、`resume_agent_branch`、`cancel_agent_branch`、`request_story_switch`、`decide_story_switch`、`create_workflow_status`、`update_workflow_status`、`delete_workflow_status`、`create_workflow_role`、`update_workflow_role`、`delete_workflow_role`、`create_workflow_policy`、`clone_workflow_policy`、`rebind_issue_policies`、`update_workflow_policy`、`set_workflow_role_preset`、`set_project_workflow_binding`、`set_project_role_selection`、`normal_transition`、`create_automation_rule`、`update_automation_rule`、`delete_automation_rule`、`create_custom_field`、`update_custom_field`、`archive_custom_field`、`set_project_field_selection`、`set_custom_field_values`、`clear_custom_field_value`、`set_issue_custom_field`、`set_task_custom_field`、`require_workflow_manage`、`set_identity_attributes`、`emit_identity_link_event`、`set_identity_app_scopes`
- flow/completion.py: `CompletionError`、`GateTokenConsumeError`、`resolve_issue`
- flow/credentials.py: `CredentialRecord`、`hash_api_key`、`connect_for_write`、`ensure_schema`、`mint_key`、`mint_enrollment_key`、`revoke_enrollment_keys`、`consume_enrollment_key`、`revoke_key`、`read_credential`、`rotate_key`、`owner_uid_for`、`list_keys`、`mint_for_portal`、`build_parser`、`main`
- flow/custom_fields.py: `CustomFieldError`、`CustomFieldLegacyConflict`、`resolve_enum_options`、`enum_options_by_label`、`legacy_enum_json_to_options`、`validate_and_encode`、`decode`、`canonical_filter_value`、`validate_source`、`is_valid_field_key`、`validate_definition_invariants`、`new_field_id`、`new_option_id`、`build_enum_options`、`definition_view`、`definition_snapshot`
- flow/db.py: `Issue`、`FlowPhase`、`FlowTask`、`ProgressReport`、`StoryApproval`、`incarnation_ref`、`normalize_creator`、`is_incarnation_creator`、`auto_archive_reason`、`auto_archive_delivered_story`、`table_columns`、`missing_runtime_schema`、`ensure_task_key_rekey_schema`、`ensure_schema`、`FlowBindingError`、`ResolutionBlocked`、`FlowBindingMigrationConflict`、`migrate_flow_binding_roles`、`truncate_title`、`create_issue`、`set_story_owner`、`set_story_flow`、`set_issue_business_line`、`record_flow_binding`、`list_flow_bindings`、`get_primary_flow`、`require_primary_flow`、`supersede_flow_binding`、`record_story_trigger`、`find_issue_by_trigger`、`list_issues`、`resolve_issue_ref`、`issue_ref_missing_detail`、`get_issue`、`get_issue_opt`、`update_story_status`、`archive_story`、`forget_story_anchors`、`reopen_story`、`reopen_story_detail`、`create_phase`、`get_phase`、`get_story_phases`、`create_task`、`ensure_task_key_columns`、`get_task`、`update_task_status`、`get_phase_tasks`、`check_phase_done`、`check_phase_has_progress_logs`、`check_story_complete`、`refresh_phase_statuses`、`refresh_phase_statuses_on`、`record_phase_edge`、`get_phase_edges`、`apply_phase_rework`、`write_progress_log`、`recent_progress_logs`、`current_phase`、`StoryDeleteRefused`、`story_has_delivery`、`delete_issue`、`create_approval`、`get_approval`、`update_approval_status`、`record_gate_decision`、`list_gate_decisions`、`get_gate_summary`、`get_resolution_projection`
- flow/delivery.py: `normalize_status`、`Delivery`、`DeliveryOutcome`、`owner_target`、`resolve_targets`、`delivery_dedup_key`、`find_delivery`、`list_deliveries`、`find_delivery_safe`、`record_delivery_safe`、`delivery_title`、`delivery_body`、`deliver`、`story_delivery`、`flow_pending_delivery`、`make_deliverer`
- flow/events.py: `DomainEvent`、`append`、`list_after`、`list_member_events`、`parse_action_patterns`、`list_for_project`、`list_for_resources`、`latest_id`
- flow/field_query.py: `FieldQueryError`、`FieldCondition`、`FieldSort`、`FieldQueryPlan`、`parse_filters`、`parse_sort`、`parse_sort_param`、`filter_fingerprint`、`build_plan`、`sort_keyset_sql`、`sort_key_of_row`
- flow/field_selection.py: `tables_present`、`read_selection`、`field_def_rows`、`field_def_by_id`、`active_field_by_key`、`selected_field_ids`、`field_enabled`、`selection_revision`、`enabled_field_rows`、`reference_reason`、`unavailable_references`、`fields_in_use`、`all_mode_projects`、`selected_projects`、`values_count`、`automation_references`、`project_view`、`definitions_list`、`usage_view`
- flow/field_values.py: `tables_present`、`editable_roles`、`can_edit`、`field_visible`、`source_for_subject`、`field_def_for_key`、`usable_field`、`visible_value_fields`、`value_rows_for_entities`、`value_rows_for_entity`、`value_map_for_entities`、`value_map_for_entity`、`values_with_revision`、`read_values`、`history`、`missing_required`、`write_values`、`clear_value`、`history_events`
- flow/flute_identity.py: `FluteAccount`、`lookup`、`FluteRejected`、`require_usable`、`sync_bindings`
- flow/gate.py: `Blocker`、`GateResult`、`GateBlocked`、`policy_enabled`、`story_project_id`、`release_gate`、`override_gate`、`policy_snapshot`、`GatePolicyError`、`PolicyRow`、`PolicyChange`、`normalize_project_id`、`project_label`、`list_policies`、`policy_view`、`resolve_project_id`、`set_policy`
- flow/gate_results.py: `GateDecisionError`、`has_gate_table`、`get_binding`、`list_decisions`、`latest_decisions`、`latest_decision`、`record_decision`、`required_gates`、`pending_tasks`、`refused_tasks`、`cancelled_tasks`、`all_tasks_cancelled`、`require_resolution_ready`、`resolution_projection`
- flow/grant_ceiling.py: `GrantExceedsOwner`、`shared_projects`、`owner_role_rank`、`owner_can_grant_in_project`、`first_scope_above_owner`、`may_grant`、`enforce_owner_ceiling`
- flow/grant_policy.py: `parse_acting_as`、`acting_as_agent_header_value`、`normalize_acting_as`、`scope_for_action`、`min_role_for_scope`、`lookup_dimension`、`implied_probes`、`has_scope`、`has_action_grant`、`owner_delegation_covers`、`role_meets_action`、`required_scopes_for_role`、`grants_set_command`、`RoleScopeHint`、`role_scope_hint`、`missing_scopes_for_role`
- flow/human_archive.py: `HumanArchiveResult`、`archive_as_human`
- flow/idempotency.py: `IdempotencyOutcome`、`hash_body`、`begin`、`finish`、`lookup`、`purge_expired`
- flow/identity_attributes.py: `AttributeChange`、`AttributeWriteError`、`parse_scopes`、`scope_source`、`app_scopes`、`is_identity_owner`、`derive_write_source`、`last_seen_visible`、`visible_identity_fields`、`read_attributes`、`attribute_value_maps`、`resolve_attribute_field`、`write_attributes`
- flow/issue_gates.py: `IssueGateError`、`normalize_policy`、`normalize_project_switch`、`policy_column`、`slot_column`、`policy_of`、`decider_of`、`decider_role_key`、`normalize_decider_mode`、`decider_modes_for_row`、`effective_decider`、`snapshot_ref_of`、`project_switch_on`、`project_switch_of`、`configured_required`、`effective_gate`、`gate_plan`、`require_deciders`、`authorize_decider`、`serialize_evidence`、`reject_reserved_evidence_key`、`require_evidence`、`attach_late_marker`、`normalize_verdict_origin`、`append_result`、`late_previous_decision_of`、`results_for`、`current_decision`、`extract_pr_refs`、`record_skips`、`gate_projection`、`batch_gate_projections`
- flow/issue_owner.py: `owner_model_enabled`、`creation_guard_enabled`、`human_only_transfer_enabled`、`Actor`、`current_actor`、`is_host_form`、`normalize_owner`、`derive_owner_from_creator`、`Decision`、`events`、`owner_of`、`claim_owner`、`record_creation`、`may_create_story`、`may_dispatch`、`awaiting_closure`、`mark_awaiting_closure`、`expire_awaiting_closure`、`may_transfer`、`transfer_owner`、`uniqueness_report`、`refusal_payload`、`status`
- flow/issues.py: `ProjectKeyMissing`、`normalize_type`、`ensure_project_key`、`next_issue_number`、`assign_issue_key`
- flow/lifecycle_actions.py: `LifecycleError`、`is_human_uid`、`effective_completion_policy`、`confirmation_responsibility`、`start_issue`、`confirm_done`、`reopen_responsibility`、`reopen_resolved`、`gate_decision`、`valid_status_catalog`、`correct_status`、`backfill_gate_verdict`、`current_responsible_from`、`current_responsible`、`current_responsible_for`、`legacy_archived`、`archive_issue`
- flow/lifecycle_policy.py: `resolve_completion_policy`、`is_valid_completion_policy`
- flow/lifecycle_vocabulary.py: `actions_for_status`、`is_known_action`
- flow/owner_claim.py: `OwnerClaimError`、`ClaimResult`、`claim_owner_breakglass`
- flow/pagination.py: `PageError`、`CursorError`、`secret_is_ephemeral`、`encode_cursor`、`decode_cursor`、`clamp_limit`、`reject_offset`、`page`
- flow/phase_approval.py: `PhaseApproval`、`request_phase_approval`、`decide_phase_approval`、`expire_stale_approvals`、`resumable_approvals`、`consume_phase_approval`、`get_phase_approval`、`list_phase_approvals`、`set_locale`
- flow/phase_graph.py: `FlowPhaseGraphError`、`has_edge_table`、`list_edges`、`dependency_map`、`would_create_cycle`、`record_edge`、`record_edges`、`record_task_dependency`、`record_task_dependencies`、`topological_order`、`task_statuses`、`derived_statuses`、`sync_phase_statuses`、`phase_blockers`、`task_blockers`、`unmet_task_dependencies`、`reopen_task`、`reopen_phase`、`apply_rework`
- flow/project_context.py: `suspend_project_scope`、`restore_project_scope`、`project_scope_suspended`、`set_story_id_provider`、`current_story_id`、`resolve_context`、`context_dict`、`Resolution`、`resolve_paths`、`scope_suffix`、`annotate`、`audit_db_path`、`list_scope_events`
- flow/project_store.py: `ProjectStoreError`、`AgentRole`、`ProjectKnowledgeBase`、`normalize_role`、`set_role`、`remove_role`、`list_roles`、`resolve_role`、`set_kb`、`get_kb`
- flow/projects.py: `ProjectError`、`ProjectNotFound`、`StoryNotFound`、`ProjectConflict`、`ProjectKeyInvalid`、`ProjectOwnerUnknown`、`BindingConflict`、`Project`、`ProjectPath`、`StoryProjectBinding`、`StoryProjectContext`、`normalize_path`、`normalize_operating_mode`、`operating_mode_of`、`normalize_workspace_mode`、`workspace_mode_of`、`normalize_rebase_revalidation`、`rebase_revalidation_of`、`display_name_of`、`normalize_project_key`、`create_project`、`ProjectRefResolution`、`resolve_project_ref`、`get_project_opt`、`get_project`、`list_projects`、`update_project`、`get_project_home`、`get_project_manifest_path`、`project_manifest`、`ensure_project_home`、`sync_project_home`、`list_paths`、`add_path`、`remove_path`、`primary_path`、`bind_story`、`unbind_story`、`active_binding`、`list_bindings`、`resolve_story_project`
- flow/role_selection.py: `tables_present`、`role_rows`、`read_selection`、`effective_roles`、`effective_role_keys`、`role_state`、`split_transition_roles`、`unavailable_references`、`issue_roles_in_use`、`project_view`
- flow/schema_inventory.py: `audit_carrier_schema`、`carrier_schema_state`、`carrier_schema_summary`
- flow/sprints.py: `SprintModeError`、`normalize_sprint_mode`、`sprint_mode_of`、`project_sprint_mode`、`empty_counts`、`progress_of`、`sprint_row`、`issue_sprint_projection`、`sprints_for`、`sprint_for`、`counts_for`、`unassigned_count`
- flow/status_policy.py: `PolicyError`、`Transition`、`Policy`、`AccessDecision`、`policy_key_of`、`load_policy`、`load_policy_for_row`、`decider_mode_for_row`、`find_transition`、`require_transition`、`transitions_for_effect`、`transition_by_key`、`explicit_role_assignee`、`role_assignee`、`holds_role`、`set_role`、`sync_created_issue_roles`、`evaluate_transition`、`decide_developer`、`actions_for_policy`、`actions_for_row`
- flow/story_switch.py: `StorySwitchError`、`BindingStore`、`coordination_mode`、`assert_session_level_context`、`evaluate_resolved`、`options_for`、`default_option_for`
- flow/subjects.py: `Credential`、`build_credential`、`derive_agent_credential`、`profile_binding_facts`、`credential_for_profile`、`Account`、`Check`、`Subject`、`AuthzSubject`、`resolve_accounts`、`resolve_account`、`IdentityResolution`、`resolve_identity`、`resolve_member_identity`、`canonical_uid`、`same_human`、`resolve_owner`、`active_claim`、`project_of_story`、`verified_subject`
- flow/subscription_cursor.py: `project_head_at`、`init_cursor`、`reset_cursor_from_reset_event`
- flow/subscriptions.py: `SubscriptionValidationError`、`normalize_event_types`、`normalize_filters`、`dumps_filters`、`loads_filters`、`dumps_event_types`、`loads_event_types`、`pattern_matches`、`matches_filters`、`row_to_subscription`
- flow/summary_mode.py: `enabled`、`narrow_tools_enabled`、`turn_timeout_seconds`、`wake_from_payload`、`mark_wake`、`describe_wake`、`allowed`、`action_allowed`、`summary_turn_allows`、`summary_allowed_tools`、`dispatch_tools`、`execution_tools`、`tool_category`、`allowlist_not_registered`、`target_channel`、`allows_outbound`、`outbound_target_rule`、`dispatch_binding_rule`、`record_refusal`、`refusals`、`clear_refusals`、`lifecycle`、`clear_lifecycle`、`SummaryTurn`、`chat_from_payload`、`human_sender`、`inbound_kind`、`enter_turn`、`active_turn`、`touch`、`mark_reported`、`exit_turn`、`exit_for_story`、`sweep`、`open_turns`、`reset_turns`、`story_is_final`、`dispatch_binding`、`SummaryPolicy`、`set_locale`、`policy_for`、`policy_if_active`、`block_home_reroute`、`reroute_blocked`、`note_reroute_refused`、`on_inbound`、`on_run_finished`
- flow/task_keys.py: `TaskKeyError`、`normalize_task_key_mode`、`task_key_mode_of`、`normalize_task_key_prefix`、`task_key_prefix_of`、`normalize_task_key_padding`、`task_key_padding_of`、`normalize_task_key_batch_segment`、`task_key_batch_segment_of`、`validate_task_key_format_combo`、`normalize_task_required`、`task_required_of`、`format_task_key`、`project_task_settings`、`next_task_number`、`allocate_task_key`、`task_key_of`、`validate_task_key_value`、`find_task_key_conflicts`、`seed_next_value`、`current_next_value`、`raise_next_value_to`、`seed_project_next_value`
- flow/task_lifecycle.py: `TaskLifecycleError`、`normalize_auto_resolve_on_last_task`、`auto_resolve_on_last_task_of`、`project_auto_resolves`、`issue_accepts_appended_task`
- flow/task_roles.py: `TaskRoleError`、`flow_task_role_key`、`resolve_task_role_key`、`preset_assignee`、`resolve_task_assignment`
- flow/templates.py: `clean_phase_title`、`resolve_flow_phase_specs`、`resolve_flow_gates_snapshot`、`resolve_flow_gates`、`resolve_flow_task_role_key`、`resolve_template_gates_at`、`resolve_flow_phases`、`normalize_template_text`、`template_digest`、`resolve_template_snapshot`、`create_phases_for_flow`
- flow/trigger.py: `IssueTrigger`、`IssueTriggerResult`、`match_flows`、`known_flows`、`resolve_flow_candidates`、`bind_flow`、`trigger_dedup_key`、`flute_conv_ref`、`flute_request_dedup_key`、`resolve_creator_incarnation`、`trigger_issue`、`format_flow_pending_question`、`build_request_intake_prompt`
- flow/versions.py: `empty_counts`、`progress_of`、`version_row`、`issue_target_projection`、`target_versions_for`、`target_version_for`、`counts_for`、`unassigned_count`
- flow/workflow_config.py: `ConfigError`、`status_view`、`role_view`、`preset_view`、`transition_view`、`tables_present`、`list_statuses`、`list_roles`、`list_presets`、`policy_view`、`list_policies`、`catalog`、`binding_view`、`list_bindings`、`read_binding`、`binding_priority`、`resolve_binding_row`、`resolve_policy_key`、`binding_drift`、`list_issue_roles`、`role_exists`、`status_exists`、`record_stat`、`role_presets_of`、`policy_role_keys`、`validate_status_key`、`validate_role_key`、`validate_policy_key`、`validate_transition_key`、`validate_label`、`validate_status_category`、`validate_transitions`、`default_gate_deciders`、`validate_gate_deciders`、`gate_deciders_for_row`、`validate_initial_status`、`reachable_statuses`、`policy_status_nodes`、`validate_reachability`、`validate_issue_type`、`validate_business_line_ref`、`issue_workflow_view`、`project_workflow_roles_view`、`effective_roles`、`config_inventory`

### gateway — Gateway — multi-platform message ingress and egress.
- gateway/adapter_base.py: `InboundMessage`、`PlatformUser`、`SendResult`、`PlatformAdapter`、`run_adapter_in_thread`、`has_edit_capability`、`edit_limit_per_message`
- gateway/business_line_injector.py: `render_receipt`、`render_assembly`、`render_candidates`、`InjectionPlan`、`plan_injection`
- gateway/business_line_task.py: `runtime_db_path`、`analysis_watermark_at`、`record_analysis_tick`、`amend_analysis_tick`、`AnalysisDecision`、`count_new_events`、`decide_business_line_analysis`、`AnalysisRun`、`suggestion_item`、`suggestion_items`、`trace_analysis_outcome`、`run_business_line_analysis`
- gateway/card_topic.py: `bind`、`current`、`chat_id`、`bound`、`clear`
- gateway/card_trace.py: `short_hash`、`mask_id`、`mask_target`、`body_digest`、`scrub`、`message_id_of`、`current_agent`、`note`
- gateway/chat_policy.py: `ChatPolicy`、`configure`、`configure_from_profile`、`reset`、`raw_config`、`for_chat`、`describe`
- gateway/cli_adapter.py: `CLIAdapter`
- gateway/commands.py: `group_key`、`Command`、`render_help`
- gateway/core.py: `SessionManager`、`ContextAssembler`、`GatewayCore`、`create_gateway`
- gateway/delivery.py: `detect_markdown`、`resolve_msg_type`、`DeliveryEngine`
- gateway/delivery_channels.py: `is_permission_error`、`parse_target`、`DeliveryTransport`、`FeishuTransport`、`default_transport_factory`、`DeliveryResult`、`ChannelDelivery`
- gateway/error_notice.py: `RunError`、`classify_run_error`、`format_run_error_notice`
- gateway/feishu_adapter.py: `classify_edit_response`、`normalize_chat_type`、`inbound_attachment_dir`、`FeishuAdapter`
- gateway/feishu_card.py: `build_card`、`build_non_self_card`、`build_approval_card`、`build_approval_resolved_card`、`render_rich`、`message_id_of_response`
- gateway/feishu_cot.py: `strip_ansi`、`mask_secrets`、`sanitize_preview`、`looks_failed`、`mode`、`is_cot_mode`、`set_state_path`、`state_path`、`recover_orphans`、`CotSession`、`open_sessions`、`reset`、`tool_start`、`tool_end`、`finish_turn`、`suppress_heartbeat`
- gateway/feishu_identity.py: `FeishuIdentity`、`enabled`、`claims_from_sender_id`、`reset_cache`、`resolve_sender_id`、`resolve_sender`
- gateway/feishu_thread.py: `FeishuThreadError`、`ThreadPermissionError`、`ThreadRateLimitedError`、`ThreadInvalidThreadError`、`ThreadNetworkError`、`ThreadApiError`、`classify_error`、`ThreadMessagePage`、`normalize_thread_message`、`FeishuThreadClient`、`list_thread_messages`
- gateway/flow_enforcer.py: `Action`、`DomainChecklistRule`、`FlowRule`、`FlowMatch`、`sort_rules_by_priority`、`selector_label`、`build_flow_selector_options`、`mask_proper_nouns`、`build_default_rules`、`FlowEnforcer`、`build_flow_instruction`、`build_checklist_instruction`
- gateway/flow_manifest.py: `ToolCallRequirement`、`FlowManifest`、`build_manifest_from_flow`
- gateway/group_admission.py: `BotIdentity`、`MentionFacts`、`AdmissionDecision`、`extract_mention_facts`、`admit_group_event`、`bot_identity_from_env`、`bot_identity_from_config`、`warn_unknown_identity_once`、`resolve_bot_identity`、`reset_identity_cache`
- gateway/group_context.py: `annotate_turn`、`notice_for`、`sync_for_lane`、`last_notices`、`reset`
- gateway/group_topic.py: `note_group_chat`、`is_group_chat`、`known_group_chats`、`current_anchor`、`anchor`、`bind`、`clear`、`topic_id_from_message`、`reset`、`describe`
- gateway/imprint_async.py: `imprint_defaults`、`imprint_config`、`imprint_async_enabled`、`imprint_exit_b_enabled`、`imprint_on_a2a_enabled`、`drain_imprint_jobs`、`pending_imprint_jobs`、`ImprintDispatcher`
- gateway/issue_display.py: `issue_key`、`format_framework_event`
- gateway/knock_poller.py: `KnockPoller`、`run_knock_poller`
- gateway/learning_task.py: `review_watermark_at`、`load_last_review_at`、`record_review_tick`、`amend_review_tick`、`trace_review_outcome`、`seconds_until_due`、`ReviewDecision`、`decide_review`、`should_review_now`、`run_learning_loop`、`review_scopes_for`、`run_review_scope`、`session_count_clause`、`promotion_conclusion_text`、`review_conclusion_items`
- gateway/markdown_compat.py: `MarkdownCompat`
- gateway/non_self_card.py: `enabled`、`topic_reply_enabled`、`queue_reports_enabled`、`queue_max_wait_seconds`、`is_non_self`、`infer_source`、`resolve_source`、`kind_key`、`build_card`
- gateway/outbound_identity.py: `build_identity`、`bind_channel`、`channel`、`bind_host`、`host`、`set_avatar`、`clear`、`current`、`by`、`owner`、`identity`、`stamp`
- gateway/people_lookup.py: `PersonRef`、`resolve_person`、`mask_person_id`、`display_name`、`decided_by_display`、`main`
- gateway/post_loop_guard.py: `ViolationSeverity`、`GuardDecision`、`GuardViolation`、`GuardResult`、`RefState`、`Reference`、`RefVerdict`、`extract_references`、`step_product_objects`、`claims_adjectival_completion`、`ReferenceResolver`、`trail_blob`、`covered_by_trail`、`verify_references`、`PostLoopGuard`、`AuditLogger`、`default_audit_db_path`、`get_audit_logger`
- gateway/project_binding.py: `Binding`、`db_path`、`ensure_schema`、`get_binding`、`resolve`、`bind`、`unbind`、`audit_event`
- gateway/queue_ack.py: `QueueAck`、`note_queued`、`note_started`、`note_finished`、`get_ack`
- gateway/report_card.py: `set_sinks`、`sinks_wired`、`wait_for_turn_end`、`report_title`、`report_body`、`present_report`
- gateway/review_agent.py: `ReviewResult`、`evidence_proposal_mode`、`ReviewAgent`、`create_review_agent`
- gateway/review_insight_inbox.py: `ensure_schema`、`item_fingerprint`、`duplicate_count`、`normalize_items`、`deliver`、`take_pending`、`pending_count`、`lookup`、`prune`
- gateway/router.py: `AgentRouter`
- gateway/run_feishu.py: `GatewayHardTimeout`、`on_card_action`、`on_msg`
- gateway/silent_events.py: `SilentEventData`、`SilentEventProcessor`、`enabled`、`silent_types`、`install`、`describe`
- gateway/status.py: `approval_tools`、`is_persistent_change`、`parse_tool_json`、`callback_notified`、`set_framework_event_sink`、`get_framework_event_sink`、`set_story_card_sink`、`get_story_card_sink`、`set_tool_group_break_sink`、`get_tool_group_break_sink`、`notify_tool_group_break`、`origin_is_agent`、`TurnOrigin`、`note_turn_origin`、`clear_turn_origin`、`current_turn_origin`、`StatusReporter`、`CLIStatusReporter`、`tool_group_edit_interval`、`tool_group_flush_lines`、`FeishuStatusReporter`、`FluteStatusReporter`、`route_tool_lines_to`、`JournaldStatusReporter`、`NullStatusReporter`、`get_reporter`
- gateway/storm_fuse.py: `pair_of`、`pair_key`、`split_pair_key`、`enabled`、`window_seconds`、`max_new_conversations`、`StormDecision`、`set_alert_sink`、`alert_sink`、`build_alert_text`、`count_in_window`、`is_fused`、`open_fuses`、`note_new_conversation`、`release`、`reset_pair`、`status`
- gateway/story_card.py: `operator_label`、`archived_status_label`、`created_form`、`archived_form`、`restored_form`、`phase_advanced_form`、`phase_rejected_form`、`resolved_form`、`completed_form`、`claim`、`reset_dedup`、`release`、`dedup_size`
- gateway/subagent_worker.py: `tool_policy_text`、`allowed_tools`、`build_route_registry`、`build_fresh_context`、`build_run_config`、`SubagentJob`、`RunnerResult`、`RunHooks`、`StepReporter`、`make_worker_id`、`SubagentWorker`、`worker_settings`、`start_subagent_worker`
- gateway/system_message_log.py: `ensure_schema`、`record_outbound`、`lookup`、`ownership_of`、`is_system_message`、`prune`、`count`
- gateway/tool_digest.py: `set_renderer`、`renderer`、`begin`、`clear`、`note`、`records`、`total`、`enabled`、`render`、`apply`
- gateway/tool_use_enforcer.py: `EnforcementMode`、`EnforcerConfig`、`detect_prompt_pack`、`ToolUseEnforcer`
- gateway/tools/project_admin.py: `set_project_admin_context`、`set_project_admin_allowlist`、`reset_project_admin_context`、`bind_project_handler`
- gateway/topic_lanes.py: `TopicLanes`
- gateway/topic_sync.py: `TopicSyncState`、`TopicSyncResult`、`ensure_schema`、`get_state`、`upsert_members`、`load_member_names`、`get_member_name`、`enabled`、`sync_topic`
- gateway/turn_journal.py: `TurnJournal`、`TurnRecorder`、`format_interrupted_notice`
- gateway/wake_subscription_poller.py: `default_wake_db_path`、`resolve_host_uid`、`build_wake_batch`、`render_wake_message`、`WakeSubscriptionPoller`、`run_wake_subscription_poller`

### kanban — Kanban module — task board, dispatcher, worker.
- kanban/data.py: `KanbanTask`、`KanbanComment`、`create_task`、`get_task`、`list_tasks`、`update_task_status`、`add_comment`、`add_parent_link`、`check_and_promote_children`
- kanban/dispatcher.py: `Dispatcher`
- kanban/tools.py: `kanban_show`、`kanban_list`、`kanban_create`、`kanban_complete`、`kanban_block`、`kanban_comment`、`kanban_heartbeat`、`kanban_unblock`、`kanban_link`
- kanban/worker.py: `Worker`、`main`

### knowledge — 项目知识库 · Project knowledge base.
- knowledge/curator.py: `CuratorError`、`CuratorLocked`、`IndexAppendError`、`CuratorReport`、`LintIssue`、`LintReport`、`DeepReport`、`resolve_curator_agent`、`no_curator_notice`、`due_triggers`、`locked`、`run`、`run_lint`、`run_deep`
- knowledge/inbox.py: `InboxError`、`InvalidProposal`、`ProposalNotFound`、`InvalidTransition`、`Proposal`、`SubmitResult`、`InboxScan`、`inbox_dir`、`fingerprint_of`、`load_proposal`、`scan_inbox`、`list_proposals`、`pending_count`、`submit`、`set_status`
- knowledge/scaffold.py: `ScaffoldError`、`KbConfirmationRequired`、`KbScaffoldResult`、`projects_root`、`project_knowledge_dir`、`missing_kb_notice`、`scaffold_project_kb`
- knowledge/search.py: `KnowledgeError`、`ProjectMdTooLarge`、`ProjectDoc`、`resolve_kb_root`、`estimate_tokens`、`load_project_md`、`load_facts`、`search_project`、`project_context`

### learning — 学习闭环 — Agent 自进化。
- learning/business_line_analyzer.py: `analyzer_agent`、`analyzer_enabled`、`analyzer_should_run`、`analyzer_min_samples`、`Evidence`、`Metrics`、`Finding`、`Suggestion`、`alias_clauses`、`Verification`、`verify_versions`、`recommend_track_level`、`AnalysisReport`、`analyze`、`analyze_log`、`format_report`、`default_trail_path`、`WritebackResult`、`read_trail`、`apply_suggestion`
- learning/conflict_detector.py: `Conflict`、`Resolution`、`ConflictDetector`、`ConflictResolver`
- learning/contradiction_detector.py: `Contradiction`、`ContradictionDetector`
- learning/curator_reflector.py: `SessionPattern`、`SkillEvaluation`、`DuplicateGroup`、`ReflectionReport`、`CuratorReflector`、`archive_stale_memories_for_profile`、`archive_stale_memories_cross_profile`、`archive_legacy_unattributed_memories`
- learning/evidence_review.py: `normalize_versions`、`validate_evidence_ref`、`normalize_evidence`、`validate_counterexample`、`normalize_counterexamples`、`normalize_recheck_condition`、`Claim`、`classify_claim_kind`、`split_claims`、`ClaimReview`、`derive_verification`、`review_claim`、`ValueScore`、`evidence_quality_score`、`default_value_dims`、`score_value`、`prefers_deterministic_check`、`resolve_destination`、`build_candidate`、`rank_proposals`、`ReviewResult`、`review`、`Ref`、`memory_ref`、`skill_ref`、`kb_ref`、`task_ref`、`check_ref_for`、`proposal_ref`、`parse_ref`、`validate_ref`、`infer_destination`、`VisibleIndex`、`make_visible_index`、`collect_visible`、`lexical_tokens`、`lexical_similarity`、`Match`、`find_matches`、`choose_canonical`、`redact_for_shared`、`public_evidence_item`、`Comparison`、`compare`、`version_satisfies`、`RecheckDue`、`RecheckOutcome`、`recheck_due`、`evaluate_recheck`、`recheck`
- learning/evidence_signals.py: `normalize_signal_kind`、`normalize_subject_kind`、`evidence_anchor_digest`、`observation_key`、`observation_key_for`、`threshold_for`、`SignalVerdict`、`assess`、`SignalObservation`、`observe_signal`、`outcome_dicts`
- learning/evidence_wiring.py: `EvidenceSettings`、`load_settings`、`evidence_enabled`、`collect_signals`、`suggestion_text`、`run_evidence_step`、`record_review_agent_proposal`
- learning/handoff_candidate_delta.py: `delta_digest`、`enqueue_handoff_delta`、`enqueue_state`、`list_delta_items`、`list_failed_enqueues`
- learning/profile_scope.py: `ProfileScopeError`、`clean_profile_id`、`is_platform_admin`、`record_scope_audit`、`list_scope_audits`、`require_cross_profile_authorization`
- learning/proposal_store.py: `ensure_schema`、`claim_fingerprint_of`、`evidence_digest_of`、`proposal_fingerprint_of`、`record_observation`、`count_observations`、`ProposalResult`、`create_proposal`、`get_proposal`、`list_proposals`、`decide`、`append_event`、`list_events`、`suppression_lookup`、`is_suppressed`、`mark_retrieved`、`mark_applied`、`record_outcome`、`expire_proposal`、`mark_superseded`、`supersede_chain`、`aggregate_metrics`
- learning/skill_autocreator.py: `SkillCandidate`、`TrajectorySession`、`SkillAutoCreator`、`TrajectoryStore`
- learning/skill_candidates.py: `SkillCandidateDraft`、`SkillCandidateRecord`、`SkillPatternExtractor`、`session_digest`、`SkillCandidateQueue`
- learning/skill_promoter.py: `PromotionOutcome`、`PromotionReport`、`SkillPromoter`
- learning/skill_promotion.py: `PromotionError`、`EvidenceItem`、`EvidenceVerdict`、`normalize_evidence`、`validate_promotion_evidence`、`append_event`、`list_events`、`list_promotion_requests`、`get_promotion_request`、`pending_promotions`、`configured_controller_profile`、`configured_min_evidence`、`is_approver`、`PromotionOutcome`、`nominate_promotion`、`decide_promotion`
- learning/skill_revisions.py: `ensure_schema`、`content_digest`、`is_valid_skill_name`、`resolve_profile_skills_dir`、`validate_skill_content`、`atomic_write_text`、`CalibrationResult`、`append_revision`、`record_promotion_attempt`、`pattern_already_generated`、`list_promotion_attempts`、`list_revisions`、`calibrate`、`apply_calibration_decisions`、`rollback`
- learning/team_review.py: `TeamScopeError`、`normalize_review_scope`、`TeamReviewConfig`、`configured_controller_profile`、`team_review_config`、`available_review_scopes`、`record_scope_denied`、`list_team_scope_audits`、`list_team_reviews`、`last_team_review_at`、`should_run_team_review`、`collect_shared_assets`、`run_team_review`

### mcp — 牧羊人内核的 MCP 接入层 · Shepherd kernel MCP surface.
- mcp/client.py: `require_sdk`、`build_stdio_params`、`build_http_client`、`client_callbacks`、`create_client`、`MCPToolResult`、`MCPServerMetadata`、`MCPServerDiscovery`、`MCPDiscoveryResult`、`MCPServerStatus`、`MCPManager`、`get_mcp_manager`、`shutdown_mcp_manager`
- mcp/config.py: `ConfigIssue`、`MCPServerSpec`、`MCPSettings`、`looks_like_credential`、`valid_server_name`、`redact_url`、`check_mcp_config`、`parse_mcp_config`、`resolve_env`、`load_mcp_settings`
- mcp/errors.py: `MCPError`、`MCPConfigError`、`MCPUnavailableError`、`MCPConnectionError`、`MCPOAuthError`、`MCPTimeoutError`、`MCPToolError`、`translate_error`
- mcp/identity.py: `IdentityError`、`Session`、`flute_channel_name`、`resolve_session`
- mcp/kernel.py: `ToolError`、`KernelClient`
- mcp/oauth.py: `MCPOAuthStorage`、`resolve_redirect_uri`、`default_oauth_handlers`、`build_oauth_provider`、`oauth_storage_path`
- mcp/server.py: `handle`、`main`
- mcp/tool_registration.py: `normalize_segment`、`build_tool_name`、`normalize_input_schema`、`is_agent_identity`、`ServerToolFilter`、`has_configured_servers`、`declare_tool_policy`、`format_tool_result`、`MCPSkippedTool`、`MCPRegistrationResult`、`attach_mcp_tools`、`acquire_run_lease`、`release_run_lease`
- mcp/tools.py: `Tool`、`tool_specs`、`call_tool`

### memory — 刻印引擎 — Gate + 容量管理 + 画像 + 三层记忆整理器 + 共享信号层 + 共享记忆作用域.
- memory/capacity.py: `CapacityManager`
- memory/compaction.py: `CompactionResult`、`predicate_root`、`pattern_predicate`、`render_pattern_object`、`compact_patterns`
- memory/curator.py: `CuratorReport`、`MemoryCurator`
- memory/cursor.py: `legacy_cursor_key`、`UnreadCursor`
- memory/gate.py: `parse_keywords_segment`、`GateCandidate`、`GateResult`、`MemoryGate`
- memory/knock.py: `scope_for`、`target_from_scope`、`build_envelope`、`normalize_envelope`、`write_knock`、`list_knocks`、`already_delivered`、`claim_knock`、`release_knock`、`consume_knock`、`reclaim_stale_claims`、`render_knock_message`
- memory/lineage.py: `LineageCascadeResult`、`child_reason_for`、`cascade_from_parent`、`cascade_from_parents`
- memory/prefetch.py: `PrefetchSettings`、`settings_from_config`、`resolve_prefetch_settings`、`build_prefetch_query`、`extract_terms`、`build_prefetch_match`、`SessionDedupe`、`reset_prefetch_state`、`PrefetchHit`、`PrefetchResult`、`render_hit_line`、`render_block`、`build_candidate_sql`、`prefetch_facts`
- memory/prefilter.py: `Rule`、`is_pure_pleasantry`、`PrefilterDecision`、`PrefilterStats`、`ImprintPrefilter`、`skip_lines`
- memory/profile_builder.py: `ProfileTrait`、`CuratorResult`、`ProfileBuilder`、`ProfileCurator`
- memory/shared.py: `DuplicateError`、`InvalidScopeError`、`SharedMemory`、`SharedMemoryManager`
- memory/signal_store.py: `ContextSignal`

### migrations — 数据库迁移 · SQL migration scripts（schema 演进史；载体 memory.db / flow.db）
- （无公开函数/类）

### migrations-runtime — 运行时库迁移 · runtime.db only（载体专属，不参与 memory/flow 基线）
- （无公开函数/类）

### notify — 内核 → 牧笛 通知桥（可选组件）。
- notify/__main__.py: `main`
- notify/bridge.py: `BridgeConfig`、`BridgeReport`、`subscription_msg_id`、`payload_story`、`run_once`、`run_forever`

### perception — Perception layer — shared context perception and capability routing.
- perception/capability_matrix.py: `CapabilityEntry`、`MatchResult`、`CapabilityMatrix`
- perception/lens.py: `PerceptionLens`
- perception/perceiver.py: `SharedContextPerceiver`
- perception/scheduler.py: `PerceptionScheduler`
- perception/signals.py: `PerceptionSignal`、`SharedMemorySignal`、`ProcessStepSignal`、`NewSkillSignal`、`DeliverableSignal`

### plugins — 插件骨架 · Plugin skeleton —— 平台**登记自己**，核心**不认识平台名**。
- plugins/manifest.py: `ManifestError`、`ManifestConfigError`、`ConfigField`、`PluginManifest`、`plugin_dir`、`load_manifest`、`parse_manifest`、`read_platform_config`
- plugins/platforms/flute/adapter.py: `token_cache_path`、`read_cached_token`、`write_cached_token`、`device_id_path`、`sync_cursors_path`、`ensure_device_id`、`read_sync_cursors`、`write_sync_cursors`、`suppress_reply_for`、`note_inbound_receipt`、`sender_uid_of`、`FluteAdapter`、`create_flute_adapter`
- plugins/platforms/flute/transport.py: `FluteTransport`
- plugins/platforms/web/accounts.py: `main`
- plugins/platforms/web/adapter.py: `WebBus`、`WebAdapter`
- plugins/platforms/web/auth.py: `User`、`hash_password`、`check_password`、`AuthStore`、`token_path`、`save_flute_token`、`load_flute_token`、`credential_path`、`load_flute_credential`
- plugins/platforms/web/convapi.py: `list_conversations`、`conversation_messages`、`register`
- plugins/platforms/web/embed.py: `TenantConfig`、`tenants`、`tenant_config`、`agent_allowed`、`frame_ancestors`、`EmbedAuthError`、`EmbedPrincipal`、`sign_token`、`verify_token`、`EmbedIdentityError`、`EmbedEmailVerificationRequired`、`EmbedIdentityConflict`、`identity_db_path`、`channel_for`、`resolve_uid`、`EmbedProvisionError`、`secrets_root`、`credential_path`、`embed_handle`、`load_credential`、`ensure_credential`、`last_read_seq_of`、`unread_of`、`get_page`、`post_session`、`get_messages`、`post_send`、`post_receipt`、`get_approvals`、`post_approval_resolve`、`register`
- plugins/platforms/web/identity_link.py: `feishu_union_id`、`resolve_uid`、`ensure_uid`、`web_binding_uid`
- plugins/platforms/web/im.py: `secrets_dir`、`credential_for`、`flute_call`、`contact_view`、`attachment_view`、`attachments_of`、`parse_meta_attachments`、`message_view`、`pick_conversation`、`agent_visible`、`fetch_contacts`、`get_contacts`、`open_conversation`、`get_messages`、`post_receipt`、`post_message`、`human_size`、`flute_upload`、`post_file`、`get_file`、`post_reaction`、`delete_reaction`、`approval_action_view`、`approval_view`、`list_approvals`、`resolve_approval`、`events`、`stream_events`、`register`
- plugins/platforms/web/runner.py: `build_gateway`、`run`
- plugins/platforms/web/server.py: `create_app`、`main`
- plugins/registry.py: `UnregisteredPlatformError`、`PluginLoadError`、`Capabilities`、`PlatformSpec`、`PlatformEntry`、`register_platform`、`get_platform`、`registered_platforms`、`enabled_platforms`、`platform_of`、`reset_for_tests`

### process — Process Engine — unified orchestration layer.
- process/approval.py: `ApprovalRequest`、`ApprovalManager`
- process/confirmation.py: `confirmation_level_for_track_level`、`track_level_for_skeleton`、`confirmation_level_for_skeleton`、`business_line_confirmation_resolver`
- process/engine.py: `StepResult`、`ProcessResult`、`ProcessEngine`
- process/execution_body.py: `BodySpec`、`BodyError`、`BodyUnknown`、`PersonaUnavailable`、`IdentityUnavailable`、`BodyDisabled`、`BodyConfig`、`body_block`、`independent_body_enabled`、`adopted_by_independent_body`、`resolve_body`、`Persona`、`load_persona`、`BodyIdentity`、`load_identity`、`ensure_slot_schema`、`load_last_slot`、`record_slot`、`load_slots`、`BodyPlan`、`plan_body_run`、`BodyContext`、`session_id_for`、`agent_turn_driver`、`register_driver`、`get_driver`、`startup_lines`、`cycle_lines`、`run_slot`、`run_body_cycle`、`run_body_loop`、`build_parser`、`main`
- process/instantiator.py: `ProcessInstance`、`InstantiationError`、`TemplateInstantiator`
- process/requirement_log.py: `RequirementLog`、`ProcessExecution`、`create_requirement_log`、`get_requirement_log`、`list_requirement_logs`、`update_requirement_status`、`write_process_execution`、`mark_execution_completed`
- process/template.py: `Parameter`、`Checkpoint`、`ProcessStep`、`ExceptionHandler`、`ProcessTemplate`、`TemplateParseError`、`parse_template`、`parse_template_file`、`parse_template_from_skill_md`、`TemplateValidationError`

### profile_cli — Profile CLI — combined profile + curator subcommands.
- profile_cli/curator.py: `register_curator_subparser`、`handle_curator_command`
- profile_cli/derived.py: `DerivedFact`、`derived_facts`、`find_derived`、`derived_under`
- profile_cli/facts.py: `iter_leaves`、`lookup`、`type_name`、`format_value`、`redact_entry`、`KeyFact`、`alias_keys_of`、`build_fact`、`subtree_keys`、`schema_keys_under`、`all_schema_keys`、`default_value`
- profile_cli/get.py: `run`
- profile_cli/operator.py: `Operator`、`Decision`、`is_tty`、`cgroup_text`、`unit_from_cgroup`、`resolve_operator`、`platform_admin_profiles`、`platform_admin_hint`、`judge`、`record_admin_action`
- profile_cli/profile.py: `register_subparser`、`handle_command`
- profile_cli/registry.py: `run`
- profile_cli/restart.py: `run`
- profile_cli/set.py: `Assignment`、`run`
- profile_cli/validate.py: `ProfileResult`、`validate_profile`、`registry_hygiene`、`result_lines`、`hygiene_lines`、`run`
- profile_cli/yaml_edit.py: `EditRefused`、`parse_document`、`render_leaf`、`set_path`、`delete_path`

### providers — Provider package — registry, adapters, dialects, and cache monitoring.
- providers/_registry.py: `Provider`、`ProviderRegistry`
- providers/adapters.py: `AdapterRequest`、`AdapterResponse`、`ProviderAdapter`、`OpenAICompatibleAdapter`、`DeepSeekAdapter`、`OpenAIAdapter`、`AnthropicAdapter`、`GenericAdapter`、`get_adapter`
- providers/cache_monitor.py: `CacheMetrics`、`CacheMonitor`
- providers/endpoint_checks.py: `is_private_host`、`is_azure_host`、`looks_like_azure`、`azure_unsupported_message`、`endpoint_warnings`
- providers/model_catalog.py: `CatalogError`、`ModelEntry`、`ProviderEntry`、`catalog_window`、`family_window`、`CatalogModel`、`CatalogGroup`、`Catalog`、`validate_catalog`、`load_catalog`、`render_lines`、`main`
- providers/provider_dialect.py: `normalise_finish_reason`、`detect_model_family`、`requires_reasoning_history_preserved`、`DialectError`、`ProviderDialect`、`uses_max_completion_tokens`、`resolve_dialect`、`validate_api_style_for_model`、`normalize_base_url`、`infer_api_style`、`resolve_base_url`、`resolve_api_style`

### security — Shepherd Security — approval engine, audit logging, and SelfGuard.
- security/approval.py: `RiskLevel`、`ApprovalMode`、`classify_tool_risk`、`is_workspace_bounded`、`ApprovalEngine`
- security/audit.py: `AuditLogger`、`create_audit_logger`
- security/roles.py: `env_profile_id`、`current_profile_id`、`profile_id_is_explicit`、`read_declared_role_at`、`get_profile_role`、`can_publish_skills`、`get_profile_developer_mode`、`is_admin_role`、`list_admin_profile_ids`
- security/self_guard.py: `SelfIdentity`、`GuardResult`、`classify_code_exec`、`CodeExecEvidence`、`ScopeProbe`、`scope_probe`、`check_command`、`check_path`、`audit_db_path`、`audit_block`、`audit_allow`、`audit_grant_event`、`list_events`、`approval_action_name`、`set_approval_deps`、`set_session`、`session_chat_id`、`session_agent_profile`、`set_session_id`、`session_id`、`suppress_approval_requests`、`restore_approval_requests`、`approval_requests_suppressed`、`request_code_modify_approval`、`format_approval_note`、`prepend_approval_note`、`format_block_message`、`summarize`

### skills — Skills system — load, match, and inject skill content into agent context.
- skills/contract_validator.py: `KnowledgeContract`、`CapabilityContract`、`ProcessContract`、`SkillUsageTracker`、`ValidationIssue`、`ValidationReport`、`ContractValidator`
- skills/discoverer.py: `SkillFormat`、`SourceType`、`DuplicateLevel`、`DiscoverySource`、`SkillCandidate`、`DuplicationReport`、`DiscoveryReport`、`scan_clawhub`、`scan_anthropic_skills`、`scan_local_profiles`、`SkillFormatDetector`、`SkillAdapter`、`SkillDuplicationDetector`、`SkillDiscoverer`、`build_default_sources`、`discover_all`
- skills/flow_scanner.py: `ScannedTrigger`、`ScanIssue`、`FlowScanReport`、`load_proper_nouns`、`TriggerValidator`、`FlowScanner`
- skills/flow_validator.py: `FlowSkillValidator`
- skills/injector.py: `inject_skills`
- skills/loader.py: `validate_skill_conflicts`、`skill_names_by_layer`、`Skill`、`SkillLoader`
- skills/skill_index.py: `build_skill_index`、`write_skill_index`、`load_skill_index`
- skills/usage_tracker.py: `UsageTracker`

### tools — Built-in tools for Shepherd agents.
- tools/_memory_backend.py: `default_backend_getter`
- tools/concurrency.py: `read_file_is_concurrency_safe`、`search_files_is_concurrency_safe`、`list_dir_is_concurrency_safe`、`git_is_concurrency_safe`、`web_search_is_concurrency_safe`、`session_search_is_concurrency_safe`
- tools/cron_tool.py: `set_approval_deps`、`set_cron_remove_context`、`set_locale`、`MaxRunsLimitConfigError`、`max_runs_limit`、`handler`
- tools/db_query.py: `db_name_for_path`、`is_framework_db_location`、`db_map_block`、`validate_sql`、`format_table`、`db_query`
- tools/fact_store.py: `create_fact_store_tool`、`default_backend_getter`
- tools/gen_inventory.py: `InventoryResult`、`collect_modules`、`collect_tools`、`collect_skills`、`collect_migrations`、`generate_inventory`、`build_compact_summary`、`run_cli`、`main`
- tools/git_tool.py: `git`
- tools/issue.py: `normalize_acting_as`、`create_handler`、`list_handler`、`view_handler`、`set_bind_callbacks`、`set_bind_context`、`bind_handler`、`set_locale`、`flow_bind_handler`、`owner_handler`、`assign_handler`、`update_handler`、`handler`、`create_story_tool`
- tools/issue_approval.py: `set_locale`、`handler`
- tools/issue_archive.py: `set_archive_callbacks`、`set_bind_context`、`set_approval_deps`、`set_approval_context`、`set_locale`、`story_age_minutes`、`archive_status_class`、`archive_gate`、`handler`
- tools/issue_delete.py: `set_approval_deps`、`set_delete_context`、`set_locale`、`handler`
- tools/issue_flow.py: `start_handler`、`progress_handler`、`set_approval_deps`、`set_approval_context`、`request_acceptance_card`、`apply_acceptance_decision`、`set_profile`、`set_advance_callbacks`、`set_resolve_callbacks`、`advance_handler`、`complete_handler`、`handler`、`create_story_flow_tool`
- tools/list_dir.py: `list_dir`
- tools/memory.py: `create_memory_tool`
- tools/memory_search.py: `build_fts_match_expression`、`build_search_sql`、`FtsUnavailable`、`format_hits`、`parse_search_args`、`fetch_search_hits`、`create_memory_search_tool`
- tools/patch_tool.py: `patch`
- tools/proc_notify.py: `set_sink`、`get_sink`、`emit`、`HitState`、`Notifier`、`finish_notification`、`get_notifier`、`set_notifier`、`reset_notifier`、`note_hit`、`notify_finish`、`note_trace`
- tools/proc_registry.py: `ProcHandleError`、`HandleExpired`、`UnknownHandle`、`InvalidHandle`、`IdentityMismatch`、`TooManyProcs`、`ProcRecord`、`LogSlice`、`ProcRegistry`、`get_registry`、`set_registry`、`reset_registry`
- tools/project_tool.py: `set_approval_deps`、`set_project_context`、`create_handler`、`list_handler`
- tools/read_file.py: `ReadLimits`
- tools/registry.py: `ToolCallRecord`、`detect_failure_text`、`ToolRegistry`
- tools/remember.py: `create_remember_tool`、`default_backend_getter`
- tools/search_tool.py: `reset_unbound_scope_hints`、`unbound_scope_hint`、`search_files`
- tools/send_message.py: `set_delivery_sink`、`delivery_sink`、`anchor_ttl_seconds`、`note_story_anchor`、`story_anchor`、`forget_story_anchor`、`note_round_inbound`、`end_round`、`round_origin`、`note_round_feishu_outbound`、`round_feishu_outbound_sent`、`round_conversation_for`、`round_conversation`、`active_conversation`、`inbound_type_for`、`clear_pending_query`、`query_awaiting_answer`、`reset_refusal_streaks`
- tools/session_search.py: `reject_sql_text`、`build_query`、`build_sessions_query`、`format_results`、`format_sessions`、`create_session_search_tool`
- tools/skill.py: `skill_handler`、`create_skill_tool`
- tools/skill_manage.py: `create_skill_manage_tool`
- tools/subagent.py: `set_run_context`、`reset_run_context`、`get_run_context`、`handler`
- tools/syntax_check.py: `check_syntax`、`error_fingerprints`
- tools/todo_tool.py: `set_locale`、`TodoStore`、`reset_store`
- tools/tool_limits.py: `env_int`、`terminal_timeout_default`、`terminal_timeout_max`、`proc_hit_cooldown`、`proc_hit_degrade_after`、`proc_watch_max`、`proc_max_concurrent`、`proc_output_limit`、`proc_handle_ttl`、`proc_wait_max`
- tools/tool_policy.py: `canonical_tool`、`declare_alias`、`declare`、`declaration`、`declarations`、`clear_declarations`、`Decision`、`resolve`、`judge`、`decide`、`summary_turn_allows`、`summary_turn_allows_any`、`summary_turn_denies`、`summary_allowed_tools`、`execution_tools`、`tools_with_class`、`dispatch_tools`、`tool_category`、`declared_not_registered`、`declared_actions`、`declared_risk`、`audit_risk`、`approval_required`、`approval_level`、`approval_level_any`、`approval_tools`、`schema_actions`、`declared_risks`、`registration_problem`、`default_hidden`、`validate`、`report_drift`
- tools/write_doc.py: `doc_root`
- tools/write_signal.py: `WriteSignalNotBound`、`set_backend`、`is_bound`、`require_bound`

### workspace — 工作区落点与临时区生命周期 · Workspace landing zones & scratch lifecycle.
- workspace/gate.py: `bounded_report`、`ScratchGateError`、`gate_enabled`、`scratch_owners`、`require_settled`、`hint_text`
- workspace/layout.py: `WorkspaceError`、`workspace_root`、`kind_root`、`knowledge_root`、`inbox_dir`、`attachments_dir`、`scratch_root`、`handoff_root`、`quarantine_root`、`events_path`、`sanitize_segment`、`agent_owner`、`task_owner`、`story_owner`、`owner_dir`、`safe_relpath`、`resolve_under`、`relative_to`、`kind_of`
- workspace/lifecycle.py: `LifecycleError`、`Event`、`SweepReport`、`parse_time`、`sha256_of`、`move_file`、`append_event`、`read_events`、`latest_events`、`entry_state`、`owners_for`、`check`、`write`、`promote`、`discard`、`defer`、`duplicates`、`ttl_settings`、`sweep`
- workspace/tool.py: `set_locale`

## 工具 · Tools（28）

### cron（cron_tool.py）
- 登记 / 管理本智能体自己的周期任务 · Register and manage this agent's own periodic jobs. action: list | show | create | update | enable | disable | remove | renew. 创建周期任务等于获得持续执行权（一次动作会重复发生），因此边界在工具层强制： - 归属 = 调用者自己（

### db_query（db_query.py）
- Use this instead of sqlite3 in terminal. 只读数据库查询 · Read-only SQLite query against whitelisted framework databases (flow/memory/runtime/audit/identity/web; bare names only — never a path; all live unde

### declare_closure（declare_closure.py）
- 声明一条**收尾**（deliver / answer）交给框架在**回合边界写出一次** —— 收尾是**回合级**的：先声明完接着干活也行，多次声明以**最后一次为准**。 · deliver → 交付本次协作的产出（含失败），对话闭合 · answer → 答复对端的一次性咨询（query），对话闭合 🚫 收尾**不能**用 send_message 直发（本地会拒绝）—— 直发的收尾进不了

### fact_store（fact_store.py）
- Fact Store：记忆事实的检索 / 实体探测 / 关系 / 历史 / 反馈 / 关键词入口；写入委托 remember（同一写路径）。 WHEN TO USE: - 按关键词找事实 → action=search（FTS5；scope=own 缺省 | shared 共享长期；tier；source=active | archive） - 只知道实体（人 / 项目 / 系统名）想找它相关的事

### list_dir（list_dir.py）
- Use this instead of ls / ls -la / find in terminal. 列目录 · List what is in a directory (single action, read-only, no approval). Parameter to flag mapping: `show_hidden=true` ↔ `ls -a`; `kind='dirs'` / 

### list_flute_agents（list_flute_agents.py）
- 列出牧笛 Agent 目录 · List Flute agent directory — Query all registered agents in the Flute Post system. Returns agent_id, display_name, framework, and online status for each agent. Use optional `name` para

### memory（memory.py）
- 保存持久记忆。主动判断，不要等被要求。 WHEN TO SAVE: - 用户纠正了你 - 用户分享了偏好/习惯/个人信息 - 你发现了环境事实（OS、工具、路径） - 你学到了新的工作流或API用法 - 用户说'记住' PRIORITY: 用户纠正 > 偏好 > 环境事实 > 流程知识 ACTION: add(新增), update(更新已有), remove(删除)

### memory_search（memory_search.py）
- 按关键词检索记忆（**记忆内容只读** + 使用计量写入）· Read-only memory content search with usage metering.\n\nWHEN TO USE:\n- 注入块末尾出现「另有 N 条未注入 → 用 memory_search(query=…) 检索」时，用关键词把未注入的记忆查回来\n- 需要引用「我之前记过的某条经验」时先查，而不是猜\n- 先

### patch（patch_tool.py）
- Use this instead of sed/awk in terminal. Targeted find-and-replace edits in files. Uses fuzzy matching (4 strategies) so minor whitespace/indentation differences won't break it. 项目上下文 · Project contex

### project_create（project_tool.py）
- 创建「项目」（业务范围的声明）· Create a project (a business-scope declaration).\n🔴 **本工具需人类授权**：调用后通过审批引擎发送飞书授权卡并等待用户确认，未批准（含拒绝 / 超时 / 无审批通道）**不创建任何东西**。\n项目建好后 `story(action='create', project="<name>")` 即可把 Story 

### project_list（project_tool.py）
- 列出全部「项目」及其路径 · List projects and their paths (read-only).\n只读、无需授权 —— 用来确认「有哪些项目 / 项目在哪些路径上」，结果可直接用于 story(action='create', project=...) 与路径类工具的作用域。

### read_file（read_file.py）
- Use this instead of cat/head/tail in terminal. Read the contents of a file in the workspace. Returns the file content as a string, or an error message. 三层访问分层 · Three-tier access: ① ≤100 KB is returne

### remember（remember.py）
- 写一条属于你自己的长期记忆（锁衰减，只你可见），或按 predicate 遗忘。 WHEN TO USE: - 你凭自己的判断得出了可复用的结论 / 教训（action=add） - 你想在往后的回合里把这条经验当作前提（action=add） - 某条经验已经不再成立、要忘掉它（action=forget） NOT FOR： - 用户偏好 / 环境事实 —— 那是会话闸门的活 - 要通知其他 A

### search_files（search_tool.py）
- Use this instead of grep/rg/find in terminal. Use this instead of grep / grep -rn / grep -i / grep -F / grep -C in terminal. 搜索文件内容或文件名 · Search file contents or find files by name. `path` may be a di

### send_message（send_message.py）
- Send a message. Use target='flute:agent_id' for Flute (牧笛) agents, or target='feishu:chat_id' for Feishu chats. For Flute: flute_type=chat (FYI), task (multi-round), query (one-shot ask), feedback (as

### session_search（session_search.py）
- 检索历史会话（只读）· Read-only session history search. WHEN TO USE: - 周期性回看自己最近的会话做归纳（定期巡检） - 需要引用「之前某次对话里说过什么」时先查，而不是猜 - 先列会话再读消息：mode=sessions 看会话摘要，再按 session_id 读该会话的消息 SCOPE（默认最小）: - 缺省只能查**你自己**；profile 

### skill（skill.py）
- 读写技能集 · Read and write the skill set (one tool, five actions). ACTIONS: - view: 加载某个技能的 SKILL.md 全文（按 L3 实例 → L2 共享 → L1 内置 逐层查找）· load one skill's full text - list: 列出技能集（按 L3 实例 → L2 共享 → L1 内置全层发现，

### skill_manage（skill_manage.py）
- 管理技能（持久化的流程知识）。 CREATE WHEN (主动，不要等被要求): - 复杂任务成功（5+工具调用） - 克服了错误/踩了坑 - 用户纠正后找到了正确做法 - 发现了非平凡的工作流 - 同一工具组合在多次会话中出现 UPDATE WHEN: - 技能指南过时或错误 - 使用了技能但发现缺失步骤 SKIP: 简单一次性操作、已覆盖的内容 created_by=agent 表示智能体自主

### story（issue.py）
- 需求工具 · The story tool (one tool, eight actions). ACTIONS: - create: 建 Story / Phase / Task（entity='story'|'phase'|'task'，按层级顺序）—— entity='story' 时 title = 一句话摘要、content = 完整需求、可选 flow 按模板建 Phase、可选 pr

### story_approval（issue_approval.py）
- B 类审批（人类决策）通道 · Class-B approval channel (human decisions).\n用于「能等小时/天级」的放行请求（如 Phase 2 PRD / Phase 3 方案请人类确认）——与「秒级危险动作」的 A 类工具审批（story_delete / cron remove 的 600s 同步挂起）不同。\naction=request: 登记 pendin

### story_archive（issue_archive.py）
- 归档/恢复 Story · Archive or reopen a Story.\n归档（action='archive'）：标记 archived + 解绑会话焦点 + 记录归档时间 —— 话题真正终结时用，done 之后仍可继续对话（补充/复盘），只有归档才结束话题。\n⚠️ 归档闸门：目标未完成（open / assigned / in_progress）或为本会话新建时，归档需人类授权 —

### story_delete（issue_delete.py）
- 删除 Story · Delete Story (requires user approval).\n调用后通过审批引擎发送飞书授权卡并等待用户确认，不直接删除。\nSends a Feishu approval card via the approval engine and waits — does NOT delete directly.

### story_flow（issue_flow.py）
- 推动需求前进 · Drive a Story through its lifecycle (one tool, four actions). ACTIONS: - start: 把 Issue 从 open 推进到 in_progress（不要求主 Flow，只有 Story 所有者可以做）· start working on the Story - progress: 汇报 Task 进度（st

### subagent（subagent.py）
- Delegate a bounded, self-contained task to an isolated subagent. Routes: reviewer (read-only local review), researcher (read-only local/web research), executor (can write files and run commands; workt

### todo（todo_tool.py）
- Manage task list for complex multi-step work. Call with no params to read current list. Writing: todos array to create/update. merge=true updates by id. Status: pending|in_progress|completed|cancelled

### web_search（web_search.py）
- Fetch the content of a web page URL and return it as plain text. HTML pages are stripped of tags for readability. Results are truncated at 50000 characters. Use this to read documentation, API referen

### write_file（write_file.py）
- Use this instead of echo/cat heredoc in terminal. Write content to a file in the workspace. Creates parent directories if needed. Automatically checks syntax for .py/.json/.yaml/.yml/.toml files and r

### write_signal（write_signal.py）
- 向共享层写入一条信号，供其他 Agent 通过共享感知发现。用于 Agent 间协作。

## 技能 · Skills（35）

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

### lark-cli-guide · capability
- Guide for using lark-cli to interact with Feishu/Lark platform APIs, documents, wikis, and messaging. Teaches agents how to create docs, move content to wikis, send messages (text and post format), an

### lark-markdown-format · knowledge
- Feishu/Lark message Markdown rendering compatibility rules. All agents must follow these output format constraints when replying in Feishu. Covers the table prohibition, correct format alternatives, s

### memory-confirm-flow · process
- 记忆确认 · Confirm memory. 查找候选记忆 → 用户确认 → 晋升 long_term → 告知。用户说「确认记忆」「记住这个」「锁定这条记忆」时触发。 Find candidate memory → user confirms → promote to long_term → notify.

### migrate-agent-flow · process
- 把已有智能体（Hermes/其他框架）完整迁移到 Shepherd 的流程：资产盘点 → profile 就绪 → 切换 → 收尾。 Migrate an existing agent (Hermes/other framework) into Shepherd as a full migration: inventory → profile → cutover → wrap-up. 当用户说「迁

### model-config-guide · capability
- Agent-facing quick reference for Shepherd's model / provider configuration: provider registry (providers.<id>.type / base_url / api_key_env), model.* keys (model.provider, model.default, model.api_key

### ops-check-linux-checklist · capability
- Linux 环境运维检查清单。使用场景：系统巡检、服务/端口/磁盘/内存核查、 日志异常定位。配合 ops-flow 骨架使用（同一骨架的 Windows 清单见 ops-check-windows-checklist）。 Use when running an ops check on a Linux host — services, ports, disk, memory, logs. Che

### ops-check-windows-checklist · capability
- Windows 环境运维检查清单。使用场景：系统巡检、服务/端口/磁盘/内存核查、 事件日志异常定位。配合 ops-flow 骨架使用（同一骨架的 Linux 清单见 ops-check-linux-checklist）。 Use when running an ops check on a Windows host — services, ports, disk, memory, event l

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

## 迁移 · Migrations（71）

> 载体 · Carrier: `memory.db` / `flow.db`（默认迁移目录 `src/shepherd/migrations/`）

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
- 021_business_lines.sql
- 022_business_line_effective_layer.sql
- 023_state_integrity.sql
- 024_release_gate.sql
- 025_api_keys.sql
- 026_soft_delete_and_override.sql
- 029_acceptance_superseded.sql
- 030_agent_key_owner.sql
- 031_story_flow_binding_snapshot.sql
- 032_run_workspace_id.sql
- 037_flow_phase_edges.sql
- 038_flow_gate_results.sql
- 039_project_roles.sql
- 040_agent_key_authz_revision.sql
- 041_project_workspace_mode.sql
- 042_project_display_name.sql
- 043_approval_decided_by_name.sql
- 044_agent_branches.sql
- 045_agent_branch_env.sql
- 046_agent_wake_inbox.sql
- 047_agent_run_messages.sql
- 048_agent_run_handoff_manifest.sql
- 049_project_rebase_revalidation.sql
- 050_cron_run_source_job_index.sql
- 051_issue_first_owner.sql
- 052_task_key.sql
- 053_task_lifecycle.sql
- 054_issue_review_qa_gates.sql
- 055_project_gate_switches.sql
- 056_issue_business_line.sql
- 057_task_key_batch_segment.sql
- 058_run_terminal_fields.sql
- 059_event_subscriptions.sql
- 060_claim_identity.sql
- 061_phase_revision.sql
- 062_workflow_foundation.sql
- 063_claim_lease_expiry.sql
- 064_version_release_guard.sql
- 065_task_key_rekey.sql
- 066_project_role_selection.sql
- 067_automation_foundation.sql
- 068_custom_fields.sql
- 069_avatar_gateway_session_id.sql
- 070_project_sprints.sql
- 071_approval_decided_by_uid.sql
- 072_approval_grants.sql
- 073_issue_assigned_status.sql
- 074_gate_decider_modes.sql
- 075_gate_late_verdicts.sql
- 076_user_profiles_origin.sql
- 077_memory_fact_store.sql

## 运行时迁移 · Runtime Migrations（13）

> 载体 · Carrier: `runtime.db` 专属（`src/shepherd/migrations-runtime/`，文件头 `-- carrier-db: runtime`；在其他已知载体库上整文件跳过）

- 027_session_scope.sql
- 028_binding_chat_type.sql
- 029_project_groups.sql
- 030_session_project_scope.sql
- 031_topic_sync_state.sql
- 032_message_sender_uid.sql
- 033_seen_message_ids.sql
- 034_turn_journal.sql
- 035_cron_run_log_run_id.sql
- 036_cron_execution_limits.sql
- 037_flute_closure_outbox.sql
- 038_cron_time_bounds.sql
- 039_flute_conversation_surface.sql
