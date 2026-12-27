"""对外 API · 错误信封（唯一形状出口）。

契约：``docs/contracts/api-v1.yaml`` → ``components.schemas.Error``

    ``{code, message, request_id, retryable?, details?}``

三条纪律：

1. **``code`` 是稳定枚举，客户端按 code 分支** —— 因此这里的
   :data:`ENVELOPE_CODES` 与 ``api-v1.yaml`` 的 enum 必须一一对得上
   （``tests/test_api_contract.py`` 直接读 yaml 比对，漂移即红）。
2. **identity 不进 message**。message 面向人，``details`` 放机器可读的补充；
   两者都不许出现凭据明文、哈希、token。
3. **HTTP 状态与 code 不是一一对应**：非成员访问项目返回 404（不泄露存在性），
   而审计里记的是真实的 403 —— 这对不对称是刻意的，见 :func:`denial_status`。
   分界线是「调用方知不知道这个项目存在」：**非成员 / 项目不存在** ⇒ 404
   ``project_not_found``；**已是成员、只是角色不足** ⇒ 403 ``forbidden_role``
   （他本来就知道项目存在，再回 404 只会让他以为打错了 id，见 :func:`forbidden_role`）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# ── 契约枚举（子集：批 3 只读接口会发出的那些）────────────────────────────

CODE_UNAUTHORIZED = "unauthorized"
CODE_TOKEN_EXPIRED = "token_expired"
CODE_ACCOUNT_DISABLED = "account_disabled"
CODE_FORBIDDEN_PROJECT = "forbidden_project"
CODE_FORBIDDEN_ROLE = "forbidden_role"
CODE_PROJECT_NOT_FOUND = "project_not_found"
CODE_VERSION_NOT_FOUND = "version_not_found"
#: 0.6.0 · #407 M1c · 全局工作流配置写入校验失败（fail closed，未落库）。
CODE_INVALID_WORKFLOW_CONFIG = "invalid_workflow_config"
#: 0.6.0 · #407 M1c · 状态 / 角色 / 策略 / 预设 / 绑定 不存在（或已删除）。
CODE_WORKFLOW_NOT_FOUND = "workflow_not_found"
#: 0.6.0 · #407 M1c · 读侧遇到损坏的工作流配置（409，fail closed，不回落更宽松默认）。
#: 与 :data:`shepherd.flow.status_policy.CODE_WORKFLOW_CONFIG_INVALID` 同一串。
CODE_WORKFLOW_CONFIG_INVALID = "workflow_config_invalid"
#: 0.6.0 · #419 · 项目角色选择：移除的角色在项目内仍有未删除 Issue 的 ``issue_roles`` 引用 ⇒ 409。
#: 与 :data:`shepherd.flow.role_selection.CODE_ROLE_IN_USE` 同一串。
CODE_ROLE_IN_USE = "role_in_use"
#: 0.6.0 · #419 · 分配 / 应用了未被项目选中（或业务线不适用）的角色 ⇒ 409。
#: 与 :data:`shepherd.flow.role_selection.CODE_ROLE_NOT_SELECTED_IN_PROJECT` 同一串。
CODE_ROLE_NOT_SELECTED_IN_PROJECT = "role_not_selected_in_project"
#: 0.7.0 · #432 M1 · 事件自动化规则校验失败（400；``details.reason`` 指明具体失败，
#: ``details.field`` 是字段路径）。与 :mod:`shepherd.flow.automation_errors` 同一串。
CODE_AUTOMATION_RULE_INVALID = "automation_rule_invalid"
#: 0.7.0 · #432 M1 · 自动化规则不存在 / 已软删（404；对外不区分，已删不可恢复）。
CODE_AUTOMATION_RULE_NOT_FOUND = "automation_rule_not_found"
#: 0.7.0 · #432 M3 · 删除自定义状态 / 角色命中自动化规则引用（409；``details.rule_ids``
#: 列出命中的未软删规则，**不自动改写规则**）。与 :mod:`shepherd.flow.automation_errors` 同一串。
CODE_AUTOMATION_REFERENCE_CONFLICT = "automation_reference_conflict"
#: 0.7.1 · #260 M2 · 自定义字段：定义体 / 项目选择体校验失败（400；``details.reason`` 指明
#: 具体失败）。与 :data:`shepherd.flow.custom_fields.INVALID_CUSTOM_FIELD_CONFIG` 同一串。
CODE_INVALID_CUSTOM_FIELD_CONFIG = "invalid_custom_field_config"
#: 0.7.1 · #260 M2 · 单个字段定义形状错误（枚举选项 id / label 等；400）。
CODE_INVALID_FIELD_DEFINITION = "invalid_field_definition"
#: 0.7.1 · #260 M2 · 字段不存在（定义详情 / usage 面 404）或选择里给了未知 / 已归档字段（400）。
CODE_UNKNOWN_FIELD = "unknown_field"
#: 0.7.1 · #260 M2 · ``identity`` 字段不可被项目选择（独立码，400）。
CODE_FIELD_NOT_PROJECT_SELECTABLE = "field_not_project_selectable"
#: 0.7.1 · #260 M2 · label 在活跃定义间强制唯一（大小写 / 首尾空白同一口径）⇒ 409。
CODE_FIELD_LABEL_CONFLICT = "field_label_conflict"
#: 0.7.1 · #260 M2 · 枚举选项删除 / 改名仍被存量值引用 ⇒ 409。
CODE_FIELD_OPTION_IN_USE = "field_option_in_use"
#: 0.7.1 · #260 M2 · ``validation_json`` 收紧会让存量值非法 ⇒ 409。
CODE_FIELD_VALUE_IN_USE = "field_value_in_use"
#: 0.7.1 · #260 M2 · 全局必填字段的新增 / 扩大影响 ``mode=all`` 项目，必须显式 ack ⇒ 409。
CODE_ALL_PROJECTS_IMPACT_REQUIRES_ACK = "all_projects_impact_requires_ack"
#: 0.7.1 · #260 M2 · 字段 ``key`` 创建后不可变 ⇒ 409。
CODE_FIELD_KEY_IMMUTABLE = "field_key_immutable"
#: 0.7.1 · #260 M2 · 字段已有值，``value_type`` 锁定 ⇒ 409。
CODE_FIELD_TYPE_LOCKED = "field_type_locked"
#: 0.7.1 · #260 M2 · ``applies_to`` 修改会让已有选择 / 值失效 ⇒ 409。
CODE_FIELD_ENTITIES_IN_USE = "field_entities_in_use"
#: 0.7.1 · #260 M2 · 项目选择移除某字段，但本项目 Issue / Task 上仍有值 ⇒ 409。
CODE_FIELD_IN_USE = "field_in_use"
#: 0.7.1 · #260 M3 · 字段值面：字段未在本项目选择 / 已归档 / ``applies_to`` 错配 ⇒ 400。
CODE_FIELD_NOT_SELECTED_IN_PROJECT = "field_not_selected_in_project"
#: 0.7.1 · #260 M3 · ``required_at`` 守卫：迁移 / 创建入口必填字段未填 ⇒ 400（``details.missing_fields``）。
CODE_FIELD_REQUIRED = "field_required"
#: 0.7.1 · #260 M3 · 当前主体没有写该字段值的权限 ⇒ 403。
CODE_FIELD_READONLY = "field_readonly"
#: 0.7.1 · #260 M3 · 值的类型与字段 ``value_type`` 不符 ⇒ 400（``validate_and_encode`` 单表）。
CODE_FIELD_TYPE_MISMATCH = "field_type_mismatch"
#: 0.7.1 · #260 M3 · 值违反字段约束 / 枚举外值 ⇒ 400。
CODE_FIELD_VALUE_NOT_ALLOWED = "field_value_not_allowed"
CODE_VERSION_ARCHIVED = "version_archived"
CODE_VERSION_STATE_CONFLICT = "version_state_conflict"
CODE_VERSION_HAS_OPEN_ISSUES = "version_has_open_issues"
#: 0.7.2 · §8.5 · 已归档 Issue 不能再改 Sprint / 目标版本 ⇒ 409。
CODE_ISSUE_ARCHIVED = "issue_archived"
#: 064 · 版本发布被守卫拦下（目标 Issue 未全部 done / 完成门禁未解决）⇒ 409。
CODE_VERSION_RELEASE_BLOCKED = "version_release_blocked"
#: 0.7.2 · 迁移 070 · Sprint（§8.5 错误码）：与 Version 同一档，码名换成 sprint_*。
CODE_SPRINT_NOT_FOUND = "sprint_not_found"
CODE_SPRINT_DISABLED = "sprint_disabled"
CODE_SPRINT_CLOSED = "sprint_closed"
CODE_SPRINT_STATE_CONFLICT = "sprint_state_conflict"
CODE_SPRINT_HAS_OPEN_ISSUES = "sprint_has_open_issues"
CODE_SPRINT_CONFLICT = "sprint_conflict"
#: 批量删除 Issue：`all=true` 的快照计数与事务内实际数不一致（有并发新建/删除）。
CODE_ISSUE_BATCH_COUNT_MISMATCH = "issue_batch_count_mismatch"
#: 物理删除被拒：Issue 有未被顶替的交付证据（只能归档或软删）。
CODE_TASK_HAS_DELIVERY = "task_has_delivery"
#: 0.6.0 · #411 · 同项目跨 Issue 移动 Task：v1 不支持跨项目（task_key 按项目发号）。
CODE_CROSS_PROJECT_MOVE_UNSUPPORTED = "cross_project_move_unsupported"
#: 0.6.0 · #411 · 有活跃 claim 的 Task 不能移动（先 release / 转派）。
CODE_TASK_HAS_ACTIVE_CLAIM = "task_has_active_claim"
#: 0.6.0 · #411 · 移动会产生跨 Issue 依赖（显式 drop_dependencies=true 才删边）。
CODE_TASK_HAS_DEPENDENCIES = "task_has_dependencies"
CODE_TASK_KEY_INVALID = "task_key_invalid"
#: 0.6.0 · #326 · 受审计改号：新 ``task_key`` 已被别的 Task 占用（项目内 / 遗留命名空间）。
CODE_TASK_KEY_CONFLICT = "task_key_conflict"
#: 删除项目前置条件：项目内仍有未删除 Issue。
CODE_PROJECT_NOT_EMPTY = "project_not_empty"
CODE_STORY_NOT_FOUND = "story_not_found"
CODE_TASK_NOT_FOUND = "task_not_found"
#: 0.5.3 · #401：Phase 不存在 ⇒ 404（`PATCH /v1/phases/{phaseId}`）。
#: 与 ``flow/phase_graph.py::CODE_PHASE_NOT_FOUND`` **同一个串**（不给同一件事起两个名）。
CODE_PHASE_NOT_FOUND = "flow_phase_not_found"
CODE_INTERNAL_ERROR = "internal_error"
#: 400 族（2026-11-25 批 3 补入契约 enum：批 0 的 ``flow/pagination.py`` 与批 2 的
#: ``flow/subjects.py`` 早已在用这几个码，而契约 enum 当时缺它们 —— 缺一行 enum
#: 就是「实现里有、契约里没有」的静默漂移，补在这里并在批 3 交付说明中标注。）
CODE_INVALID_ARGUMENT = "invalid_argument"
CODE_INVALID_CURSOR = "invalid_cursor"
CODE_OFFSET_NOT_SUPPORTED = "offset_not_supported"
#: 501 族（批次 A 写路由骨架）：契约里有、实现里还没有。
#: ⚠️ ``not_implemented`` **尚未**进 ``docs/contracts/api-v1.yaml`` 的 ``Error.code``
#: enum —— 本批明确禁止改契约文件（它是真源、只读），而 501 占位
#: 又是本批的硬判据。这是**已记账的漂移**：契约侧补 enum 由契约 owner 在写侧
#: 批次一并处理；在那之前这里如实登记，不靠「悄悄复用别的 code」蒙混过去。
CODE_NOT_IMPLEMENTED = "not_implemented"
#: 写侧冲突码（批次 B）：命令服务的 ``flow/commands.py`` 会发出它们。
#: 除 ``idempotency_in_progress`` 外**都在** ``api-v1.yaml`` 的 ``Error.code``
#: enum 里 —— 这一批只是把「命令层的码」接到「信封的码」上，不是新增语义。
CODE_ALREADY_CLAIMED = "already_claimed"
CODE_NO_ACTIVE_CLAIM = "no_active_claim"
CODE_STALE_FENCE = "stale_fence"
CODE_LEASE_EXPIRED = "lease_expired"
CODE_DEPENDENCY_UNMET = "dependency_unmet"
CODE_VERSION_CONFLICT = "version_conflict"
CODE_IDEMPOTENCY_MISMATCH = "idempotency_mismatch"
CODE_NOT_TASK_RESPONSIBLE = "not_task_responsible"
#: 拒绝指派（decline）专用：调用者不是该任务当前 ``assignee``。
#: 契约 ``Error.code`` enum 已回填（本批扩展契约，非漂移）。
CODE_NOT_TASK_ASSIGNEE = "not_task_assignee"
#: ⚠️ 与 ``not_implemented`` 同类：``idempotency_in_progress``（同一把幂等键的首次
#: 请求仍在执行中）**不在**契约 enum 里，但它是 ``flow/idempotency.py`` 已有的真实
#: 分支，写侧一接线就会发出。如实登记漂移，不拿 ``idempotency_mismatch`` 冒充
#: （那是「同键不同请求」，客户端处理方式不同）。
CODE_IDEMPOTENCY_IN_PROGRESS = "idempotency_in_progress"
#: 交付 / 验收资源不存在（批次 D）。**命令层早就有** ``CODE_DELIVERY_NOT_FOUND``，
#: 契约 enum 当时缺它 ⇒ 本批回填契约（交付验收路由接线后必然会发出这两个码）。
CODE_DELIVERY_NOT_FOUND = "delivery_not_found"
CODE_ACCEPTANCE_NOT_FOUND = "acceptance_not_found"
#: 验收语义码（批次 D）：``self_acceptance_denied`` / ``owner_unknown`` / ``acceptance_closed``
#: **都在**契约 enum 里 —— 这里只是把命令层的码接到信封上（不是新增语义）。
CODE_SELF_ACCEPTANCE_DENIED = "self_acceptance_denied"
CODE_OWNER_UNKNOWN = "owner_unknown"
CODE_ACCEPTANCE_CLOSED = "acceptance_closed"
#: 被顶替交付（P0 状态机缺口批）：验收还开着，但它挂着的交付已被同任务的**新版本
#: 交付**取代 ⇒ 409 ``delivery_superseded``，客户端要对**最新交付**新建验收。
#: 为什么独立成码而不复用 ``acceptance_closed``：那个码说的是「这张验收已有结论 /
#: 已被同交付的新验收取代」（结论不可覆盖，动作是「别再判」）；这里验收**没有结论**，
#: 作废的是它底下的交付（动作是「对最新交付新建验收 + 新建验收单」）。两件事的补救
#: 动作不同，合并成一个码会让客户端把「换最新交付」误当成「无事可做」。
#: 契约 ``Error.code`` enum 已同批回填（本批扩展契约，非漂移）。
CODE_DELIVERY_SUPERSEDED = "delivery_superseded"
CODE_DELIVERY_FROZEN = "delivery_frozen"
CODE_NO_CHANGE_SINCE_REJECTION = "no_change_since_rejection"
#: 幂等结果查询（批次 E）：``GET /v1/operations/{key}`` 查不到 ⇒ 404。
#: 契约的 404 复用 ``NotFound``，但它的 enum 里没有「操作不存在」这一档；
#: 与 ``delivery_not_found`` / ``acceptance_not_found`` 同一口径 —— 一个资源
#: 不存在就用它自己的码，客户端才能按 code 分支（本批已回填契约 enum）。
CODE_OPERATION_NOT_FOUND = "operation_not_found"
#: 接管前置检查（接管安全批）：租约过期 ≠ 旧进程已停。旧 run 的心跳还在静默窗口内
#: ⇒ 409 ``takeover_unconfirmed``。**不是** ``already_claimed``（那只判未过期的
#: active 租约）：客户端的一步动作不同 —— 前者要 stop-confirm 或等窗口，后者要
#: 先 release。契约 ``Error.code`` enum 已同批回填（本批扩展契约，非漂移）。
CODE_TAKEOVER_UNCONFIRMED = "takeover_unconfirmed"
#: 036 绑定主次模型（阶段 2）：主 Flow 唯一 / 作用域 / 历史行不可再写。
#: 码的**真源**在 ``shepherd.flow.db``（``ERR_*``）；这里登记信封枚举与契约 enum
#: 的一一对应（``api-v1.yaml`` 同批回填，非漂移）。
CODE_PRIMARY_FLOW_REQUIRED = "primary_flow_required"
CODE_PRIMARY_FLOW_CONFLICT = "primary_flow_conflict"
CODE_PRIMARY_FLOW_SCOPE_INVALID = "primary_flow_scope_invalid"
CODE_SUB_FLOW_SCOPE_INVALID = "sub_flow_scope_invalid"
CODE_SUB_FLOW_CONFLICT = "sub_flow_conflict"
CODE_FLOW_BINDING_SUPERSEDED = "flow_binding_superseded"
#: 036 阶段 4 · 联调验收 Gate（``flow/gate_results.py`` 是码的真源）。
#: 三个拒绝码分开是为了让客户端的下一步不同：
#:   * ``tasks_not_resolved``  ⇒ 还有 Task 没做完（去盯执行，不是去验收）
#:   * ``integration_gate_required`` ⇒ 声明了 Gate 但没结论（去找 Integrator 判）
#:   * ``integration_gate_failed``   ⇒ 最新结论是 rework（去改，再判）
#: 合并成一个 ``gate_blocked`` 会让客户端把「去改代码」误当成「去补一个结论」。
CODE_TASKS_NOT_RESOLVED = "tasks_not_resolved"
CODE_INTEGRATION_GATE_REQUIRED = "integration_gate_required"
CODE_INTEGRATION_GATE_FAILED = "integration_gate_failed"
#: 0.4.0 · #284 · Task 生命周期（真源：``flow/gate_results.py`` 与 ``flow/commands.py``）：
#:   * ``tasks_refused``      ⇒ 有 Task 被拒绝，Issue 不能 resolve（去改范围 / 换任务）
#:   * ``tasks_all_cancelled`` ⇒ Task 全被取消 —— 「没有未完成」不等于「做完了」，不许自动收口
#:   * ``issue_terminal``     ⇒ Issue 已是 done / closed / archived，不能再追加 Task
#:   * ``task_terminal``      ⇒ Task 已是 cancelled / refused（或已 resolved），不能再动
CODE_TASKS_REFUSED = "tasks_refused"
CODE_TASKS_ALL_CANCELLED = "tasks_all_cancelled"
CODE_ISSUE_TERMINAL = "issue_terminal"
CODE_TASK_TERMINAL = "task_terminal"
#: 绑定时的 Gate 声明判不出来（模板缺失 / 解析失败 / 版本不可反查）⇒ 409，不放行
CODE_GATE_UNRESOLVED = "flow_binding_unresolved"
#: 非 Integrator 落 Gate 结论 ⇒ 403（不是 ``forbidden_role``：那是「角色不足」，
#: 这是「Flow 上你不是 Integrator」——调用方已是成员，两条信息都不泄露存在性）。
CODE_NOT_INTEGRATOR = "not_integrator"
#: ``rework`` 没带返工目标 ⇒ 400（结论会指向「没人改」，落库就是一条假记录）。
CODE_REWORK_TARGET_REQUIRED = "rework_target_required"
#: Gate 结论参数非法（decision / gate_kind / 返工目标不存在）⇒ 400。
CODE_FLOW_GATE_INVALID = "flow_gate_invalid"
#: Issue 存在、但没有这个绑定（或绑定不属于这张 Issue）⇒ 404。
#: 与 ``story_not_found`` 分开：前者是「路径里的绑定写错了」，后者是「这张单不存在」。
CODE_FLOW_BINDING_NOT_FOUND = "flow_binding_not_found"
#: 要绑定的 Flow 没有模板可固定（模板缺失 / 读不出来）⇒ 404。
CODE_FLOW_TEMPLATE_NOT_FOUND = "flow_template_not_found"
#: 调用方要求固定的版本与当前模板不一致（版本已过期）⇒ 409。
CODE_FLOW_VERSION_MISMATCH = "flow_version_mismatch"
#: 生命周期完成确认 / 打回 / 归档的拒绝码（真源 ``flow/lifecycle_actions.py``）。
#: 分开是为了让客户端的下一步不同：换人（not_verifier）/ 补人类确认
#: （human_confirmation_required）/ 补原因（reason_required）/ 别再做（already_terminal）。
CODE_VERIFIER_REQUIRED = "verifier_required"
CODE_NOT_VERIFIER = "not_verifier"
CODE_SELF_ACCEPTANCE = "self_acceptance"
CODE_HUMAN_CONFIRMATION_REQUIRED = "human_confirmation_required"
CODE_HUMAN_OWNER_REQUIRED = "human_owner_required"
CODE_REASON_REQUIRED = "reason_required"
#: 0.7.0 · #434 M5 · 状态纠错的目标状态不在项目当前有效状态目录里（或试图纠错到归档）。
CODE_INVALID_STATUS = "invalid_status"
CODE_ALREADY_TERMINAL = "already_terminal"
CODE_INVALID_TRANSITION = "invalid_transition"
CODE_HUMAN_AUTHORIZATION_REQUIRED = "human_authorization_required"
#: 0.4.0 · 054 · Issue 级 Review / QA 门禁（真源 ``flow/issue_gates.py``）。
#: 越权 / 自评 = 403（换人）；缺判定人 / 跳序 = 409（先补槽位或先过 Review）。
CODE_REVIEWER_UID_REQUIRED = "reviewer_uid_required"
CODE_QA_UID_REQUIRED = "qa_uid_required"
CODE_NOT_REVIEWER = "not_reviewer"
CODE_NOT_QA = "not_qa"
CODE_REVIEW_NOT_PASSED = "review_not_passed"
CODE_SELF_REVIEW = "self_review"
CODE_SELF_QA = "self_qa"
#: 外部身份只读解析（``GET /v1/identities/lookup``）的拒绝码 ——
#: 真源 ``identity_lookup.py``。分开的理由是「调用方下一步不同」：
#: 换登记（unknown_issuer）/ 换租户（tenant_not_allowed）/ 别再用这个人
#: （identity_disabled、identity_not_human）/ 先修数据（ambiguous_binding、
#: identity_binding_dangling）/ 稍后重试（identity_ledger_unavailable）。
#: 未开通**不是**错误：它是 200 里的 ``status='never_provisioned'``。
CODE_UNKNOWN_ISSUER = "unknown_issuer"
CODE_TENANT_NOT_ALLOWED = "tenant_not_allowed"
CODE_IDENTITY_DISABLED = "identity_disabled"
CODE_IDENTITY_NOT_HUMAN = "identity_not_human"
CODE_AMBIGUOUS_BINDING = "ambiguous_binding"
CODE_IDENTITY_BINDING_DANGLING = "identity_binding_dangling"
CODE_IDENTITY_LEDGER_UNAVAILABLE = "identity_ledger_unavailable"
#: #386 · ``PATCH /v1/identities/{uid}`` 的目标身份不存在 ⇒ 404（不创建身份）。
CODE_IDENTITY_NOT_FOUND = "identity_not_found"
#: 0.7.1 · #442 identity attributes（M6）· 低源写高源 ⇒ 409（值相同也 409）。
#: 与 ``flow/custom_fields.py::ATTRIBUTE_SOURCE_CONFLICT`` 同串。
CODE_ATTRIBUTE_SOURCE_CONFLICT = "attribute_source_conflict"
#: 0.7.1 · #442 identity attributes（M6）· HTTP 面 ``override: true`` ⇒ 403。
CODE_PLATFORM_ADMIN_REQUIRED = "platform_admin_required"
#: #93a · 智能体自助注册（``POST /v1/agent-enrollments``）的拒绝码。
#: - ``enrollment_not_configured``（503）：未配置 ``SHEPHERD_AGENT_ENROLLMENT_SECRETS``（fail closed）
#: - ``invalid_assertion``（400）：断言形状 / claims / TTL 不合格（``details.reason`` 区分）
#: - ``assertion_replayed``（409）：同一 jti 在有效窗口内重复使用
#: - ``enrollment_mapping_revoked``（403）：既有映射已撤销（不复活、不改绑）
#: - ``enrollment_not_agent``（403）：既有映射指向的不是 agent 身份
#: - ``enrollment_handle_conflict``（409）：断言里的 handle 已被其他身份占用
CODE_ENROLLMENT_NOT_CONFIGURED = "enrollment_not_configured"
CODE_INVALID_ASSERTION = "invalid_assertion"
CODE_ASSERTION_REPLAYED = "assertion_replayed"
CODE_ENROLLMENT_MAPPING_REVOKED = "enrollment_mapping_revoked"
CODE_ENROLLMENT_NOT_AGENT = "enrollment_not_agent"
CODE_ENROLLMENT_HANDLE_CONFLICT = "enrollment_handle_conflict"
#: #28 P1b · 归属运行时 gate 的五个码（真源 ``shepherd.identity_ownership``，
#: ``flow/subjects`` 直接引用）。**全部 403**：调用方已经通过认证、知道自己是谁 ——
#: 拒的是「你归谁 / 这个归属还成不成立 / 你的凭据是不是当前那一版」，
#: 不是「你是谁」（那是 401）。合并成一个 ``forbidden`` 会让客户端不知道下一步做什么：
#:   * ``agent_not_bound``   ⇒ 去申请绑定（``shepherd ownership request``）
#:   * ``binding_revoked``   ⇒ 被收回过（先谈，再重新 confirm）
#:   * ``authz_stale``       ⇒ 凭据不新鲜（重新铸造，不必改代码）
#:   * ``owner_mismatch``    ⇒ 绑定 owner 与凭据 owner 不一致（重新铸造，别改写）
#:   * ``owner_inactive``    ⇒ 归属链上的人没了/停用了（找管理员修数据）
CODE_AGENT_NOT_BOUND = "agent_not_bound"
CODE_BINDING_REVOKED = "binding_revoked"
CODE_AUTHZ_STALE = "authz_stale"
CODE_OWNER_MISMATCH = "owner_mismatch"
CODE_OWNER_INACTIVE = "owner_inactive"
#: 绑定有效但**这项授权没给**（授权是天花板）。P1b 不产生它 —— 授权判定属 P2；
#: 这里先登记，一是契约枚举一次到位，二是 :func:`from_ownership_error` 需要一个
#: 「归属层拒绝但原因缺失」时的中性兜底码（不能拿某个具体原因冒充）。
CODE_PERMISSION_DENIED = "permission_denied"

# #51 P5a · 授权级（grant）与身份维度（acting_as）。码的真源在
# ``flow/grant_policy.py``（``grant_missing`` / ``owner_forbidden_role``）与
# ``flow/subjects.py``（``acting_as_*``），这里只登记「本服务会发出去」。
#:
#: ``grant_missing``：绑定有效，但这次动作要的作用域没授（或该动作永不授予智能体）。
#: ``owner_forbidden_role``：授权有，但 owner 在目标项目里的角色不够 —— 这一条**不是**
#: 「智能体角色不够」（那是 ``forbidden_role``），客户端下一步也不同：找 owner 提角色，
#: 或者让 owner 自己来。合并成一个 ``forbidden_role`` 会把责任指错人。
CODE_GRANT_MISSING = "grant_missing"
CODE_OWNER_FORBIDDEN_ROLE = "owner_forbidden_role"
#: ``acting_as_not_supported``：``X-Shepherd-Acting-As`` 用在了不支持这类主体的凭据上
#: （人类 / app 带 ``owner``；智能体带 ``agent:<uid>``）。
#: ``invalid_acting_as``：取值不是 ``self`` / ``owner`` / ``agent:<uid>``。
#: 两个都是 400（请求形状错，改请求即可）—— 不是 403（换凭据才管用）。
#: ``agent:<uid>`` 的目标不是调用者 active 绑定的智能体 ⇒ 403 ``not_owner``（#393）。
CODE_ACTING_AS_NOT_SUPPORTED = "acting_as_not_supported"
CODE_INVALID_ACTING_AS = "invalid_acting_as"

# #51 P5b · owner 自管授权（``PUT /v1/agents/{agentUid}/ownership/grants``）。两个码：
#:
#: ``grant_exceeds_owner``（403）：请求里的某个作用域**超出 owner 自己的项目角色** ——
#: 真源 ``flow/grant_ceiling.py``，``details.scope`` 指出是哪一个。与 ``grant_missing``
#: 分档：那个是运行时「智能体没这项授权」，这个是设置期「你自己都没资格授它」。
#: ``expected_revision_required``（400）：请求体缺 ``expected_revision``（或不是整数）。
#: 它是**请求形状**错（改请求即可），不是 ``revision_conflict``（那个 409 说的是
#: 「你给的版本对不上现状」）—— 把两者合并会让客户端不知道该改参数还是该重读。
CODE_GRANT_EXCEEDS_OWNER = "grant_exceeds_owner"
CODE_EXPECTED_REVISION_REQUIRED = "expected_revision_required"

#: 授权级的两条拒绝码（403 一档，与 ``flow/subjects.GRANT_CODES`` 逐字一致）。
GRANT_CODES: frozenset[str] = frozenset(
    {CODE_GRANT_MISSING, CODE_OWNER_FORBIDDEN_ROLE}
)
#: 身份维度的两条参数错（400 一档，与 ``flow/subjects.ACTING_AS_CODES`` 逐字一致）。
ACTING_AS_CODES: frozenset[str] = frozenset(
    {CODE_ACTING_AS_NOT_SUPPORTED, CODE_INVALID_ACTING_AS}
)

# #28 P2a · 归属请求 / 确认 / 拒绝（``api`` 的五个端点）。码的真源在
# ``identity_ownership``（一个码只有一个字面量），这里只登记「本服务会发出去」。
CODE_OWNERSHIP_EXISTS = "ownership_exists"
CODE_REQUEST_NOT_FOUND = "request_not_found"
CODE_REQUEST_EXPIRED = "request_expired"
CODE_NOT_TARGET_OWNER = "not_target_owner"
CODE_ALREADY_DECIDED = "already_decided"
#: 绑定存在但不是 active / 不是 owner 本人 —— 读侧与撤销共用一个码（``not_owner``）。
CODE_NOT_OWNER = "not_owner"
#: 目标 owner 不是可用的人类主体（查不到 / 非 human / 已停用）。
CODE_INVALID_TARGET_OWNER = "invalid_target_owner"
#: 「申请归属」端点必须带 ``Idempotency-Key``（缺了就没法回答「这是不是同一次申请」）。
CODE_IDEMPOTENCY_KEY_REQUIRED = "idempotency_key_required"
#: #28 P3 · 归属写路径的**条件更新（CAS）失败**。真源
#: ``identity_ownership.CODE_REVISION_CONFLICT``；这里登记是因为「本服务会发出去」。
#: 与 ``ownership_exists`` 分档：那个是「业务前置没满足」（先撤销再来），
#: 这个是「读到的那一版在写之前被别的事务改掉了」（重读后再试，失败事务一行没写）。
CODE_REVISION_CONFLICT = "revision_conflict"

# #28 P2b · 撤销归属 / owner 反查。**没有新信封 code**：两个端点复用 ``forbidden``
# （kind_not_human / owner_uid_mismatch）、``not_owner``、``agent_not_bound`` 与
# ``invalid_argument``。下面两条是契约里逐字写明的 ``details.reason`` —— 它们是
# 「哪一种拒绝」的稳定答案，客户端按它分支，不读文案。
#: 反查时路径 ``ownerUid`` 与凭据 uid 不一致（只读自己的名册，不是「查不到」）。
REASON_OWNER_UID_MISMATCH = "owner_uid_mismatch"
#: ``include_revoked`` 既不是 ``true`` 也不是 ``false``（含空串）。
REASON_INVALID_INCLUDE_REVOKED = "invalid_include_revoked"
#: 主体种类不对（app / 未知）或 agent 动了别人的资源 —— 已认证，缺的是身份资格。
CODE_FORBIDDEN = "forbidden"

# #110b · owner-tier 项目动作的 API 审批请求。码分档：资源不存在（404）、
# 过期 / 已决 / 执行失败（409）、决策人不可用 / requester 自批（403）。
CODE_APPROVAL_NOT_FOUND = "approval_not_found"
CODE_APPROVAL_EXPIRED = "approval_expired"
CODE_APPROVAL_ALREADY_DECIDED = "approval_already_decided"
CODE_APPROVAL_DECIDER_UNAVAILABLE = "approval_decider_unavailable"
CODE_APPROVAL_EXECUTION_FAILED = "approval_execution_failed"
CODE_SELF_APPROVAL = "self_approval"

# #128 · 项目成员管理（角色变更 / 撤销 / 查询）
CODE_MEMBER_NOT_FOUND = "member_not_found"
CODE_INVALID_ROLE = "invalid_role"
CODE_LAST_OWNER = "last_owner"
CODE_SELF_ESCALATION = "self_escalation"
CODE_GRANT_TO_SUB_AGENT = "grant_to_sub_agent"
CODE_PENDING_HUMAN_APPROVAL = "pending_human_approval"
#: #354 · 项目角色天花板：agent 的请求角色高于其人类 owner 在本项目的角色 ⇒ 403
CODE_ROLE_EXCEEDS_OWNER = "role_exceeds_owner"
# 0.5.0 · #317 4B · 内核事件订阅（字面量与 ``flow/subscriptions.py`` 逐字一致）
CODE_SUBSCRIPTION_NOT_FOUND = "subscription_not_found"
CODE_SUBSCRIPTION_MODE_IMMUTABLE = "subscription_mode_immutable"
CODE_SUBSCRIPTION_ACCESS_DENIED = "subscription_access_denied"
CODE_WAKE_OWNER_REQUIRED = "wake_owner_required"
CODE_WAKE_REQUIRES_AGENT = "wake_requires_agent"
CODE_INVALID_EVENT_TYPES = "invalid_event_types"
CODE_INVALID_FILTERS = "invalid_filters"
# #149 · 项目成员写路径的身份标识解析拒绝码（真源 ``flow/subjects``，400 一档）。
# 解析不了就是解析不了 —— 不伪装成 member_not_found（那是「查无此成员」的语义）。
CODE_IDENTITY_UNKNOWN = "identity_unknown"
CODE_IDENTITY_AMBIGUOUS = "identity_ambiguous"
CODE_IDENTITY_RESOLUTION_FAILED = "identity_resolution_failed"

# 044 · 子智能体分支（0.3.0 S0 只读 API）：分支不存在**或不可见**同一个码（不泄露存在性）。
CODE_AGENT_BRANCH_NOT_FOUND = "agent_branch_not_found"

# 0.3.0 · S1a · agent run 生命周期：不存在或不可见同码（不泄露存在性）；
# 旧 worker / 过期 attempt 的写一律 409 stale_attempt；provider 能力不支持 fail closed。
CODE_AGENT_RUN_NOT_FOUND = "agent_run_not_found"
CODE_STALE_ATTEMPT = "stale_attempt"
CODE_PROVIDER_UNSUPPORTED = "provider_unsupported"
# 0.3.0 · S2c1 · progress 摘要命中密钥 / 凭据模式 ⇒ 400（不落库）。
CODE_PROGRESS_SECRET_DETECTED = "progress_secret_detected"
# 0.3.0 · S2c2 · run 指令消息 + 分支干预
CODE_RUN_NOT_ACTIVE = "run_not_active"
CODE_MESSAGE_SECRET_DETECTED = "message_secret_detected"
CODE_MESSAGE_NOT_DELIVERED = "message_not_delivered"
CODE_BRANCH_NOT_ACTIVE = "branch_not_active"
CODE_BRANCH_NO_ACTIVE_RUN = "branch_no_active_run"
# 0.3.0 · S2d1 · 结构化 handoff manifest 校验 / 提交拒绝码
CODE_HANDOFF_MANIFEST_INVALID = "handoff_manifest_invalid"
CODE_HANDOFF_SECRET_DETECTED = "handoff_secret_detected"
CODE_HANDOFF_RUN_NOT_SUCCEEDED = "handoff_run_not_succeeded"
CODE_HANDOFF_NOT_CURRENT_RUN = "handoff_not_current_run"
CODE_HANDOFF_COMMIT_MISMATCH = "handoff_commit_mismatch"
CODE_HANDOFF_HEAD_COMMIT_MISMATCH = "handoff_head_commit_mismatch"
CODE_HANDOFF_PATCH_DIGEST_MISMATCH = "handoff_patch_digest_mismatch"
# 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工拒绝码
CODE_ACCEPTANCE_ALREADY_OPEN = "acceptance_already_open"
CODE_ACCEPTANCE_STALE = "acceptance_stale"
CODE_SELF_ACCEPTANCE_FORBIDDEN = "self_acceptance_forbidden"
CODE_NOT_ACCEPTANCE_ASSIGNEE = "not_acceptance_assignee"
CODE_HANDOFF_MISSING = "handoff_missing"
CODE_REWORK_NOT_ALLOWED = "rework_not_allowed"
# 0.3.0 · S2e1 · rebase 合回拒绝码
CODE_ACCEPTANCE_REQUIRED = "acceptance_required"
CODE_MERGE_NOT_ALLOWED = "merge_not_allowed"
CODE_MERGE_CONFLICT = "merge_conflict"
CODE_MERGE_FAILED = "merge_failed"
CODE_REVALIDATION_REQUIRED = "revalidation_required"
# 0.3.0 · S2e2 · 分支放弃拒绝码
CODE_BRANCH_ALREADY_MERGED = "branch_already_merged"
CODE_DISCARD_NOT_ALLOWED = "discard_not_allowed"
CODE_WORKTREE_CLEANUP_FAILED = "worktree_cleanup_failed"
# 0.3.0 · S2f · Story 解绑 / 归档切换守卫拒绝码
CODE_STORY_BINDING_OWNED_BY_SESSION = "story_binding_owned_by_session"
CODE_STORY_NOT_RESOLVED = "story_not_resolved"
CODE_STORY_BINDING_NOT_FOUND = "story_binding_not_found"
CODE_CONFIRM_ARCHIVE_REQUIRED = "confirm_archive_required"

# 0.3.0 · S1b · checkpoint / effect / resume 拒绝码（与契约 Error.code enum 一一对应）
CODE_CHECKPOINT_NOT_FOUND = "checkpoint_not_found"
CODE_CHECKPOINT_NOT_VERIFIED = "checkpoint_not_verified"
CODE_NO_VERIFIED_CHECKPOINT = "no_verified_checkpoint"
CODE_EFFECT_NOT_FOUND = "effect_not_found"
CODE_EFFECT_ALREADY_CONFIRMED = "effect_already_confirmed"
CODE_EFFECT_UNKNOWN_REQUIRES_RECONCILE = "effect_unknown_requires_reconcile"
CODE_UNKNOWN_EFFECT = "unknown_effect"

# 0.3.0 · S2a · route 选型拒绝码（与契约 Error.code enum 一一对应）
CODE_ROUTE_NOT_FOUND = "route_not_found"
CODE_ROUTE_NOT_AUTHORIZED = "route_not_authorized"
CODE_ROUTE_UNAVAILABLE = "route_unavailable"
CODE_MODEL_NOT_ALLOWED = "model_not_allowed"
CODE_PERMISSION_ESCALATION = "permission_escalation"

# 0.3.0 · S2b1 · context manifest 拒绝码（与契约 Error.code enum 一一对应；
# checkpoint 族三个拒绝码复用上面的 CODE_CHECKPOINT_* / CODE_NO_VERIFIED_CHECKPOINT）
CODE_CONTEXT_FORK_REQUIRES_PARENT = "context_fork_requires_parent"
CODE_CONTEXT_CUT_INDEX_OUT_OF_RANGE = "context_cut_index_out_of_range"
CODE_CONTEXT_CUT_INDEX_MISMATCH = "context_cut_index_mismatch"
CODE_CONTEXT_SECRET_DETECTED = "context_secret_detected"
CODE_CONTEXT_PATH_TRAVERSAL = "context_path_traversal"
CODE_CONTEXT_MANIFEST_TAMPERED = "context_manifest_tampered"
CODE_CONTEXT_MANIFEST_IMMUTABLE = "context_manifest_immutable"

CODE_AGENT_BRANCH_NOT_FOUND = "agent_branch_not_found"
# 0.3.0 · S2b2 · branch + worktree + file_scope 拒绝码（与契约 Error.code enum 一一对应）
CODE_FILE_SCOPE_INVALID = "file_scope_invalid"
CODE_FILE_SCOPE_ABSOLUTE_PATH = "file_scope_absolute_path"
CODE_FILE_SCOPE_TRAVERSAL = "file_scope_path_traversal"
CODE_FILE_SCOPE_SYMLINK_ESCAPE = "file_scope_symlink_escape"
CODE_FILE_SCOPE_CONFLICT = "file_scope_conflict"
CODE_GIT_WORKTREE_UNSUPPORTED = "git_worktree_unsupported"
CODE_WORKSPACE_MODE_NOT_ENGINEERING = "workspace_mode_not_engineering"
CODE_AGENT_BRANCH_NOT_GIT_REPOSITORY = "agent_branch_not_git_repository"
CODE_AGENT_BRANCH_BASE_COMMIT_INVALID = "agent_branch_base_commit_invalid"
CODE_AGENT_BRANCH_SNAPSHOT_FAILED = "agent_branch_snapshot_failed"
CODE_AGENT_BRANCH_WORKSPACE_FAILED = "agent_branch_workspace_failed"
# 0.3.0 · S2b3 · 分支环境配方 / 指纹拒绝码（与契约 Error.code enum 一一对应）
CODE_ENV_RECIPE_NOT_FOUND = "env_recipe_not_found"
CODE_ENV_RECIPE_INVALID = "env_recipe_invalid"
CODE_ENV_NOT_VERIFIED = "env_not_verified"
CODE_ENV_FAILED = "env_failed"
CODE_ENV_DRIFT = "env_drift"
CODE_ENV_FINGERPRINT_FAILED = "env_fingerprint_failed"
# 0.3.0 · F1 · env re-baseline（#208）
CODE_ENV_REBASELINE_NOT_ALLOWED = "env_rebaseline_not_allowed"
CODE_ENV_REBASELINE_NOT_APPLICABLE = "env_rebaseline_not_applicable"

#: 0.3.1 · B0-b · flow.db schema 低于升级支持基线 / 无法判定 ⇒ fail closed（503）。
#: 字面量与真源 ``shepherd.schema_baseline.CODE_SCHEMA_UNSUPPORTED`` 逐字一致；
#: details 只含 ``baseline_version`` / ``detected`` / ``reason`` / ``upgrade_hint``，
#: 不含库路径、凭据或内部细节。
CODE_SCHEMA_UNSUPPORTED = "schema_unsupported"

#: 归属层的全部拒绝码（403 一档）。接口层与 ``flow/subjects.OWNERSHIP_CODES``
#: 必须逐字一致 —— 测试断言两边相等，防止各写一份字面量后悄悄漂移。
OWNERSHIP_CODES: frozenset[str] = frozenset(
    {
        CODE_AGENT_NOT_BOUND,
        CODE_BINDING_REVOKED,
        CODE_AUTHZ_STALE,
        CODE_OWNER_MISMATCH,
        CODE_OWNER_INACTIVE,
    }
)

#: 本服务会发出去的**全部** code（契约测试与 yaml enum 比对用）。
ENVELOPE_CODES: frozenset[str] = frozenset(
    {
        CODE_UNAUTHORIZED,
        CODE_TOKEN_EXPIRED,
        CODE_ACCOUNT_DISABLED,
        CODE_FORBIDDEN_PROJECT,
        CODE_FORBIDDEN_ROLE,
        CODE_PROJECT_NOT_FOUND,
        CODE_VERSION_NOT_FOUND,
        CODE_VERSION_ARCHIVED,
        CODE_ISSUE_ARCHIVED,
        CODE_VERSION_STATE_CONFLICT,
        CODE_VERSION_HAS_OPEN_ISSUES,
        CODE_VERSION_RELEASE_BLOCKED,
        CODE_SPRINT_NOT_FOUND,
        CODE_SPRINT_DISABLED,
        CODE_SPRINT_CLOSED,
        CODE_SPRINT_STATE_CONFLICT,
        CODE_SPRINT_HAS_OPEN_ISSUES,
        CODE_SPRINT_CONFLICT,
        # 0.6.0 · #407 M1c · 全局工作流配置
        CODE_INVALID_WORKFLOW_CONFIG,
        CODE_WORKFLOW_NOT_FOUND,
        CODE_WORKFLOW_CONFIG_INVALID,
        CODE_ROLE_IN_USE,
        CODE_ROLE_NOT_SELECTED_IN_PROJECT,
        # 0.7.0 · #432 M1 · 事件自动化规则配置
        CODE_AUTOMATION_RULE_INVALID,
        CODE_AUTOMATION_RULE_NOT_FOUND,
        # 0.7.0 · #432 M3 · 删除自定义状态 / 角色命中自动化规则引用（409）
        CODE_AUTOMATION_REFERENCE_CONFLICT,
        # 0.7.1 · #260 M2 · 自定义字段（全局定义 / 项目字段选择 / 治理）
        CODE_INVALID_CUSTOM_FIELD_CONFIG,
        CODE_INVALID_FIELD_DEFINITION,
        CODE_UNKNOWN_FIELD,
        CODE_FIELD_NOT_PROJECT_SELECTABLE,
        CODE_FIELD_LABEL_CONFLICT,
        CODE_FIELD_OPTION_IN_USE,
        CODE_FIELD_VALUE_IN_USE,
        CODE_ALL_PROJECTS_IMPACT_REQUIRES_ACK,
        CODE_FIELD_KEY_IMMUTABLE,
        CODE_FIELD_TYPE_LOCKED,
        CODE_FIELD_ENTITIES_IN_USE,
        CODE_FIELD_IN_USE,
        # 0.7.1 · #260 M3 · 自定义字段值面（值读写 / 清除 / history / required_at）
        CODE_FIELD_NOT_SELECTED_IN_PROJECT,
        CODE_FIELD_REQUIRED,
        CODE_FIELD_READONLY,
        CODE_FIELD_TYPE_MISMATCH,
        CODE_FIELD_VALUE_NOT_ALLOWED,
        CODE_ISSUE_BATCH_COUNT_MISMATCH,
        CODE_TASK_HAS_DELIVERY,
        # 0.6.0 · #411 · 同项目跨 Issue 移动 Task
        CODE_CROSS_PROJECT_MOVE_UNSUPPORTED,
        CODE_TASK_HAS_ACTIVE_CLAIM,
        CODE_TASK_HAS_DEPENDENCIES,
        CODE_TASK_KEY_INVALID,
        CODE_TASK_KEY_CONFLICT,
        CODE_PROJECT_NOT_EMPTY,
        CODE_STORY_NOT_FOUND,
        CODE_TASK_NOT_FOUND,
        # 0.5.3 · #401：Phase 不存在（PATCH /v1/phases/{phaseId}；与 flow/phase_graph.py 同串）
        CODE_PHASE_NOT_FOUND,
        CODE_INTERNAL_ERROR,
        CODE_INVALID_ARGUMENT,
        # 0.7.0 · #434 M5 · 状态纠错的目标状态不在项目当前有效状态目录
        CODE_INVALID_STATUS,
        CODE_INVALID_CURSOR,
        CODE_OFFSET_NOT_SUPPORTED,
        CODE_NOT_IMPLEMENTED,
        CODE_ALREADY_CLAIMED,
        CODE_NO_ACTIVE_CLAIM,
        CODE_STALE_FENCE,
        CODE_LEASE_EXPIRED,
        CODE_DEPENDENCY_UNMET,
        CODE_VERSION_CONFLICT,
        CODE_IDEMPOTENCY_MISMATCH,
        CODE_IDEMPOTENCY_IN_PROGRESS,
        CODE_NOT_TASK_RESPONSIBLE,
        CODE_NOT_TASK_ASSIGNEE,
        CODE_DELIVERY_NOT_FOUND,
        CODE_ACCEPTANCE_NOT_FOUND,
        CODE_AGENT_BRANCH_NOT_FOUND,
        CODE_AGENT_RUN_NOT_FOUND,
        CODE_STALE_ATTEMPT,
        CODE_PROVIDER_UNSUPPORTED,
        CODE_PROGRESS_SECRET_DETECTED,
        CODE_RUN_NOT_ACTIVE,
        CODE_MESSAGE_SECRET_DETECTED,
        CODE_MESSAGE_NOT_DELIVERED,
        CODE_BRANCH_NOT_ACTIVE,
        CODE_BRANCH_NO_ACTIVE_RUN,
        CODE_HANDOFF_MANIFEST_INVALID,
        CODE_HANDOFF_SECRET_DETECTED,
        CODE_HANDOFF_RUN_NOT_SUCCEEDED,
        CODE_HANDOFF_NOT_CURRENT_RUN,
        CODE_HANDOFF_COMMIT_MISMATCH,
        CODE_HANDOFF_HEAD_COMMIT_MISMATCH,
        CODE_HANDOFF_PATCH_DIGEST_MISMATCH,
        # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工
        CODE_ACCEPTANCE_ALREADY_OPEN,
        CODE_ACCEPTANCE_STALE,
        CODE_SELF_ACCEPTANCE_FORBIDDEN,
        CODE_NOT_ACCEPTANCE_ASSIGNEE,
        CODE_HANDOFF_MISSING,
        CODE_REWORK_NOT_ALLOWED,
        # 0.3.0 · S2e1 · rebase 合回
        CODE_ACCEPTANCE_REQUIRED,
        CODE_MERGE_NOT_ALLOWED,
        CODE_MERGE_CONFLICT,
        CODE_MERGE_FAILED,
        CODE_REVALIDATION_REQUIRED,
        CODE_BRANCH_ALREADY_MERGED,
        CODE_DISCARD_NOT_ALLOWED,
        CODE_WORKTREE_CLEANUP_FAILED,
        CODE_STORY_BINDING_OWNED_BY_SESSION,
        CODE_STORY_NOT_RESOLVED,
        CODE_STORY_BINDING_NOT_FOUND,
        CODE_CONFIRM_ARCHIVE_REQUIRED,
        CODE_CHECKPOINT_NOT_FOUND,
        CODE_CHECKPOINT_NOT_VERIFIED,
        CODE_NO_VERIFIED_CHECKPOINT,
        CODE_EFFECT_NOT_FOUND,
        CODE_EFFECT_ALREADY_CONFIRMED,
        CODE_EFFECT_UNKNOWN_REQUIRES_RECONCILE,
        CODE_UNKNOWN_EFFECT,
        CODE_ROUTE_NOT_FOUND,
        CODE_ROUTE_NOT_AUTHORIZED,
        CODE_ROUTE_UNAVAILABLE,
        CODE_MODEL_NOT_ALLOWED,
        CODE_PERMISSION_ESCALATION,
        CODE_CONTEXT_FORK_REQUIRES_PARENT,
        CODE_CONTEXT_CUT_INDEX_OUT_OF_RANGE,
        CODE_CONTEXT_CUT_INDEX_MISMATCH,
        CODE_CONTEXT_SECRET_DETECTED,
        CODE_CONTEXT_PATH_TRAVERSAL,
        CODE_CONTEXT_MANIFEST_TAMPERED,
        CODE_CONTEXT_MANIFEST_IMMUTABLE,
        CODE_AGENT_BRANCH_NOT_FOUND,
        CODE_FILE_SCOPE_INVALID,
        CODE_FILE_SCOPE_ABSOLUTE_PATH,
        CODE_FILE_SCOPE_TRAVERSAL,
        CODE_FILE_SCOPE_SYMLINK_ESCAPE,
        CODE_FILE_SCOPE_CONFLICT,
        CODE_GIT_WORKTREE_UNSUPPORTED,
        CODE_WORKSPACE_MODE_NOT_ENGINEERING,
        CODE_AGENT_BRANCH_NOT_GIT_REPOSITORY,
        CODE_AGENT_BRANCH_BASE_COMMIT_INVALID,
        CODE_AGENT_BRANCH_SNAPSHOT_FAILED,
        CODE_AGENT_BRANCH_WORKSPACE_FAILED,
        CODE_ENV_RECIPE_NOT_FOUND,
        CODE_ENV_RECIPE_INVALID,
        CODE_ENV_NOT_VERIFIED,
        CODE_ENV_FAILED,
        CODE_ENV_DRIFT,
        CODE_ENV_FINGERPRINT_FAILED,
        CODE_ENV_REBASELINE_NOT_ALLOWED,
        CODE_ENV_REBASELINE_NOT_APPLICABLE,
        CODE_SCHEMA_UNSUPPORTED,
        CODE_SELF_ACCEPTANCE_DENIED,
        CODE_OWNER_UNKNOWN,
        CODE_ACCEPTANCE_CLOSED,
        CODE_DELIVERY_SUPERSEDED,
        CODE_DELIVERY_FROZEN,
        CODE_NO_CHANGE_SINCE_REJECTION,
        CODE_OPERATION_NOT_FOUND,
        CODE_TAKEOVER_UNCONFIRMED,
        CODE_PRIMARY_FLOW_REQUIRED,
        CODE_PRIMARY_FLOW_CONFLICT,
        CODE_PRIMARY_FLOW_SCOPE_INVALID,
        CODE_SUB_FLOW_SCOPE_INVALID,
        CODE_SUB_FLOW_CONFLICT,
        CODE_FLOW_BINDING_SUPERSEDED,
        # 036 阶段 4 · 联调 Gate
        CODE_TASKS_NOT_RESOLVED,
        # 0.4.0 · #284 · Task 生命周期（取消 / 拒绝 / 终态）
        CODE_TASKS_REFUSED,
        CODE_TASKS_ALL_CANCELLED,
        CODE_ISSUE_TERMINAL,
        CODE_TASK_TERMINAL,
        CODE_INTEGRATION_GATE_REQUIRED,
        CODE_INTEGRATION_GATE_FAILED,
        CODE_GATE_UNRESOLVED,
        CODE_NOT_INTEGRATOR,
        CODE_REWORK_TARGET_REQUIRED,
        CODE_FLOW_GATE_INVALID,
        CODE_FLOW_BINDING_NOT_FOUND,
        CODE_FLOW_TEMPLATE_NOT_FOUND,
        CODE_FLOW_VERSION_MISMATCH,
        CODE_VERIFIER_REQUIRED,
        CODE_NOT_VERIFIER,
        CODE_SELF_ACCEPTANCE,
        CODE_HUMAN_CONFIRMATION_REQUIRED,
        CODE_HUMAN_OWNER_REQUIRED,
        CODE_REASON_REQUIRED,
        CODE_ALREADY_TERMINAL,
        CODE_INVALID_TRANSITION,
        CODE_HUMAN_AUTHORIZATION_REQUIRED,
        # 0.4.0 · 054 · Issue 级 Review / QA 门禁
        CODE_REVIEWER_UID_REQUIRED,
        CODE_QA_UID_REQUIRED,
        CODE_NOT_REVIEWER,
        CODE_NOT_QA,
        CODE_REVIEW_NOT_PASSED,
        CODE_SELF_REVIEW,
        CODE_SELF_QA,
        # 外部身份只读解析（issuer / tenant / sub → uid）
        CODE_UNKNOWN_ISSUER,
        CODE_TENANT_NOT_ALLOWED,
        CODE_IDENTITY_DISABLED,
        CODE_IDENTITY_NOT_HUMAN,
        CODE_AMBIGUOUS_BINDING,
        CODE_IDENTITY_BINDING_DANGLING,
        CODE_IDENTITY_LEDGER_UNAVAILABLE,
        CODE_IDENTITY_NOT_FOUND,
        # 0.7.1 · #442 · identity attributes（M6）：source 冲突 409 / HTTP override 403
        CODE_ATTRIBUTE_SOURCE_CONFLICT,
        CODE_PLATFORM_ADMIN_REQUIRED,
        # #93a · 智能体自助注册（issuer 断言 → 原子 identity/mapping + bootstrap）
        CODE_ENROLLMENT_NOT_CONFIGURED,
        CODE_INVALID_ASSERTION,
        CODE_ASSERTION_REPLAYED,
        CODE_ENROLLMENT_MAPPING_REVOKED,
        CODE_ENROLLMENT_NOT_AGENT,
        CODE_ENROLLMENT_HANDLE_CONFLICT,
        # #28 P1b · 归属运行时 gate（403 一档）
        *OWNERSHIP_CODES,
        CODE_PERMISSION_DENIED,
        # #28 P2a · 归属请求 / 确认 / 拒绝（400 / 403 / 404 / 409 / 410）
        CODE_OWNERSHIP_EXISTS,
        CODE_REQUEST_NOT_FOUND,
        CODE_REQUEST_EXPIRED,
        CODE_NOT_TARGET_OWNER,
        CODE_ALREADY_DECIDED,
        CODE_NOT_OWNER,
        CODE_INVALID_TARGET_OWNER,
        CODE_IDEMPOTENCY_KEY_REQUIRED,
        # #28 P3 · 归属写路径的条件更新（CAS）失败（409）：读到的那一版在写之前
        # 被别的事务改掉了。与 P2a 的 ``ownership_exists``（业务前置没满足）分档
        # —— 这个重试就可能过，那个得先撤销。
        CODE_REVISION_CONFLICT,
        # #51 P5a · 授权级（403）与身份维度（400）
        *GRANT_CODES,
        *ACTING_AS_CODES,
        # #51 P5b · owner 自管授权：越权授予（403）+ 缺版本号（400）
        CODE_GRANT_EXCEEDS_OWNER,
        CODE_EXPECTED_REVISION_REQUIRED,
        CODE_FORBIDDEN,
        # #110b · owner-tier 项目动作审批请求
        CODE_APPROVAL_NOT_FOUND,
        CODE_APPROVAL_EXPIRED,
        CODE_APPROVAL_ALREADY_DECIDED,
        CODE_APPROVAL_DECIDER_UNAVAILABLE,
        CODE_APPROVAL_EXECUTION_FAILED,
        CODE_SELF_APPROVAL,
        # #128 · 项目成员管理
        CODE_MEMBER_NOT_FOUND,
        CODE_INVALID_ROLE,
        # #149 · 成员写路径身份标识解析（400 一档；identity_disabled 复用外部身份解析码）
        CODE_IDENTITY_UNKNOWN,
        CODE_IDENTITY_AMBIGUOUS,
        CODE_IDENTITY_RESOLUTION_FAILED,
        CODE_LAST_OWNER,
        CODE_SELF_ESCALATION,
        CODE_GRANT_TO_SUB_AGENT,
        CODE_PENDING_HUMAN_APPROVAL,
        CODE_ROLE_EXCEEDS_OWNER,
        # 0.5.0 · #317 4B · 内核事件订阅
        CODE_SUBSCRIPTION_NOT_FOUND,
        CODE_SUBSCRIPTION_MODE_IMMUTABLE,
        CODE_SUBSCRIPTION_ACCESS_DENIED,
        CODE_WAKE_OWNER_REQUIRED,
        CODE_WAKE_REQUIRES_AGENT,
        CODE_INVALID_EVENT_TYPES,
        CODE_INVALID_FILTERS,
    }
)

#: 已记账的漂移：本服务会发、但契约 ``Error.code`` enum 里**还没有**的码。
#: 契约是真源且本批禁止改它 ⇒ 漂移显式登记在案（测试拿它当唯一豁免）。
CONTRACT_DRIFT_CODES: frozenset[str] = frozenset(
    {CODE_NOT_IMPLEMENTED, CODE_IDEMPOTENCY_IN_PROGRESS}
)

#: 本项目角色不足 ⇒ 403；非成员 ⇒ 同样对外 403 语义，但 HTTP 上统一 404。
_FORBIDDEN_CODES = frozenset({CODE_FORBIDDEN_PROJECT, CODE_FORBIDDEN_ROLE})


@dataclass(frozen=True)
class ApiError(Exception):
    """一次拒绝：HTTP 状态 + 稳定 code + 机器可读 details。

    ``http_status`` 与 ``audit_status`` 分开：对外 404 的探测防护，不能在审计里
    也写成 404 —— 否则「某人反复打某个不存在的项目」与「某人反复探测别人的项目」
    在账本上长得一模一样（设计 §4.3「每次拒绝都要说明是哪一级失败」）。

    ``details`` 会进响应体，因此**必须是「不泄露存在性」的那一份**；
    真实原因放在 :attr:`audit_details`（只落审计）。
    """

    code: str
    message: str = ""
    http_status: int = 400
    details: dict[str, Any] = field(default_factory=dict)
    retryable: bool = False
    audit_status: int = 0
    audit_details: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:  # dataclass(frozen=True) 下用 object.__setattr__
        if self.code not in ENVELOPE_CODES:
            raise ValueError(f"未登记的 code：{self.code!r}（先加进 ENVELOPE_CODES 与 api-v1.yaml）")
        if not self.audit_status:
            object.__setattr__(self, "audit_status", self.http_status)
        if not self.message:
            object.__setattr__(self, "message", _DEFAULT_MESSAGES.get(self.code, self.code))
        object.__setattr__(self, "details", dict(self.details or {}))
        object.__setattr__(self, "audit_details", dict(self.audit_details or {}))

    def envelope(self, request_id: str) -> dict[str, Any]:
        body: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "request_id": request_id,
            "retryable": bool(self.retryable),
        }
        if self.details:
            body["details"] = dict(self.details)
        return body


_DEFAULT_MESSAGES: dict[str, str] = {
    CODE_UNAUTHORIZED: "credential missing or not recognized",
    CODE_TOKEN_EXPIRED: "credential expired; mint a new key",
    CODE_ACCOUNT_DISABLED: "account is not active",
    CODE_FORBIDDEN_PROJECT: "not a member of this project",
    CODE_FORBIDDEN_ROLE: "project role is below the required level",
    CODE_PROJECT_NOT_FOUND: "project not found",
    CODE_ISSUE_BATCH_COUNT_MISMATCH: "issue count changed; re-read the project before deleting",
    CODE_TASK_HAS_DELIVERY: "issue has delivery evidence and can only be archived",
    CODE_CROSS_PROJECT_MOVE_UNSUPPORTED: "moving a task across projects is not supported",
    CODE_TASK_HAS_ACTIVE_CLAIM: "task has an active claim; release or reassign it before moving",
    CODE_TASK_HAS_DEPENDENCIES: "move would create cross-issue dependencies; pass drop_dependencies=true or clear them first",
    CODE_TASK_KEY_CONFLICT: "task_key is already used by another task",
    CODE_PROJECT_NOT_EMPTY: "project still has issues; delete them before deleting the project",
    CODE_STORY_NOT_FOUND: "story not found",
    CODE_TASK_NOT_FOUND: "task not found",
    # 0.5.3 · #401：Phase 不存在（PATCH /v1/phases/{phaseId}）
    CODE_PHASE_NOT_FOUND: "phase not found",
    CODE_INTERNAL_ERROR: "internal error",
    # 036 阶段 4 · 联调 Gate
    CODE_TASKS_NOT_RESOLVED: "not every task is resolved yet",
    CODE_INTEGRATION_GATE_REQUIRED: "declared integration gate has no decision yet",
    CODE_INTEGRATION_GATE_FAILED: "latest integration gate decision is rework",
    CODE_GATE_UNRESOLVED: "gate declarations of the bound flow version cannot be resolved",
    CODE_NOT_INTEGRATOR: "only the flow integrator may decide this gate",
    CODE_REWORK_TARGET_REQUIRED: "rework requires at least one target task or phase",
    CODE_FLOW_GATE_INVALID: "gate decision is malformed",
    CODE_FLOW_BINDING_NOT_FOUND: "flow binding not found for this issue",
    CODE_INVALID_ARGUMENT: "invalid argument",
    # 0.3.0 · S2b2 · branch + worktree + file_scope
    CODE_AGENT_BRANCH_NOT_FOUND: "agent branch not found",
    # 0.3.0 · S2c2 · run 指令消息 + 分支干预
    CODE_RUN_NOT_ACTIVE: "run is terminal; it no longer accepts instruction messages",
    CODE_MESSAGE_SECRET_DETECTED: "message body matches a secret / credential pattern",
    CODE_MESSAGE_NOT_DELIVERED: "only delivered messages may be acknowledged",
    CODE_BRANCH_NOT_ACTIVE: "agent branch is terminal; no further intervention is possible",
    CODE_BRANCH_NO_ACTIVE_RUN: "agent branch has no operable run",
    # 0.3.0 · S2d1 · 结构化 handoff manifest
    CODE_HANDOFF_MANIFEST_INVALID: "handoff manifest is missing required fields or malformed",
    CODE_HANDOFF_SECRET_DETECTED: "handoff manifest matches a secret / credential pattern",
    CODE_HANDOFF_RUN_NOT_SUCCEEDED: "run has not succeeded; a handoff requires a successful execution",
    CODE_HANDOFF_NOT_CURRENT_RUN: "run is not the branch current run",
    CODE_HANDOFF_COMMIT_MISMATCH: "base_commit or snapshot_commit does not match the branch frozen value",
    CODE_HANDOFF_HEAD_COMMIT_MISMATCH: "head_commit is not the worktree current commit",
    CODE_HANDOFF_PATCH_DIGEST_MISMATCH: "patch_digest does not match snapshot_commit..head_commit",
    # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工
    CODE_ACCEPTANCE_ALREADY_OPEN: "this delivery already has an open acceptance task",
    CODE_ACCEPTANCE_STALE: "handoff head or patch_digest changed; the acceptance is stale",
    CODE_SELF_ACCEPTANCE_FORBIDDEN: "the producer run cannot be the acceptance assignee or reviewer",
    CODE_NOT_ACCEPTANCE_ASSIGNEE: "only the acceptance assignee or a solo branch owner may review",
    CODE_HANDOFF_MISSING: "the branch has no valid handoff to accept",
    CODE_REWORK_NOT_ALLOWED: "rework is only allowed after a rejection (changes_requested)",
    # 0.3.0 · S2e1 · rebase 合回
    CODE_ACCEPTANCE_REQUIRED: "the branch requires a passing acceptance before it can be merged",
    CODE_MERGE_NOT_ALLOWED: "only the branch owner, its parent run, or an authorized merger run may merge",
    CODE_MERGE_CONFLICT: "the rebase conflicts with the target branch; resolve and retry",
    CODE_MERGE_FAILED: "the rebase merge failed; the target branch is unchanged",
    CODE_REVALIDATION_REQUIRED: "the target branch moved after acceptance; post-rebase verification is required",
    CODE_FILE_SCOPE_INVALID: "file_scope is malformed",
    CODE_FILE_SCOPE_ABSOLUTE_PATH: "file_scope accepts POSIX relative paths only",
    CODE_FILE_SCOPE_TRAVERSAL: "file_scope must not contain .. segments",
    CODE_FILE_SCOPE_SYMLINK_ESCAPE: "file_scope escapes the repository root through a symlink",
    CODE_FILE_SCOPE_CONFLICT: "file_scope overlaps another active branch in this project",
    CODE_GIT_WORKTREE_UNSUPPORTED: "git worktree is unavailable; upgrade git (no fallback)",
    CODE_WORKSPACE_MODE_NOT_ENGINEERING: "project is not an engineering project with a git checkout",
    CODE_AGENT_BRANCH_NOT_GIT_REPOSITORY: "project checkout is not a git repository",
    CODE_AGENT_BRANCH_BASE_COMMIT_INVALID: "base_commit is not a valid commit",
    CODE_AGENT_BRANCH_SNAPSHOT_FAILED: "failed to create the branch snapshot commit",
    CODE_AGENT_BRANCH_WORKSPACE_FAILED: "failed to create the branch worktree",
    CODE_INVALID_CURSOR: "cursor is malformed or belongs to another query",
    CODE_OFFSET_NOT_SUPPORTED: "offset pagination is forbidden; use keyset cursor",
    CODE_DELIVERY_NOT_FOUND: "delivery not found",
    CODE_ACCEPTANCE_NOT_FOUND: "acceptance not found",
    CODE_SELF_ACCEPTANCE_DENIED: "acceptance must be independent of the submitter",
    CODE_OWNER_UNKNOWN: "credential has no registered owner (owner_uid); mint the key with --owner-uid",
    CODE_ACCEPTANCE_CLOSED: "this acceptance is already decided or superseded",
    CODE_DELIVERY_SUPERSEDED: "this delivery has been superseded by a newer delivery",
    CODE_DELIVERY_FROZEN: "delivery is awaiting acceptance; its write is frozen",
    CODE_NO_CHANGE_SINCE_REJECTION: "content unchanged since it was rejected",
    # 0.3.0 · S2f · Story 解绑 / 归档切换守卫
    CODE_STORY_BINDING_OWNED_BY_SESSION: "child runs and branches cannot unbind or archive a session-owned story binding",
    CODE_STORY_NOT_RESOLVED: "the story is not resolved yet; archiving requires a resolved story",
    CODE_STORY_BINDING_NOT_FOUND: "story / session binding not found",
    CODE_CONFIRM_ARCHIVE_REQUIRED: "archiving a non-done story requires confirm_archive=true",
    CODE_OPERATION_NOT_FOUND: "no completed operation for this key",
    # 外部身份只读解析（未开通不是错误：它在 200 的 status=never_provisioned 里）
    CODE_UNKNOWN_ISSUER: "issuer is not registered for identity lookup",
    CODE_TENANT_NOT_ALLOWED: "tenant is not registered under this issuer",
    CODE_IDENTITY_DISABLED: "the resolved identity is disabled",
    CODE_IDENTITY_NOT_HUMAN: "the resolved identity is not a human",
    CODE_AMBIGUOUS_BINDING: "this external identity is claimed by more than one uid",
    CODE_IDENTITY_BINDING_DANGLING: "a binding points at an unknown uid",
    CODE_IDENTITY_LEDGER_UNAVAILABLE: "identity ledger is unreadable",
    CODE_IDENTITY_NOT_FOUND: "identity not found",
    CODE_ATTRIBUTE_SOURCE_CONFLICT: "the attempted source has lower priority than the current value source",
    CODE_PLATFORM_ADMIN_REQUIRED: "platform-admin override is only available through the in-process CLI",
    # #149 · 成员写路径身份标识解析（绝不伪装成 member_not_found）
    CODE_IDENTITY_UNKNOWN: "this identity identifier does not resolve to any known account",
    CODE_IDENTITY_AMBIGUOUS: "this identity identifier resolves to more than one uid",
    CODE_IDENTITY_RESOLUTION_FAILED: "identity resolution failed; retry or repair the ledger",
    # #93a · 智能体自助注册
    CODE_ENROLLMENT_NOT_CONFIGURED: "agent enrollment is not configured on this server",
    CODE_INVALID_ASSERTION: "issuer assertion is malformed or its claims are invalid",
    CODE_ASSERTION_REPLAYED: "issuer assertion was already used",
    CODE_ENROLLMENT_MAPPING_REVOKED: "this enrollment mapping was revoked; do not revive it",
    CODE_ENROLLMENT_NOT_AGENT: "this enrollment mapping does not point at an agent identity",
    CODE_ENROLLMENT_HANDLE_CONFLICT: "the requested handle is already taken",
    # #28 P1b · 归属运行时 gate
    CODE_AGENT_NOT_BOUND: "agent has no ownership binding; ask the owner to confirm one",
    CODE_BINDING_REVOKED: "agent ownership was revoked; re-confirm the binding",
    CODE_AUTHZ_STALE: "credential predates the current ownership revision; mint a new key",
    CODE_OWNER_MISMATCH: "the binding owner and the credential owner disagree; mint a new key",
    CODE_OWNER_INACTIVE: "the agent's owner is missing or not active",
    CODE_PERMISSION_DENIED: "the agent is not granted this scope",
    # #28 P2a · 归属请求 / 确认 / 拒绝（message 只描述「怎么办」，不含任何 uid / token）
    CODE_OWNERSHIP_EXISTS: "this agent already has an active owner; revoke before rebinding",
    CODE_REQUEST_NOT_FOUND: "ownership request not found",
    CODE_REQUEST_EXPIRED: "ownership request expired; request again",
    CODE_NOT_TARGET_OWNER: "only the target owner may act on this ownership request",
    CODE_ALREADY_DECIDED: "this ownership request is already decided",
    CODE_NOT_OWNER: "only the bound owner may read or change this agent",
    CODE_INVALID_TARGET_OWNER: "target_owner_uid must be an active human account",
    CODE_IDEMPOTENCY_KEY_REQUIRED: "Idempotency-Key header is required for ownership requests",
    CODE_REVISION_CONFLICT: "the binding changed while you were acting on it; re-read it and retry",
    # #51 P5b · owner 自管授权
    CODE_GRANT_EXCEEDS_OWNER: (
        "a requested scope exceeds your own project role; raise your role or drop the scope"
    ),
    CODE_EXPECTED_REVISION_REQUIRED: "expected_revision is required and must be an integer",
    CODE_FORBIDDEN: "this credential may not perform this action",
    CODE_SCHEMA_UNSUPPORTED: (
        "flow.db schema is below the supported upgrade baseline; "
        "upgrade to 0.2.0 first, then upgrade to the current version"
    ),
    # #110b · owner-tier 项目动作审批请求
    CODE_APPROVAL_NOT_FOUND: "approval request not found",
    CODE_APPROVAL_EXPIRED: "approval request expired; submit a new request",
    CODE_APPROVAL_ALREADY_DECIDED: "approval request already has a conflicting decision",
    CODE_APPROVAL_DECIDER_UNAVAILABLE: "no active human project owner is available to decide",
    CODE_APPROVAL_EXECUTION_FAILED: "approved action failed to execute; no change was applied",
    CODE_SELF_APPROVAL: "the requester may not decide their own approval request",
    CODE_ROLE_EXCEEDS_OWNER: (
        "the requested project role exceeds the agent owner's role in this project"
    ),
    # 0.5.0 · #317 4B · 内核事件订阅
    CODE_SUBSCRIPTION_NOT_FOUND: "event subscription not found",
    CODE_SUBSCRIPTION_MODE_IMMUTABLE: "mode / subscriber_uid / project_id are immutable after creation",
    CODE_SUBSCRIPTION_ACCESS_DENIED: "subscriber is not an active member of this project",
    CODE_WAKE_OWNER_REQUIRED: "wake subscriptions may only be created or managed by the subscriber's human owner",
    CODE_WAKE_REQUIRES_AGENT: "mode=wake requires an agent or app subscriber (humans have no host)",
    CODE_INVALID_EVENT_TYPES: "event_types is malformed or out of range",
    CODE_INVALID_FILTERS: "filters is malformed or out of range",
}


# ── 构造器（调用点只表达「发生了什么」，状态映射集中在这里）──────────────

def unauthorized(reason: str, *, status: int = 401) -> ApiError:
    """凭据不成立。``reason`` 进 details，**不进** message（避免泄露线索）。"""
    return ApiError(
        code=CODE_UNAUTHORIZED,
        http_status=status,
        details={"reason": reason},
        retryable=False,
    )


def account_disabled(reason: str = "account_disabled") -> ApiError:
    return ApiError(code=CODE_ACCOUNT_DISABLED, http_status=401, details={"reason": reason})


def token_expired(reason: str = "expired") -> ApiError:
    return ApiError(code=CODE_TOKEN_EXPIRED, http_status=401, details={"reason": reason})


def project_hidden(
    reason: str, *, level: str = "project_authorized", project_id: str = ""
) -> ApiError:
    """项目不可见 ⇒ **对外 404**，审计记 403（设计 §4.3 + 契约 NotFound 说明）。

    🔴 响应体对「不存在」与「无权」**逐字相同**（``details.reason = "not_visible"``）：
    真实原因只进 ``audit_details``，否则客户端能靠 details 差异探出项目是否存在。

    ``project_id`` 只进 ``audit_details``（拒绝账本按项目聚合时要这一格）；它同时
    出现在响应体里会泄露「这个 id 存在」，所以**不**进 ``details``。
    """
    return ApiError(
        code=CODE_PROJECT_NOT_FOUND,
        http_status=404,
        audit_status=403,
        details={"reason": "not_visible"},
        audit_details={"reason": reason, "failed_level": level, "project_id": project_id},
    )


def forbidden_role(
    reason: str = CODE_FORBIDDEN_ROLE,
    *,
    level: str = "project_authorized",
    project_id: str = "",
    details: dict[str, Any] | None = None,
) -> ApiError:
    """**成员但角色不足** ⇒ 403 ``forbidden_role``（不是 404）。

    与 :func:`project_hidden` 的分界是「调用方知不知道这个项目存在」：

    - 非成员 ⇒ 404 —— 404 保护的是「这个项目存不存在」这条信息；
    - 成员但角色不足 ⇒ **403** —— 他本来就是成员，项目存在这件事他早就知道，
      再回 404 只会让他以为打错了 id（anti-enumeration 挡的是**非成员**）。

    设计 §4.3「每次拒绝都要说明是哪一级失败，错误码不可复用」也要求这一级有自己的
    码：``forbidden_role`` 不能被 404 吞掉（那样审计与客户端都分不清「不是成员」
    与「角色不够」）。

    与 :func:`project_hidden` 一样，真实原因与 ``project_id`` 走 ``audit_details``
    （拒绝账本按项目聚合要用），``details`` 里给客户端的是「你缺的是角色」这一层事实。
    """
    return ApiError(
        code=CODE_FORBIDDEN_ROLE,
        http_status=403,
        details=dict(details or {"reason": reason, "failed_level": level}),
        audit_details={"reason": reason, "failed_level": level, "project_id": project_id},
    )


def ownership_denied(
    reason: str,
    *,
    level: str = "ownership",
    details: dict[str, Any] | None = None,
) -> ApiError:
    """**归属层面**的拒绝 ⇒ 403（不是 404，也不是 401）。

    为什么是 403：调用方已经通过认证 —— 拒的理由是「你归谁 / 归属还有效吗 /
    你的凭据是不是当前那一版」，都属于**调用方自己的状态**，没有别人的信息可保护；
    用 404 只会让他以为 URL 写错了，用 401 会让他以为是凭据错了去重试换票。

    ``code`` 就是**稳定原因本身**（``agent_not_bound`` / ``binding_revoked`` /
    ``authz_stale`` / ``owner_mismatch`` / ``owner_inactive``）—— 客户端按 code
    分支即可，不需要读文案；``details.failed_level`` 说明卡在哪一级。
    """
    body: dict[str, Any] = {"reason": reason, "failed_level": level}
    for key, value in (details or {}).items():
        body.setdefault(key, value)
    return ApiError(code=reason, http_status=403, details=body)


def grant_denied(
    code: str,
    *,
    level: str = "grant",
    details: dict[str, Any] | None = None,
) -> ApiError:
    """**授权级**的拒绝 ⇒ 403（``grant_missing`` / ``owner_forbidden_role``）。

    为什么是 403 而不是 404：调用方已经是这个项目的成员（项目级在它之后判），
    隐藏项目这一层已经没有意义；而 401 会让客户端去换票重试 —— 换票不会多出授权。
    两个码刻意分开：``grant_missing`` 的下一步是「让 owner 给授权」，
    ``owner_forbidden_role`` 的下一步是「让 owner 在项目里提角色」。
    """
    body: dict[str, Any] = {"reason": code, "failed_level": level}
    for key, value in (details or {}).items():
        body.setdefault(key, value)
    return ApiError(code=code, http_status=403, details=body)


def acting_as_denied(
    code: str,
    *,
    level: str = "grant",
    details: dict[str, Any] | None = None,
) -> ApiError:
    """**身份维度的参数错** ⇒ 400（``invalid_acting_as`` / ``acting_as_not_supported``）。

    400 而不是 403：请求里那个 header 的值 / 用法本身不成立，换个凭据也一样错。
    客户端要改的是请求，不是权限。
    """
    body: dict[str, Any] = {"reason": code, "failed_level": level}
    for key, value in (details or {}).items():
        body.setdefault(key, value)
    return ApiError(code=code, http_status=400, details=body)


def grant_exceeds_owner(scope: str) -> ApiError:
    """**设置期**越权授予 ⇒ 403 ``grant_exceeds_owner``（#51 P5b）。

    与 :func:`grant_denied` 的两条运行时码不同档：那两条说的是「智能体这次调用做不了」
    （授权没给 / owner 角色不够），这一条说的是「**你自己**都没资格把这项写进账本」——
    请求在写入那一刻就被拒，账本一个字节都没动。

    ``details.scope`` 带上**越权的那一个作用域**：客户端要改的是清单里的某一项，
    只回 code 会让它挨个试。
    """
    return ApiError(
        code=CODE_GRANT_EXCEEDS_OWNER,
        http_status=403,
        details={"reason": CODE_GRANT_EXCEEDS_OWNER, "scope": str(scope or "")},
    )


def expected_revision_required() -> ApiError:
    """请求体缺 ``expected_revision``（或不是整数）⇒ 400（#51 P5b）。

    为什么单独一个码而不是 ``invalid_argument``：这是 PUT 授权的**必填并发前提**，
    客户端漏了它就没有丢失更新防护。给它稳定码，SDK 才能把「补上 revision 再发」
    这条修复建议直接挂在错误上。
    """
    return ApiError(
        code=CODE_EXPECTED_REVISION_REQUIRED,
        http_status=400,
        details={"reason": CODE_EXPECTED_REVISION_REQUIRED},
    )


def acting_as_invalid() -> ApiError:
    """``X-Shepherd-Acting-As`` 取值不认识 ⇒ 400 ``invalid_acting_as``。

    **不回显收到的值**：它是客户端输入，进 message 只会让日志里多一段不可控文本。
    """
    return ApiError(
        code=CODE_INVALID_ACTING_AS,
        http_status=400,
        details={
            "reason": CODE_INVALID_ACTING_AS,
            "allowed": ["self", "owner", "agent:<uid>"],
        },
    )


def acting_as_not_owner() -> ApiError:
    """``X-Shepherd-Acting-As: agent:<uid>`` 的目标不可用 ⇒ 403 ``not_owner``（#393）。

    目标**未知 / 不是智能体 / 不是调用者的 active 绑定 / 绑定已撤销** 一律这一个码：
    分开报等于把「某个 uid 是不是 agent、归谁」变成可探测的查询（与归属读面的
    ``not_owner`` 同一口径，客户端按 code 换凭据或换目标即可）。
    """
    return ApiError(
        code=CODE_NOT_OWNER,
        http_status=403,
        details={"reason": CODE_NOT_OWNER, "failed_level": "ownership"},
    )


def acting_as_not_supported(*, kind: str = "") -> ApiError:
    """身份维度用在了不支持这类主体的凭据上 ⇒ 400 ``acting_as_not_supported``。

    - 人类 / app 带 ``owner``：它们本来就只有自己的身份，允许声明 ``owner`` 等于把
      「这个人是谁」变成请求参数；
    - 智能体带 ``agent:<uid>``：不做 agent → agent（智能体不能声明另一个智能体）。

    ``kind`` 只写进 details（客户端要知道自己是哪一类主体）。
    """
    return ApiError(
        code=CODE_ACTING_AS_NOT_SUPPORTED,
        http_status=400,
        details={"reason": CODE_ACTING_AS_NOT_SUPPORTED, "kind": kind or "unknown"},
    )


def from_ownership_error(exc: BaseException) -> ApiError:
    """``OwnershipError`` 及其子类 ⇒ 403 信封（**唯一**一处翻译）。

    为什么要在**接口层入口**收口：归属层的异常是「领域拒绝」，不是 bug。以前任何
    没被 handler 显式 ``except`` 的领域异常都会落进 ``app.handle`` 的兜底
    ``except Exception`` → **500 internal_error**，客户端完全看不出该怎么办
    （上一轮 ``DELETE /v1/projects/{id}`` 就是这么复现出 500 的）。这里给它们一个
    统一出口：403 + 稳定 ``code``（``OwnershipError.code`` 就是这个码）。

    ``code`` 为空（不该发生）⇒ ``permission_denied``：宁可给一个「没这项授权」的
    稳定码，也不把领域拒绝说成服务端故障。
    """
    code = str(getattr(exc, "code", "") or "").strip()
    return ownership_denied(code or CODE_PERMISSION_DENIED)


def from_ownership_store_error(exc: BaseException) -> ApiError:
    """``identity_ownership.OwnershipError`` ⇒ API 信封（#28 P2a 的稳定映射表）。

    与 :func:`from_ownership_error` 的分工：那一份是**运行时 gate**的结论（一律 403），
    这一份是**归属领域写方法**的失败（``OwnershipStore.request_binding`` /
    ``confirm`` / ``reject``），状态码按「客户端下一步该做什么」分档：

    - ``409`` 已存在 / 已决定 —— 换个人或先撤销，不是重试就能过
    - ``404`` 请求或绑定不存在 —— 去查 id
    - ``410`` 请求过期 —— 重新发起
    - ``403`` 人不对 —— 换凭据
    - ``400`` 参数不成立（含 ``invalid_uid`` / ``invalid_ttl`` / 授权清单类拒绝）

    🔴 **message 不搬运领域文案**：``OwnershipError.message`` 里有 uid / owner 原文，
    照抄进响应就是身份泄露。这里只用 :data:`_DEFAULT_MESSAGES` 的静态文案，
    机器事实走 ``details.reason``（就是领域层的稳定 code）。
    未登记的码不猜：落 ``500 internal_error`` 并点名字面量，宁可显眼。
    """
    from shepherd import identity_ownership as ownership
    from shepherd.flow import grant_ceiling

    code = str(getattr(exc, "code", "") or "").strip()
    #: 码 → HTTP 状态。键一律取自领域层常量（不在这里另写字面量）。
    status_by_code: dict[str, int] = {
        ownership.CODE_OWNERSHIP_EXISTS: 409,
        ownership.CODE_REQUEST_NOT_FOUND: 404,
        ownership.CODE_REQUEST_EXPIRED: 410,
        ownership.CODE_NOT_TARGET_OWNER: 403,
        ownership.CODE_ALREADY_DECIDED: 409,
        # #28 P3 · 条件更新失败：也是 409（「当前状态与你读到的不一致」），
        # 但与 already_decided 不是一件事 —— 原因进 details.reason，客户端按 code 分支。
        ownership.CODE_REVISION_CONFLICT: 409,
        ownership.CODE_AGENT_NOT_BOUND: 404,
        ownership.CODE_NOT_OWNER: 403,
        ownership.CODE_INVALID_TARGET_OWNER: 400,
        ownership.CODE_INVALID_UID: 400,
        ownership.CODE_INVALID_TTL: 400,
        ownership.CODE_INVALID_ACTOR_KIND: 400,
        ownership.CODE_INVALID_IDEMPOTENCY_KEY: 400,
        # #395 · 默认授权开关的 enabled 不是布尔值（接口层先判一道 400，这是第二道）
        ownership.CODE_INVALID_ENABLED: 400,
        ownership.CODE_UNKNOWN_SCOPE: 400,
        ownership.CODE_SCOPE_NOT_GRANTABLE: 400,
        ownership.CODE_ACTING_AS_MISMATCH: 400,
        # #51 P5b · 越权授予：设置期拒绝，403。真源在 ``flow/grant_ceiling``；
        # 正常路径上接口层自己映射（要带 ``details.scope``），这里登记是防「它从
        # 领域层漏出来」时落进 500。
        grant_ceiling.CODE_GRANT_EXCEEDS_OWNER: 403,
    }
    status = status_by_code.get(code)
    if status is None:
        return internal_error(f"unmapped_ownership_code:{code or 'empty'}")
    if status == 400:
        # 参数形状类：契约只认 ``invalid_argument``，具体原因进 details.reason。
        return ApiError(
            code=CODE_INVALID_ARGUMENT,
            http_status=400,
            details={"reason": code},
        )
    return ApiError(
        code=code,
        http_status=status,
        details={"reason": code},
    )


def story_hidden(reason: str, *, level: str = "project_authorized") -> ApiError:
    """Story 不可见 ⇒ 对外 404（同上：响应体不区分「不存在」与「无权」）。"""
    return ApiError(
        code=CODE_STORY_NOT_FOUND,
        http_status=404,
        audit_status=403,
        details={"reason": "not_visible"},
        audit_details={"reason": reason, "failed_level": level},
    )


def invalid_argument(reason: str, **extra: Any) -> ApiError:
    return ApiError(
        code=CODE_INVALID_ARGUMENT,
        http_status=400,
        details={"reason": reason, **extra},
    )


def identity_not_found() -> ApiError:
    """404：目标身份不在账本里（写接口不创建身份）。真源见 ``identity_store``。"""
    return ApiError(
        code=CODE_IDENTITY_NOT_FOUND,
        http_status=404,
        details={"reason": CODE_IDENTITY_NOT_FOUND},
    )


def project_name_immutable(**extra: Any) -> ApiError:
    """422：``projects.name`` 是**稳定引用键**，本服务不改它（改显示名用 ``display_name``）。

    为什么是 422 而不是 400 ``unknown_body_field``：调用方表达的是**一个真实的意图**
    （给项目改名），错的不是「这个字段不存在」，而是「这个字段**不能改**」——
    两者的下一步完全不同（前者去查字段名，后者去改用 ``display_name``）。
    所以：状态码单列一档（422 = 语义上听得懂但拒绝执行），``code`` 复用
    ``invalid_argument``（契约 enum 里没有独立的 422 码），原因进
    ``details.reason = name_immutable``，并**指名替代字段** ``details.use = display_name``。

    形状：``{code: invalid_argument, details: {reason: name_immutable, use: display_name}}``
    """
    return ApiError(
        code=CODE_INVALID_ARGUMENT,
        http_status=422,
        details={"reason": "name_immutable", "use": "display_name", **extra},
    )


def invalid_cursor(reason: str = "malformed") -> ApiError:
    return ApiError(code=CODE_INVALID_CURSOR, http_status=400, details={"reason": reason})


def offset_not_supported() -> ApiError:
    return ApiError(code=CODE_OFFSET_NOT_SUPPORTED, http_status=400, details={"reason": "offset"})


def unsupported_media_type(reason: str = "content_type") -> ApiError:
    """415：请求体存在（或该操作要求请求体），却不是 ``application/json``。

    code 复用 ``invalid_argument``：契约 enum 里没有独立的 415 码，而写骨架这张卡
    不允许改契约文件 —— 状态码 + ``details.reason`` 已足够让客户端分支。
    """
    return ApiError(
        code=CODE_INVALID_ARGUMENT,
        http_status=415,
        details={"reason": reason, "expected": "application/json"},
    )


def not_implemented(route: str, *, operation: str = "") -> ApiError:
    """501：路由在、动作还没落地（契约里有、实现里没有）。

    🔴 刻意不是 404：404 说「这个路由不存在」，客户端会去改 URL；501 说「服务端
    还没实现这个动作」，客户端会去升级服务端。两者混用等于把「升级」误导成「改错」。
    """
    return ApiError(
        code=CODE_NOT_IMPLEMENTED,
        http_status=501,
        details={"reason": "not_implemented", "route": route, "operation": operation},
        retryable=False,
    )


def method_not_allowed(method: str, *, read_only: bool = True) -> ApiError:
    """方法不被该路径接受：405（不是 404，避免让客户端以为路由写错）。

    ``read_only`` 区分两种现场：读侧「这个版本根本没有写接口」（历史包围场景，
    逐字保持不变），写侧「路由有、只是方法不对」。
    """
    return ApiError(
        code=CODE_INVALID_ARGUMENT,
        http_status=405,
        details={"reason": "method_not_allowed", "method": method, "read_only": read_only},
    )


def operation_not_found(reason: str = "not_found") -> ApiError:
    """404：这个幂等键名下没有「已完成的操作」（没跑过 / 已过 TTL / 不是本主体）。

    三种情形合并成同一个响应：幂等表按 ``(key, subject_uid)`` 划作用域，
    「别人的键」对本次调用方就是不存在 —— 分开说会泄露别人用过哪些键。
    """
    return ApiError(
        code=CODE_OPERATION_NOT_FOUND,
        http_status=404,
        details={"reason": reason},
    )


def internal_error(detail: str = "") -> ApiError:
    return ApiError(
        code=CODE_INTERNAL_ERROR,
        http_status=500,
        details={"reason": detail} if detail else {},
        retryable=True,
    )


def schema_unsupported(details: dict[str, Any] | None = None) -> ApiError:
    """503 ``schema_unsupported``：flow.db 低于升级支持基线 / 无法判定。

    不可重试（``retryable=False``）：重试同一进程同一个库不会变好，运维必须先按
    ``details.upgrade_hint`` 升级（先到 0.2.0 再到当前版本）或人工修复。
    """
    return ApiError(
        code=CODE_SCHEMA_UNSUPPORTED,
        http_status=503,
        details=dict(details or {}),
        retryable=False,
    )


def identity_lookup_error(code: str, *, reason: str = "", status: int) -> ApiError:
    """外部身份只读解析的拒绝信封（``reason`` 进 ``details``，不进 message）.

    ``message`` 用默认文案（见 :data:`_DEFAULT_MESSAGES`）；机器可读的原因只放
    ``details.reason`` —— 与其余 code 同一纪律：客户端按 code 分支，不匹配文案。
    """
    details: dict[str, Any] = {"reason": reason} if reason else {}
    return ApiError(code=code, http_status=status, details=details)


def from_subject_code(code: str, *, level: str, project_id: str = "") -> ApiError:
    """把 ``flow/subjects`` 的四级判定码翻成 API 信封（逐级返回，不合并）。

    ``forbidden_role`` 单独走 403（调用方已是成员 ⇒ 他知道项目存在，没有信息可保护）；
    其余「看不见这个项目」的码仍是 404 ``project_not_found``（不泄露存在性）。
    """
    if code == CODE_ACCOUNT_DISABLED:
        return account_disabled()
    if code == CODE_TOKEN_EXPIRED:
        return token_expired("authz_epoch")
    if code == CODE_FORBIDDEN_ROLE:
        return forbidden_role(code, level=level, project_id=project_id)
    if code in OWNERSHIP_CODES:
        # 归属层：403 + 稳定原因码（调用方按 code 决定下一步，见各码的定义处）
        return ownership_denied(code, level=level)
    if code in GRANT_CODES:
        # #51 P5a 授权层：403 + 稳定原因码。**不能漏这一支** —— 漏了就会落进最后
        # 的 ``unauthorized(...)``，把「授权不够」说成「你凭据有问题」（401）。
        return grant_denied(code, level=level)
    if code in ACTING_AS_CODES:
        # 身份维度的参数错：400（请求形状错，与权限无关）
        return acting_as_denied(code, level=level)
    if code in _FORBIDDEN_CODES:
        return project_hidden(code, level=level, project_id=project_id)
    if code == CODE_PROJECT_NOT_FOUND:
        return project_hidden(code, level=level, project_id=project_id)
    if code == CODE_STORY_NOT_FOUND:
        return story_hidden(code, level=level)
    if code == CODE_TASK_NOT_FOUND:
        return ApiError(code=CODE_TASK_NOT_FOUND, http_status=404)
    return unauthorized(code or "unauthenticated")


__all__ = [
    "CODE_AGENT_NOT_BOUND",
    "CODE_AMBIGUOUS_BINDING",
    "CODE_ACCEPTANCE_CLOSED",
    "CODE_ACCEPTANCE_NOT_FOUND",
    "CODE_ACCOUNT_DISABLED",
    "CODE_ALREADY_CLAIMED",
    "CODE_AUTHZ_STALE",
    "CODE_BINDING_REVOKED",
    "CODE_DELIVERY_NOT_FOUND",
    "CODE_DELIVERY_SUPERSEDED",
    "CODE_DEPENDENCY_UNMET",
    "CODE_ENROLLMENT_HANDLE_CONFLICT",
    "CODE_ENROLLMENT_MAPPING_REVOKED",
    "CODE_ENROLLMENT_NOT_AGENT",
    "CODE_ENROLLMENT_NOT_CONFIGURED",
    "CODE_ASSERTION_REPLAYED",
    "CODE_INVALID_ASSERTION",
    "CODE_FORBIDDEN_PROJECT",
    "CODE_FORBIDDEN_ROLE",
    "CODE_FLOW_GATE_INVALID",
    "CODE_FLOW_BINDING_NOT_FOUND",
    "CODE_FLOW_TEMPLATE_NOT_FOUND",
    "CODE_FLOW_VERSION_MISMATCH",
    "CODE_VERIFIER_REQUIRED",
    "CODE_NOT_VERIFIER",
    "CODE_SELF_ACCEPTANCE",
    "CODE_HUMAN_CONFIRMATION_REQUIRED",
    "CODE_HUMAN_OWNER_REQUIRED",
    "CODE_REASON_REQUIRED",
    "CODE_ALREADY_TERMINAL",
    "CODE_INVALID_TRANSITION",
    "CODE_HUMAN_AUTHORIZATION_REQUIRED",
    "CODE_REVIEWER_UID_REQUIRED",
    "CODE_QA_UID_REQUIRED",
    "CODE_NOT_REVIEWER",
    "CODE_NOT_QA",
    "CODE_REVIEW_NOT_PASSED",
    "CODE_SELF_REVIEW",
    "CODE_SELF_QA",
    "CODE_IDENTITY_BINDING_DANGLING",
    "CODE_IDENTITY_DISABLED",
    "CODE_IDENTITY_AMBIGUOUS",
    "CODE_IDENTITY_LEDGER_UNAVAILABLE",
    "CODE_IDENTITY_NOT_HUMAN",
    "CODE_IDENTITY_RESOLUTION_FAILED",
    "CODE_IDENTITY_UNKNOWN",
    "CODE_TENANT_NOT_ALLOWED",
    "CODE_UNKNOWN_ISSUER",
    "CODE_IDEMPOTENCY_IN_PROGRESS",
    "CODE_IDEMPOTENCY_MISMATCH",
    "CODE_INTERNAL_ERROR",
    "CODE_GATE_UNRESOLVED",
    "CODE_INTEGRATION_GATE_FAILED",
    "CODE_INTEGRATION_GATE_REQUIRED",
    "CODE_INVALID_ARGUMENT",
    "CODE_INVALID_CURSOR",
    "CODE_LEASE_EXPIRED",
    "CODE_NO_ACTIVE_CLAIM",
    "CODE_NOT_IMPLEMENTED",
    "CODE_NOT_INTEGRATOR",
    "CODE_NOT_TASK_RESPONSIBLE",
    "CODE_OFFSET_NOT_SUPPORTED",
    "CODE_OWNER_INACTIVE",
    "CODE_OWNER_MISMATCH",
    "CODE_PERMISSION_DENIED",
    "CODE_SCHEMA_UNSUPPORTED",
    "CODE_OPERATION_NOT_FOUND",
    "CODE_PROJECT_NOT_FOUND",
    "CODE_REWORK_TARGET_REQUIRED",
    "CODE_STALE_FENCE",
    "CODE_SPRINT_CLOSED",
    "CODE_SPRINT_CONFLICT",
    "CODE_SPRINT_DISABLED",
    "CODE_SPRINT_HAS_OPEN_ISSUES",
    "CODE_SPRINT_NOT_FOUND",
    "CODE_SPRINT_STATE_CONFLICT",
    "CODE_STORY_NOT_FOUND",
    "CODE_TASK_NOT_FOUND",
    "CODE_TASKS_NOT_RESOLVED",
    "CODE_TOKEN_EXPIRED",
    "CODE_UNAUTHORIZED",
    "CODE_VERSION_CONFLICT",
    "CODE_ISSUE_BATCH_COUNT_MISMATCH",
    "CODE_TASK_HAS_DELIVERY",
    "CODE_CROSS_PROJECT_MOVE_UNSUPPORTED",
    "CODE_TASK_HAS_ACTIVE_CLAIM",
    "CODE_TASK_HAS_DEPENDENCIES",
    "CODE_TASK_KEY_CONFLICT",
    "CODE_PROJECT_NOT_EMPTY",
    "CODE_ALREADY_DECIDED",
    "CODE_EXPECTED_REVISION_REQUIRED",
    "CODE_FORBIDDEN",
    "CODE_GRANT_EXCEEDS_OWNER",
    "CODE_IDEMPOTENCY_KEY_REQUIRED",
    "CODE_INVALID_TARGET_OWNER",
    "CODE_NOT_OWNER",
    "CODE_NOT_TARGET_OWNER",
    "CODE_OWNERSHIP_EXISTS",
    "CODE_REQUEST_EXPIRED",
    "CODE_REQUEST_NOT_FOUND",
    "CODE_REVISION_CONFLICT",
    # #51 P5a · 授权级（403）+ 身份维度（400）
    "ACTING_AS_CODES",
    "CODE_ACTING_AS_NOT_SUPPORTED",
    "CODE_GRANT_MISSING",
    "CODE_INVALID_ACTING_AS",
    "CODE_OWNER_FORBIDDEN_ROLE",
    "GRANT_CODES",
    "CONTRACT_DRIFT_CODES",
    "ENVELOPE_CODES",
    "OWNERSHIP_CODES",
    "REASON_INVALID_INCLUDE_REVOKED",
    "REASON_OWNER_UID_MISMATCH",
    "ApiError",
    "account_disabled",
    "acting_as_denied",
    "acting_as_invalid",
    "acting_as_not_owner",
    "acting_as_not_supported",
    "expected_revision_required",
    "forbidden_role",
    "grant_denied",
    "grant_exceeds_owner",
    "from_ownership_error",
    "from_ownership_store_error",
    "from_subject_code",
    "identity_lookup_error",
    "identity_not_found",
    "internal_error",
    "invalid_argument",
    "invalid_cursor",
    "method_not_allowed",
    "not_implemented",
    "offset_not_supported",
    "operation_not_found",
    "ownership_denied",
    "project_hidden",
    "project_name_immutable",
    "schema_unsupported",
    "story_hidden",
    "token_expired",
    "unauthorized",
]
