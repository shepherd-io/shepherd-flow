"""契约 ↔ 实现一致性 · 写侧（批次 A 骨架 + B claims + C run + D 交付验收 + E 改派/查询
+ 指派三态补齐：decline）。

真源只有一个：``docs/contracts/api-v1.yaml``（每个操作一条）。本文件把它当**账本**逐条
对账，判据分四层：

1. **每个契约操作都得有归属** —— 要么在实现位（读侧 handler / 已接命令服务的写侧），
   要么登记进 :data:`PENDING_WRITE_OPS`。两张表都算不到的 ⇒ 红（契约新增操作、
   实现没跟上，**不许静默 skip**）。
2. **清单与差集逐字相等** —— ``PENDING_WRITE_OPS`` 不是注释而是账本：多一个
   （早已实现却没销账）或少一个（契约新加却没登记）都红。
3. **已落地的写操作不再是 501** —— claims 三件（批次 B）+ run 四件（批次 C）
   + 交付 / 建验收 / 落结论三件（批次 D）+ 改派一件（批次 E）+ 拒绝一件（指派三态）
   都真的进了命令服务（拿到业务码），而不是停在占位层。
4. **``/openapi.json`` 与真源逐字同构** —— 服务出去的 JSON 必须与 yaml 解析结果
   **深度相等**（不许手抄第二份，也不许顺手裁剪/补全）。

清单的构成变化：批次 A 的 12 个未实现 = 11 个写 + 幂等结果查询；批次 B 接上 claims
三件后剩 9 个；批次 C 接上 run 四件后剩 5 个；批次 D 接上交付 / 验收三件后剩 2 个；
批次 E 接上改派 + 幂等结果查询后剩 **0 个**。指派三态补齐再 +1 个契约操作
（``POST /v1/tasks/{taskId}/decline``）并同批落地 ⇒ 契约全覆盖，
占位表仍为空。
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
import yaml
from _api_world import AUDIENCE, World

from shepherd.api import app as app_module
from shepherd.api import errors
from shepherd.api.app import Config

#: 🔴 未实现清单（显式账本）。差集与它必须**逐字相等**：
#: 契约新加操作 ⇒ 这里少一条 ⇒ 红；实现已接上 ⇒ 这里多一条 ⇒ 也红。
#: 批次 E 之后为空集：契约里的每个操作都有实现位（指派三态补齐再加一个 decline）。
#: 0.7.1 · #442 M6 已销账：identity attributes 两条操作已进实现账本（空集）。
PENDING_WRITE_OPS: frozenset[str] = frozenset()

#: 批次 B **已销账**的 claims 三件 + 批次 C **已销账**的 run 四件 + 批次 D
#: **已销账**的交付 / 建验收 / 落结论三件 + 批次 E **已销账**的改派
#: + 指派三态补齐的拒绝一件。它们必须出现在
#: :func:`shepherd.api.app.served_operations` 里，且不能再出现在 ``PENDING_WRITE_OPS``。
IMPLEMENTED_WRITE_OPS: frozenset[str] = frozenset(
    {
        "POST /v1/projects/{projectId}/issues",
        # Issue 编辑（#43 + #47）：改 title / content / type（PATCH，developer 档）
        "PATCH /v1/issues/{issueId}",
        "POST /v1/tasks/{taskId}/claims",
        "DELETE /v1/claims/{claimId}",
        "POST /v1/claims/{claimId}/runs",
        "POST /v1/runs/{runId}/heartbeat",
        "POST /v1/runs/{runId}/block",
        "POST /v1/runs/{runId}/stop-request",
        "POST /v1/runs/{runId}/stop-confirm",
        "POST /v1/tasks/{taskId}/deliveries",
        "POST /v1/deliveries/{deliveryId}/acceptances",
        "POST /v1/acceptances/{acceptanceId}/verdict",
        # 036 阶段 4 · 联调 Gate 结论（只追加）
        "POST /v1/issues/{issueId}/flow-bindings/{bindingId}/gates/{gateKey}/decisions",
        # 生命周期基座 · Flow 绑定（固定版本 / 换绑）与生命周期迁移
        "POST /v1/issues/{issueId}/flow-bindings",
        "POST /v1/issues/{issueId}/flow-bindings/{bindingId}/supersede",
        "POST /v1/issues/{issueId}/transitions/{actionKey}",
        # 0.7.0 · #434 M5 · 管理员状态纠错（maintainer+；强制 reason + 审计；不是 reopen）
        "POST /v1/issues/{issueId}/status-corrections",
        # 054 · Issue 级 Review / QA 门禁判定（0.4.0）
        "POST /v1/issues/{issueId}/review",
        "POST /v1/issues/{issueId}/qa",
        # 0.8.3 · #434 M1 · done Issue 事后门禁 verdict 补记（late verdict；只 pass）
        "POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts",
        # Issue 负责人（需求 / 缺陷）：空串 = 撤销指派
        "POST /v1/issues/{issueId}/assign",
        "POST /v1/tasks/{taskId}/reassign",
        "POST /v1/tasks/{taskId}/decline",
        # 项目运行模式（solo / team）：owner 才可改
        "PATCH /v1/projects/{projectId}",
        # 0.4.0 · 卡 7：Issue 级门禁策略覆盖（maintainer；body 带 reason）
        "PATCH /v1/issues/{issueId}/gate-policy",
        # 052 · 项目级 Task 编号 / 必填设置（0.4.0 · #246/#283；maintainer）
        "PATCH /v1/projects/{projectId}/task-settings",
        # 053 · Task 生命周期（0.4.0 · #284）：追加 / 取消 / 拒绝
        "POST /v1/issues/{issueId}/tasks",
        "POST /v1/tasks/{taskId}/cancel",
        "POST /v1/tasks/{taskId}/refuse",
        # 0.6.0 · #411：同项目跨 Issue 移动 Task
        "POST /v1/tasks/{taskId}/move",
        # 0.6.0 · #326：task_key 受审计改号
        "POST /v1/tasks/{taskId}/task-key",
        # 0.4.5 · #362 Task 自完成（assignee 自测完成；复用 progress 收口）
        "POST /v1/tasks/{taskId}/complete",
        # 0.5.3 · #401：Task / Phase 标题编辑（PATCH，If-Match 乐观锁）
        "PATCH /v1/tasks/{taskId}",
        "PATCH /v1/phases/{phaseId}",
        # 项目显示名（042）：改 display_name；name 一律 422 name_immutable
        "POST /v1/projects/{projectId}/rename",
        # 项目清理：批量删 Issue（owner）
        "POST /v1/projects/{projectId}/issues/batch-delete",
        # 项目删除（owner；空项目）
        "DELETE /v1/projects/{projectId}",
        # #386 · 身份昵称（用户自选展示名）
        "PATCH /v1/identities/{uid}",
        # 0.9.1 · #593 · M2 · 身份开通（active human 本人开通 agent 身份）
        "POST /v1/identities",
        # 0.9.1 · #593 · M3 · owner key 端点（铸造 / 重置）
        "POST /v1/agents/{agentUid}/keys",
        "POST /v1/agents/{agentUid}/keys/rotate",
        # 0.7.1 · #442 M6 · identity 全局属性写面（D2 登记的契约草案已销账；
        # 读面 GET 走 `_READ_ROUTES`，在 `served_operations()` 里，不计入本集合）
        "PUT /v1/identities/{uid}/attributes",
        # 项目版本（target version）
        "POST /v1/projects/{projectId}/versions",
        "PATCH /v1/projects/{projectId}/versions/{versionId}",
        "POST /v1/projects/{projectId}/versions/{versionId}/start",
        "POST /v1/projects/{projectId}/versions/{versionId}/archive",
        # 064 · #269 · 版本发布动作（受守卫；权限 version:manage）
        "POST /v1/projects/{projectId}/versions/{versionId}/release",
        "PUT /v1/issues/{issueId}/target-version",
        "DELETE /v1/issues/{issueId}/target-version",
        # 0.7.2 · 迁移 070 · 项目 Sprint（时间承诺轴；§8.5）
        "POST /v1/projects/{projectId}/sprints",
        "PATCH /v1/projects/{projectId}/sprints/{sprintId}",
        "POST /v1/projects/{projectId}/sprints/{sprintId}/start",
        "POST /v1/projects/{projectId}/sprints/{sprintId}/close",
        "PUT /v1/issues/{issueId}/sprint",
        "DELETE /v1/issues/{issueId}/sprint",
        # #28 P2a · 归属请求 / 确认 / 拒绝（申请端点开 bootstrap 例外，其余走完整 gate）
        "POST /v1/agents/{agentUid}/ownership-requests",
        "POST /v1/agent-ownership/requests/{requestId}/confirm",
        "POST /v1/agent-ownership/requests/{requestId}/reject",
        # #28 P2b · 撤销（owner 反查是读侧路由，不进这张写侧清单）
        "DELETE /v1/agents/{agentUid}/ownership",
        # #51 P5b · owner 自管授权（PUT 完整替换）
        "PUT /v1/agents/{agentUid}/ownership/grants",
        # #395 · 默认授权开关（PUT，enabled 布尔）
        "PUT /v1/agents/{agentUid}/ownership/default-authorization",
        # #110b · owner-tier 项目动作审批决定
        "POST /v1/projects/{projectId}/approval-requests/{approvalId}/decision",
        # #128 · 项目成员管理（PUT 添加/改角色、DELETE 撤销）
        "PUT /v1/projects/{projectId}/members/{subjectUid}",
        "DELETE /v1/projects/{projectId}/members/{subjectUid}",
        # 0.3.0 · S2b2 · branch + worktree + file_scope
        "POST /v1/agent-branches",
        # 0.3.0 · S2b3 · branch env recipe（verify / cleanup）
        "POST /v1/agent-branches/{branchId}/env:verify",
        "POST /v1/agent-branches/{branchId}/env:cleanup",
        # 0.3.0 · F1 · env re-baseline（#208）
        "POST /v1/agent-branches/{branchId}/env:rebaseline",
        # 0.3.0 · S1a · agent run 生命周期（create / claim / heartbeat / finish / cancel）
        "POST /v1/agent-runs",
        # 0.3.0 · S2a · route 解析预览（只解析不落库）
        "POST /v1/agent-runs/preview",
        # 0.3.0 · S2b1 · context manifest 预览 / 一次性 attach（write-once）
        "POST /v1/agent-runs/context-manifest:preview",
        "POST /v1/agent-runs/{runId}/context-manifest",
        "POST /v1/agent-runs/{runId}/claim",
        "POST /v1/agent-runs/{runId}/heartbeat",
        "POST /v1/agent-runs/{runId}/attempts/{attemptId}/finish",
        "POST /v1/agent-runs/{runId}/cancel",
        # 0.3.0 · S1b · checkpoint / effect / reconcile / pause / resume
        "POST /v1/agent-runs/{runId}/checkpoints",
        "POST /v1/agent-runs/{runId}/checkpoints/{checkpointId}/verify",
        "POST /v1/agent-runs/{runId}/checkpoints/{checkpointId}/invalidate",
        "POST /v1/agent-runs/{runId}/effects",
        "POST /v1/agent-runs/{runId}/effects/{effectKey}/resolve",
        "POST /v1/agent-runs/{runId}/effects/{effectKey}/reconcile",
        "POST /v1/agent-runs/{runId}/pause",
        "POST /v1/agent-runs/{runId}/resume",
        # 0.3.0 · S2c1 · progress 事件 + wake inbox ack
        "POST /v1/agent-runs/{runId}/progress",
        "POST /v1/agent-runs/{runId}/wake-inbox:ack",
        # 0.3.0 · S2c2 · run 指令消息 + 分支干预
        "POST /v1/agent-runs/{runId}/messages",
        "POST /v1/agent-runs/{runId}/messages:ack",
        # 0.3.0 · S2d1 · 结构化 handoff manifest
        "POST /v1/agent-runs/{runId}/handoff",
        "POST /v1/agent-branches/{branchId}/pause",
        "POST /v1/agent-branches/{branchId}/resume",
        "POST /v1/agent-branches/{branchId}/cancel",
        # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工
        "POST /v1/agent-branches/{branchId}/acceptance-tasks",
        "POST /v1/agent-branches/{branchId}/review",
        "POST /v1/agent-branches/{branchId}/rework",
        # 0.3.0 · S2e1 · rebase 合回
        "POST /v1/agent-branches/{branchId}/merge",
        # 0.3.0 · S2e2 · 分支放弃
        "POST /v1/agent-branches/{branchId}/discard",
        "POST /v1/agent-branches/{branchId}/messages",
        # 0.3.0 · S2f · Story 解绑 / 归档切换守卫
        "POST /v1/stories/{storyId}/switch-request",
        "POST /v1/stories/{storyId}/switch-decision",
        # 0.5.0 · #317 4B · 内核事件订阅定义（创建 / 更新 / 暂停 / 恢复 / 重置游标 / 删除）
        "POST /v1/projects/{projectId}/subscriptions",
        "PATCH /v1/projects/{projectId}/subscriptions/{subscriptionId}",
        "POST /v1/projects/{projectId}/subscriptions/{subscriptionId}/pause",
        "POST /v1/projects/{projectId}/subscriptions/{subscriptionId}/resume",
        "POST /v1/projects/{projectId}/subscriptions/{subscriptionId}/reset-cursor",
        "DELETE /v1/projects/{projectId}/subscriptions/{subscriptionId}",
        # 0.6.0 · #407 M1c · 全局工作流配置（状态目录 / 角色目录 / 迁移策略 / 预设 / 项目绑定）
        "POST /v1/workflow/statuses",
        "PATCH /v1/workflow/statuses/{key}",
        "DELETE /v1/workflow/statuses/{key}",
        "POST /v1/workflow/roles",
        "PATCH /v1/workflow/roles/{key}",
        "DELETE /v1/workflow/roles/{key}",
        "POST /v1/workflow/policies",
        # 0.8.2 · #511 M1：克隆一份全局策略成新策略（源含内置 default）
        "POST /v1/workflow/policies/{policyKey}/clone",
        # 0.8.2 · #511 M2：存量 Issue 重绑到目标策略
        "POST /v1/workflow/policies/{policyKey}/rebind-issues",
        "PATCH /v1/workflow/policies/{policyKey}",
        "PUT /v1/workflow/role-presets/{businessLineKey}/{roleKey}",
        "PUT /v1/projects/{projectId}/workflow-bindings",
        # 0.6.0 · #419 · 项目自定义角色启用选择
        "PUT /v1/projects/{projectId}/workflow-roles/selection",
        # 0.7.0 · #432 M1 · 事件自动化规则配置（创建 / 修改或启停 / 软删）
        "POST /v1/projects/{projectId}/automation-rules",
        "PATCH /v1/projects/{projectId}/automation-rules/{ruleId}",
        "DELETE /v1/projects/{projectId}/automation-rules/{ruleId}",
        # 0.7.1 · #260 M2 · 自定义字段（全局定义写入 / 归档 / 项目字段选择）
        "POST /v1/custom-fields",
        "PATCH /v1/custom-fields/{fieldId}",
        "POST /v1/custom-fields/{fieldId}/archive",
        "PUT /v1/projects/{projectId}/fields/selection",
        # 0.7.1 · #260 M3 · 自定义字段值（Issue / Task 写值 + 清除）
        "PATCH /v1/issues/{issueId}/fields",
        "DELETE /v1/issues/{issueId}/fields/{key}",
        "PATCH /v1/tasks/{taskId}/fields",
        "DELETE /v1/tasks/{taskId}/fields/{key}",
    }
)


def _expected_coverage(path: str | Path | None = None) -> str:
    """覆盖率**从契约文件 + 实现位算**，不写死数字。

    写死 ``"17/19"`` 的那版每接一个批次都要改测试，等于把「覆盖率」变成
    手工维护的注释；这里的分母来自 yaml，分子 = 契约操作 ∩ 实现位，
    契约加一个操作（如 ``GET /v1/ghosts``）数字自己跟。分子与
    ``PENDING_WRITE_OPS`` 的一致性由 :func:`test_contract_coverage_matches_the_pending_ledger`
    单独断言 —— 两个口径分开查，谁也不替谁背书。
    """
    operations = app_module.contract_operations(path)
    covered = operations & app_module.served_operations()
    return f"{len(covered)}/{len(operations)}"


#: 契约外、但实现里**在服务**的读面（历史遗留：状态语义自查表）与公开的契约文档。
#: 两个方向都要留痕：实现多出来的接口，未来必须回填契约或被删除。
UNCONTRACTED_SERVED: frozenset[str] = frozenset(
    {"GET /v1/meta/status-semantics", "GET /openapi.json"}
)

#: 每个待实现操作一条样例请求：``(具体路径, body)``。``body=None`` ⇒ 契约里没有
#: ``requestBody``（本批只校验传输形状，不校验业务字段）。
SAMPLES: dict[str, tuple[str, dict[str, Any] | None]] = {}

#: 已销账的十一个操作各自的「契约合法」样例（用来证明它们**不再是 501**）。
IMPLEMENTED_SAMPLES: dict[str, tuple[str, str, dict[str, Any] | None]] = {
    # 0.7.1 · #442 M6 · identity attributes 写面（样例身份不存在 / body 合法 ⇒
    # 走命令层业务判定，不是 501）
    "PUT /v1/identities/{uid}/attributes": (
        "PUT",
        "/v1/identities/GHSTYA0000000001/attributes",
        {"attributes": {"team": "core"}},
    ),
    # #386 · 身份昵称（样例 uid 不存在 ⇒ 404 identity_not_found，不是 501；
    # 正面语义由 tests/test_api_identity_nickname.py 覆盖）
    "PATCH /v1/identities/{uid}": (
        "PATCH",
        "/v1/identities/GHSTYA0000000001",
        {"nickname": "样例"},
    ),
    # 0.9.1 · #593 · M2 · 身份开通（样例 token 是 agent 凭据 ⇒ 403 kind_not_human，
    # 不是 501；正面语义由 tests/test_api_create_identity.py 覆盖）
    "POST /v1/identities": (
        "POST",
        "/v1/identities",
        {"kind": "agent", "display_name": "样例"},
    ),
    # 0.9.1 · #593 · M3 · owner key 端点（样例 token 是 agent 凭据 ⇒ 403
    # kind_not_human，不是 501；正面语义由 tests/test_api_agent_keys.py 覆盖）
    "POST /v1/agents/{agentUid}/keys": (
        "POST",
        "/v1/agents/AGENTA0000000001/keys",
        {"label": "样例"},
    ),
    "POST /v1/agents/{agentUid}/keys/rotate": (
        "POST",
        "/v1/agents/AGENTA0000000001/keys/rotate",
        {"label": "样例重置"},
    ),
    "POST /v1/projects/{projectId}/issues": (
        "POST",
        "/v1/projects/prj-missing/issues",
        {"title": "样例工作项", "type": "bug"},
    ),
    # Issue 编辑：样例不带 If-Match ⇒ 400 if_match_required（不是 501）；
    # 正面语义（三字段各自可改 / 同值 no-op / 409 / 404 软删 / 403 角色）由
    # tests/test_issue_update.py 覆盖
    "PATCH /v1/issues/{issueId}": (
        "PATCH",
        "/v1/issues/story-missing",
        {"title": "改个标题"},
    ),
    "POST /v1/tasks/{taskId}/claims": (
        "POST",
        "/v1/tasks/task-1/claims",
        {"lease_seconds": 300},
    ),
    "DELETE /v1/claims/{claimId}": (
        "DELETE",
        "/v1/claims/claim-1",
        {"reason": "released"},
    ),
    "POST /v1/claims/{claimId}/runs": (
        "POST",
        "/v1/claims/claim-1/runs",
        {"fence": 2, "branch": "task/task-1a2b3c4d/r-run-1"},
    ),
    "POST /v1/runs/{runId}/heartbeat": ("POST", "/v1/runs/run-1/heartbeat", {"fence": 2}),
    "POST /v1/runs/{runId}/block": (
        "POST",
        "/v1/runs/run-1/block",
        {"fence": 2, "reason": "need-review"},
    ),
    # 契约这一小节没有 requestBody ⇒ 样例的 body 必须是 None（空 body 合法）
    "POST /v1/runs/{runId}/stop-request": ("POST", "/v1/runs/run-1/stop-request", None),
    "POST /v1/runs/{runId}/stop-confirm": ("POST", "/v1/runs/run-1/stop-confirm", {"fence": 2}),
    # 批次 D：交付 / 建验收 / 落结论（样例里的 task/delivery/acceptance 都不存在 ⇒ 404，
    # 这一层只证明「不是 501」，业务形状由 test_api_delivery_write.py 正面覆盖）
    "POST /v1/tasks/{taskId}/deliveries": (
        "POST",
        "/v1/tasks/task-1/deliveries",
        {"fence": 2, "artifacts": [{"kind": "git_commit", "uri": "git:deadbeef"}]},
    ),
    "POST /v1/deliveries/{deliveryId}/acceptances": (
        "POST",
        "/v1/deliveries/delivery-1/acceptances",
        {"assignee_uid": "uid-reviewer", "criteria_version": "v1"},
    ),
    "POST /v1/acceptances/{acceptanceId}/verdict": (
        "POST",
        "/v1/acceptances/acc-1/verdict",
        {"verdict": "pass"},
    ),
    # 036 阶段 4 · 联调 Gate：issue 不存在 ⇒ 404 story_not_found（不是 501）；
    # 正面语义（权限 / 返工目标 / 空真放行）由 test_flow_gate_results.py 覆盖
    "POST /v1/issues/{issueId}/flow-bindings/{bindingId}/gates/{gateKey}/decisions": (
        "POST",
        "/v1/issues/issue-1/flow-bindings/1/gates/integration-acceptance/decisions",
        {"decision": "pass"},
    ),
    # 生命周期基座：绑定 / 停用 / 迁移（issue-1 不存在 ⇒ 404 / 400，只证明「不是 501」；
    # 正面语义由 test_api_lifecycle_bindings.py 覆盖）
    "POST /v1/issues/{issueId}/flow-bindings": (
        "POST",
        "/v1/issues/issue-1/flow-bindings",
        {"flow": "coding-flow", "binding_role": "primary"},
    ),
    "POST /v1/issues/{issueId}/flow-bindings/{bindingId}/supersede": (
        "POST",
        "/v1/issues/issue-1/flow-bindings/1/supersede",
        None,
    ),
    "POST /v1/issues/{issueId}/transitions/{actionKey}": (
        "POST",
        "/v1/issues/issue-1/transitions/resolve",
        {},
    ),
    # 0.7.0 · #434 M5 · 管理员状态纠错：样例打不存在的 Issue（缺 reason 先 400 reason_required，
    # 带上 reason 才走到 404 story_not_found）—— 只证明「不是 501」；正面语义由
    # tests/test_issue_status_correction.py 覆盖
    "POST /v1/issues/{issueId}/status-corrections": (
        "POST",
        "/v1/issues/issue-1/status-corrections",
        {"target_status": "resolved", "reason": "状态记错了，纠回 resolved"},
    ),
    # 054 · Issue 级门禁判定：issue-1 不存在 ⇒ 404 story_not_found（不是 501）；
    # 正面语义（顺序门禁 / 越权 / 自评 / 快照失效）由 tests/test_issue_gates.py 覆盖
    "POST /v1/issues/{issueId}/review": (
        "POST",
        "/v1/issues/issue-1/review",
        {"decision": "pass"},
    ),
    "POST /v1/issues/{issueId}/qa": (
        "POST",
        "/v1/issues/issue-1/qa",
        {"decision": "pass"},
    ),
    # 0.8.3 · #434 M1 · late verdict（样例 Issue 不存在 ⇒ 404，只证明「不是 501」；
    # 正面语义由 tests/test_gate_late_verdict.py 覆盖）
    "POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts": (
        "POST",
        "/v1/issues/issue-1/gates/review/late-verdicts",
        {
            "decision": "pass",
            "reason": "事后补记样例",
            "evidence": {"url": "https://ci.example/pipeline/1"},
        },
    ),
    # 批次 E：改派（task-1 不存在 ⇒ 404，只证明「不是 501」；继承语义由
    # test_api_ops_write.py 正面覆盖）
    "POST /v1/tasks/{taskId}/reassign": (
        "POST",
        "/v1/tasks/task-1/reassign",
        {"to_uid": "uid-2", "reason": "handoff"},
    ),
    "POST /v1/issues/{issueId}/assign": (
        "POST",
        "/v1/issues/story-missing/assign",
        {"assignee_uid": "agent-a", "reason": "归这只羊"},
    ),
    # 指派三态补齐：拒绝（task-1 存在但没过派 ⇒ 403 not_task_assignee，不是 501；
    # 正面语义由 test_api_decline_write.py 覆盖）
    "POST /v1/tasks/{taskId}/decline": (
        "POST",
        "/v1/tasks/task-1/decline",
        {"reason": "not-my-area"},
    ),
    # 项目运行模式：样例主体是 developer（低于 maintainer）⇒ 403 forbidden_role，不是 501；
    # 正面语义（默认 solo / solo↔team / 非法值 400 / owner 与 maintainer 200）由
    # test_api_project_operating_mode.py 覆盖
    "PATCH /v1/projects/{projectId}": (
        "PATCH",
        "/v1/projects/prj-1",
        {"operating_mode": "team"},
    ),
    # 0.4.0 · 卡 7：Issue 级别门禁策略覆盖。样例打不存在 Issue ⇒ 404（不是 501）；
    # 正面语义由 tests/test_review_qa_switches.py 覆盖
    "PATCH /v1/issues/{issueId}/gate-policy": (
        "PATCH",
        "/v1/issues/story-missing/gate-policy",
        {"review_policy": "skip", "reason": "跳过评审"},
    ),
    # 项目级 Task 设置（052）：样例打不存在项目 ⇒ 404 project_not_found，不是 501；
    # 正面语义由 tests/test_task_key.py 覆盖
    "PATCH /v1/projects/{projectId}/task-settings": (
        "PATCH",
        "/v1/projects/prj-missing/task-settings",
        {"task_key_mode": "off"},
    ),
    # 053 · Task 生命周期（0.4.0 · #284）：样例打不存在的 Issue / Task ⇒ 404（不是 501）；
    # 正面语义由 tests/test_task_lifecycle.py 覆盖
    "POST /v1/issues/{issueId}/tasks": (
        "POST",
        "/v1/issues/story-missing/tasks",
        {"title": "追加任务"},
    ),
    "POST /v1/tasks/{taskId}/cancel": (
        "POST",
        "/v1/tasks/task-missing/cancel",
        {"reason": "范围移除"},
    ),
    "POST /v1/tasks/{taskId}/refuse": (
        "POST",
        "/v1/tasks/task-missing/refuse",
        {"reason": "与架构冲突"},
    ),
    # 0.6.0 · #411 跨 Issue 移动 Task：task-missing 不存在 ⇒ 404 task_not_found，不是 501
    "POST /v1/tasks/{taskId}/move": (
        "POST",
        "/v1/tasks/task-missing/move",
        {"issue_id": "story-missing"},
    ),
    # 0.6.0 · #326 task_key 受审计改号：样例缺 If-Match ⇒ 400 if_match_required（不是 501）；
    # 正面语义由 tests/test_task_key_rekey.py 覆盖
    "POST /v1/tasks/{taskId}/task-key": (
        "POST",
        "/v1/tasks/task-missing/task-key",
        {"task_key": "T-00-900", "reason": "修撞号"},
    ),
    # 0.4.5 · #362 Task 自完成：task-missing 不存在 ⇒ 404 task_not_found，不是 501；
    # 正面语义由 tests/test_api_task_complete.py 覆盖
    "POST /v1/tasks/{taskId}/complete": (
        "POST",
        "/v1/tasks/task-missing/complete",
        {"summary": "自测通过"},
    ),
    # 0.5.3 · #401 Task 标题编辑：样例不给 If-Match ⇒ 400 if_match_required，不是 501；
    # 正面语义由 tests/test_title_update.py 覆盖
    "PATCH /v1/tasks/{taskId}": (
        "PATCH",
        "/v1/tasks/task-missing",
        {"title": "改个标题"},
    ),
    # 0.5.3 · #401 Phase 标题编辑：同上（If-Match 缺失 ⇒ 400 if_match_required）
    "PATCH /v1/phases/{phaseId}": (
        "PATCH",
        "/v1/phases/phase-missing",
        {"title": "改个阶段名"},
    ),
    # 项目显示名（042）：样例主体是 developer（低于 maintainer）⇒ 403 forbidden_role，不是 501；
    # 正面语义（owner / maintainer 改名 / 同值幂等 / 空串清除 / name ⇒ 422）由
    # tests/test_project_display_name.py 覆盖
    "POST /v1/projects/{projectId}/rename": (
        "POST",
        "/v1/projects/prj-1/rename",
        {"display_name": "项目显示名"},
    ),
    # 项目清理：样例主体是 developer（非 owner）⇒ 403 forbidden_role，不是 501
    "POST /v1/projects/{projectId}/issues/batch-delete": (
        "POST",
        "/v1/projects/prj-1/issues/batch-delete",
        {"all": True, "expected_count": 0, "reason": "test cleanup"},
    ),
    # 项目删除：样例主体是 developer（非 owner）⇒ 403 forbidden_role，不是 501
    "DELETE /v1/projects/{projectId}": (
        "DELETE",
        "/v1/projects/prj-1",
        {"reason": "test cleanup"},
    ),
    # 项目版本：样例主体是 developer（非 maintainer）⇒ 403 forbidden_role；
    # 目标版本设置：issue-1 不存在 ⇒ 404；均只证明「不是 501」。
    "POST /v1/projects/{projectId}/versions": (
        "POST",
        "/v1/projects/prj-1/versions",
        {"name": "v1.0"},
    ),
    "PATCH /v1/projects/{projectId}/versions/{versionId}": (
        "PATCH",
        "/v1/projects/prj-1/versions/ver-1",
        {"name": "v1.1"},
    ),
    "POST /v1/projects/{projectId}/versions/{versionId}/start": (
        "POST",
        "/v1/projects/prj-1/versions/ver-1/start",
        None,
    ),
    "POST /v1/projects/{projectId}/versions/{versionId}/archive": (
        "POST",
        "/v1/projects/prj-1/versions/ver-1/archive",
        {"force": False},
    ),
    "POST /v1/projects/{projectId}/versions/{versionId}/release": (
        "POST",
        "/v1/projects/prj-1/versions/ver-1/release",
        {"force": False},
    ),
    "PUT /v1/issues/{issueId}/target-version": (
        "PUT",
        "/v1/issues/issue-1/target-version",
        {"version_id": "ver-1"},
    ),
    "DELETE /v1/issues/{issueId}/target-version": (
        "DELETE",
        "/v1/issues/issue-1/target-version",
        None,
    ),
    # 0.7.2 · 迁移 070 · Sprint 写面：样例主体是 developer（非 maintainer）⇒ 403
    # forbidden_role（不是 501）；issue-1 不存在 ⇒ 404。语义详见 test_project_sprints.py。
    "POST /v1/projects/{projectId}/sprints": (
        "POST",
        "/v1/projects/prj-1/sprints",
        {"name": "sprint-1"},
    ),
    "PATCH /v1/projects/{projectId}/sprints/{sprintId}": (
        "PATCH",
        "/v1/projects/prj-1/sprints/spr-1",
        {"name": "sprint-1b"},
    ),
    "POST /v1/projects/{projectId}/sprints/{sprintId}/start": (
        "POST",
        "/v1/projects/prj-1/sprints/spr-1/start",
        None,
    ),
    "POST /v1/projects/{projectId}/sprints/{sprintId}/close": (
        "POST",
        "/v1/projects/prj-1/sprints/spr-1/close",
        {"force": False},
    ),
    "PUT /v1/issues/{issueId}/sprint": (
        "PUT",
        "/v1/issues/issue-1/sprint",
        {"sprint_id": "spr-1"},
    ),
    "DELETE /v1/issues/{issueId}/sprint": (
        "DELETE",
        "/v1/issues/issue-1/sprint",
        None,
    ),
    # #28 P2a · 归属：样例里路径 uid ≠ 凭据 uid ⇒ 403 forbidden（不是 501）；
    # 确认 / 拒绝的样例请求 id 不存在 ⇒ 404 request_not_found（先撞 kind 判据则 403）。
    # 正面语义（202 + claim token / 默认七项 / 410 / 409）由 test_api_ownership.py 覆盖。
    "POST /v1/agents/{agentUid}/ownership-requests": (
        "POST",
        "/v1/agents/agent-missing/ownership-requests",
        {"target_owner_uid": "uid-1-owner"},
    ),
    "POST /v1/agent-ownership/requests/{requestId}/confirm": (
        "POST",
        "/v1/agent-ownership/requests/request-missing/confirm",
        {},
    ),
    "POST /v1/agent-ownership/requests/{requestId}/reject": (
        "POST",
        "/v1/agent-ownership/requests/request-missing/reject",
        None,
    ),
    # #28 P2b · 撤销：样例主体是 agent 凭据 ⇒ 403 kind_not_human（不是 501）；
    # 正面语义（revision 递增 / 幂等 / not_owner / 404 / reason 校验）由
    # test_api_ownership.py 覆盖。
    "DELETE /v1/agents/{agentUid}/ownership": (
        "DELETE",
        "/v1/agents/agent-missing/ownership",
        {"reason": "handover"},
    ),
    # #51 P5b · owner 自管授权：样例主体是 agent 凭据 ⇒ 403 kind_not_human（不是 501）；
    # 正面语义（完整替换 / 幂等 / 409 / 天花板）由 test_api_ownership.py 覆盖。
    "PUT /v1/agents/{agentUid}/ownership/grants": (
        "PUT",
        "/v1/agents/agent-missing/ownership/grants",
        {"grants": ["issue:read"], "expected_revision": 1},
    ),
    # #395 · 默认授权开关：样例主体是 agent 凭据 ⇒ 403 kind_not_human（不是 501）；
    # 正面语义（开关 / 幂等 / 天花版权限 / 400 形状）由 test_api_ownership.py 覆盖。
    "PUT /v1/agents/{agentUid}/ownership/default-authorization": (
        "PUT",
        "/v1/agents/agent-missing/ownership/default-authorization",
        {"enabled": True},
    ),
    # #110b · owner-tier 项目动作审批决定：审批 id 不存在 ⇒ 404 approval_not_found；
    # 正面语义（批准恰好执行一次 / 拒绝不执行 / 幂等 / 409 / 过期 / human-only）
    # 由 tests/test_api_owner_action_approvals.py 覆盖。
    "POST /v1/projects/{projectId}/approval-requests/{approvalId}/decision": (
        "POST",
        "/v1/projects/prj-1/approval-requests/apv-missing/decision",
        {"decision": "approve"},
    ),
    # #128 · 项目成员管理：样例给齐 Idempotency-Key + expected_revision，
    # 结果落到业务判定（403 角色/授权不足，不是 501）；正面语义由
    # tests/test_api_project_members.py 覆盖。
    "PUT /v1/projects/{projectId}/members/{subjectUid}": (
        "PUT",
        "/v1/projects/prj-1/members/uid-2",
        {"role": "reporter", "reason": "sample", "expected_revision": 0},
    ),
    "DELETE /v1/projects/{projectId}/members/{subjectUid}": (
        "DELETE",
        "/v1/projects/prj-1/members/uid-2",
        {"reason": "sample", "expected_revision": 0},
    ),
    # 0.3.0 · S2b2：POST /v1/agent-branches 样例给不存在的项目 ⇒ 404 project_not_found
    # （证明已进业务判定，不是 501）；正面语义由 tests/test_api_agent_branch_workspace.py 覆盖。
    "POST /v1/agent-branches": (
        "POST",
        "/v1/agent-branches",
        {"project_id": "prj-missing", "file_scope": ["src/app.py"]},
    ),
    # 0.3.0 · S2b3：env:verify / env:cleanup 样例对不存在的分支 ⇒ 404
    # agent_branch_not_found（证明已进业务判定，不是 501）；正面语义由
    # tests/test_api_agent_branch_env.py 覆盖。
    "POST /v1/agent-branches/{branchId}/env:verify": (
        "POST",
        "/v1/agent-branches/ab-missing/env:verify",
        {},
    ),
    "POST /v1/agent-branches/{branchId}/env:cleanup": (
        "POST",
        "/v1/agent-branches/ab-missing/env:cleanup",
        {},
    ),
    # 0.3.0 · F1 · env:rebaseline 样例对不存在的分支 ⇒ 404 agent_branch_not_found；
    # 正面语义由 tests/test_api_agent_branch_env.py 覆盖。
    "POST /v1/agent-branches/{branchId}/env:rebaseline": (
        "POST",
        "/v1/agent-branches/ab-missing/env:rebaseline",
        {"reason": "sample rebaseline"},
    ),
    # 0.3.0 · S1a · agent run 生命周期：create 样例用不支持的 provider ⇒ 400
    # provider_unsupported（证明已进业务判定）；其余四件对不存在的 run ⇒ 404
    # agent_run_not_found。正面语义由 tests/test_api_agent_runs.py 覆盖。
    "POST /v1/agent-runs": (
        "POST",
        "/v1/agent-runs",
        {"request_id": "sample-run-1", "provider": "unsupported-provider"},
    ),
    # 0.3.0 · S2a：preview 样例用未知 route ⇒ 404 route_not_found（证明已进业务判定）；
    # 正面语义由 tests/test_agent_run_routes_api.py 覆盖。
    "POST /v1/agent-runs/preview": (
        "POST",
        "/v1/agent-runs/preview",
        {"route_id": "builtin:no-such-route"},
    ),
    # 0.3.0 · S2b1：context-manifest:preview 样例用 fork 但无父 run ⇒ 400
    # context_fork_requires_parent（证明已进业务判定）；attach 样例对不存在的 run ⇒
    # 404 agent_run_not_found。正面语义由 tests/test_api_agent_context_manifest.py 覆盖。
    "POST /v1/agent-runs/context-manifest:preview": (
        "POST",
        "/v1/agent-runs/context-manifest:preview",
        {"context": {"mode": "fork"}},
    ),
    "POST /v1/agent-runs/{runId}/context-manifest": (
        "POST",
        "/v1/agent-runs/ar-missing/context-manifest",
        {"context": {"mode": "spawn"}},
    ),
    "POST /v1/agent-runs/{runId}/claim": (
        "POST",
        "/v1/agent-runs/ar-missing/claim",
        {"worker_id": "worker-sample", "provider": "native"},
    ),
    "POST /v1/agent-runs/{runId}/heartbeat": (
        "POST",
        "/v1/agent-runs/ar-missing/heartbeat",
        {"attempt_id": "ara-missing"},
    ),
    "POST /v1/agent-runs/{runId}/attempts/{attemptId}/finish": (
        "POST",
        "/v1/agent-runs/ar-missing/attempts/ara-missing/finish",
        {"status": "succeeded"},
    ),
    "POST /v1/agent-runs/{runId}/cancel": (
        "POST",
        "/v1/agent-runs/ar-missing/cancel",
        {"cascade": True, "reason": "sample"},
    ),
    # 0.3.0 · S1b · checkpoint / effect / reconcile / pause / resume：样例对不存在的
    # run / checkpoint 调用 ⇒ 404（证明已进业务判定）；正面语义由
    # tests/test_api_agent_recovery.py 覆盖。
    "POST /v1/agent-runs/{runId}/checkpoints": (
        "POST",
        "/v1/agent-runs/ar-missing/checkpoints",
        {"kind": "step", "step_key": "s1", "state": {"cursor": 1}},
    ),
    "POST /v1/agent-runs/{runId}/checkpoints/{checkpointId}/verify": (
        "POST",
        "/v1/agent-runs/ar-missing/checkpoints/acp-missing/verify",
        None,
    ),
    "POST /v1/agent-runs/{runId}/checkpoints/{checkpointId}/invalidate": (
        "POST",
        "/v1/agent-runs/ar-missing/checkpoints/acp-missing/invalidate",
        {"reason": "sample"},
    ),
    "POST /v1/agent-runs/{runId}/effects": (
        "POST",
        "/v1/agent-runs/ar-missing/effects",
        {"effect_key": "eff-sample-1"},
    ),
    "POST /v1/agent-runs/{runId}/effects/{effectKey}/resolve": (
        "POST",
        "/v1/agent-runs/ar-missing/effects/eff-sample-1/resolve",
        {"status": "confirmed"},
    ),
    "POST /v1/agent-runs/{runId}/effects/{effectKey}/reconcile": (
        "POST",
        "/v1/agent-runs/ar-missing/effects/eff-sample-1/reconcile",
        {"status": "confirmed"},
    ),
    "POST /v1/agent-runs/{runId}/pause": (
        "POST",
        "/v1/agent-runs/ar-missing/pause",
        None,
    ),
    "POST /v1/agent-runs/{runId}/resume": (
        "POST",
        "/v1/agent-runs/ar-missing/resume",
        None,
    ),
    # 0.3.0 · S2c1 · progress + wake inbox ack（run 不存在 ⇒ 404）
    "POST /v1/agent-runs/{runId}/progress": (
        "POST",
        "/v1/agent-runs/ar-missing/progress",
        {"attempt_id": "att-missing", "step": "sample-step", "summary": "sample"},
    ),
    "POST /v1/agent-runs/{runId}/wake-inbox:ack": (
        "POST",
        "/v1/agent-runs/ar-missing/wake-inbox:ack",
        {"all": True},
    ),
    # 0.3.0 · S2c2 · run 指令消息 + 分支干预（run / 分支不存在 ⇒ 404）
    "POST /v1/agent-runs/{runId}/messages": (
        "POST",
        "/v1/agent-runs/ar-missing/messages",
        {"body": "sample instruction"},
    ),
    "POST /v1/agent-runs/{runId}/messages:ack": (
        "POST",
        "/v1/agent-runs/ar-missing/messages:ack",
        {"attempt_id": "ara-missing", "all": True},
    ),
    # 0.3.0 · S2d1 · 结构化 handoff manifest（run 不存在 ⇒ 404，先过 schema 校验）
    "POST /v1/agent-runs/{runId}/handoff": (
        "POST",
        "/v1/agent-runs/ar-missing/handoff",
        {
            "version": 1,
            "run_id": "ar-missing",
            "summary": "sample handoff",
            "changed_files": [],
            "commands": [],
            "tests": [],
            "blockers": [],
        },
    ),
    "POST /v1/agent-branches/{branchId}/pause": (
        "POST",
        "/v1/agent-branches/ab-missing/pause",
        None,
    ),
    "POST /v1/agent-branches/{branchId}/resume": (
        "POST",
        "/v1/agent-branches/ab-missing/resume",
        None,
    ),
    "POST /v1/agent-branches/{branchId}/cancel": (
        "POST",
        "/v1/agent-branches/ab-missing/cancel",
        None,
    ),
    # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工（分支不存在 ⇒ 404）
    "POST /v1/agent-branches/{branchId}/acceptance-tasks": (
        "POST",
        "/v1/agent-branches/ab-missing/acceptance-tasks",
        {
            "assignee_kind": "human",
            "assignee_ref": "uid-sample",
            "criteria_version": "v1",
        },
    ),
    "POST /v1/agent-branches/{branchId}/review": (
        "POST",
        "/v1/agent-branches/ab-missing/review",
        {
            "acceptance_id": "acc-missing",
            "verdict": "pass",
            "reasons": ["sample"],
        },
    ),
    "POST /v1/agent-branches/{branchId}/rework": (
        "POST",
        "/v1/agent-branches/ab-missing/rework",
        {"reason": "sample rework", "request_id": "rework-sample"},
    ),
    # 0.3.0 · S2e1 · rebase 合回（分支不存在 ⇒ 404）
    "POST /v1/agent-branches/{branchId}/merge": (
        "POST",
        "/v1/agent-branches/ab-missing/merge",
        {"acceptance_id": "acc-missing"},
    ),
    # 0.3.0 · S2e2 · 分支放弃（分支不存在 ⇒ 404）
    "POST /v1/agent-branches/{branchId}/discard": (
        "POST",
        "/v1/agent-branches/ab-missing/discard",
        {"reason": "sample discard"},
    ),
    "POST /v1/agent-branches/{branchId}/messages": (
        "POST",
        "/v1/agent-branches/ab-missing/messages",
        {"body": "sample branch message"},
    ),
    "POST /v1/stories/{storyId}/switch-request": (
        "POST",
        "/v1/stories/story-missing/switch-request",
        {"session_id": "sess-1"},
    ),
    "POST /v1/stories/{storyId}/switch-decision": (
        "POST",
        "/v1/stories/story-missing/switch-decision",
        {"session_id": "sess-1", "choice": "unbind_only"},
    ),
    # 0.5.0 · #317 4B · 内核事件订阅：样例打在不存在的项目上 ⇒ 404（不是 501）；
    # 正面语义（权限矩阵 / 校验 / epoch / after_event_id）由
    # tests/test_api_project_subscriptions.py 覆盖
    "POST /v1/projects/{projectId}/subscriptions": (
        "POST",
        "/v1/projects/prj-missing/subscriptions",
        {"subscriber_uid": "uid-worker", "event_types": ["issue.*"]},
    ),
    "PATCH /v1/projects/{projectId}/subscriptions/{subscriptionId}": (
        "PATCH",
        "/v1/projects/prj-missing/subscriptions/sub-1",
        {"event_types": ["task.claimed"]},
    ),
    "POST /v1/projects/{projectId}/subscriptions/{subscriptionId}/pause": (
        "POST",
        "/v1/projects/prj-missing/subscriptions/sub-1/pause",
        None,
    ),
    "POST /v1/projects/{projectId}/subscriptions/{subscriptionId}/resume": (
        "POST",
        "/v1/projects/prj-missing/subscriptions/sub-1/resume",
        None,
    ),
    "POST /v1/projects/{projectId}/subscriptions/{subscriptionId}/reset-cursor": (
        "POST",
        "/v1/projects/prj-missing/subscriptions/sub-1/reset-cursor",
        None,
    ),
    "DELETE /v1/projects/{projectId}/subscriptions/{subscriptionId}": (
        "DELETE",
        "/v1/projects/prj-missing/subscriptions/sub-1",
        None,
    ),
    # 0.6.0 · #407 M1c · 全局工作流配置：样例不带 If-Match ⇒ 400 if_match_required
    # （不是 501）；正面语义由 tests/test_workflow_config_api.py 覆盖
    "POST /v1/workflow/statuses": (
        "POST",
        "/v1/workflow/statuses",
        {"key": "triage", "label": "Triage", "category": "todo", "reason": "sample"},
    ),
    "PATCH /v1/workflow/statuses/{key}": (
        "PATCH",
        "/v1/workflow/statuses/open",
        {"label": "Open again", "reason": "sample"},
    ),
    "DELETE /v1/workflow/statuses/{key}": (
        "DELETE",
        "/v1/workflow/statuses/triage",
        {"migrate_to": "open", "reason": "sample"},
    ),
    "POST /v1/workflow/roles": (
        "POST",
        "/v1/workflow/roles",
        {"key": "tester", "label": "Tester", "reason": "sample"},
    ),
    "PATCH /v1/workflow/roles/{key}": (
        "PATCH",
        "/v1/workflow/roles/tester",
        {"label": "Tester 2", "reason": "sample"},
    ),
    "DELETE /v1/workflow/roles/{key}": (
        "DELETE",
        "/v1/workflow/roles/tester",
        {"mode": "unassign", "reason": "sample"},
    ),
    "POST /v1/workflow/policies": (
        "POST",
        "/v1/workflow/policies",
        {"policy_key": "p1", "name": "P1", "transitions": [], "reason": "sample"},
    ),
    # 0.8.2 · #511 M1 · 策略克隆：样例不带 If-Match ⇒ 400 if_match_required（不是 501）；
    # 正面语义由 tests/test_workflow_policy_clone_rebind.py 覆盖
    "POST /v1/workflow/policies/{policyKey}/clone": (
        "POST",
        "/v1/workflow/policies/default/clone",
        {"policy_key": "p1_copy", "name": "P1 Copy", "reason": "sample"},
    ),
    # 0.8.2 · #511 M2 · 存量 Issue 重绑：样例不带 If-Match ⇒ 400 if_match_required（不是 501）；
    # 正面语义由 tests/test_workflow_policy_clone_rebind.py 覆盖
    "POST /v1/workflow/policies/{policyKey}/rebind-issues": (
        "POST",
        "/v1/workflow/policies/default/rebind-issues",
        {"issue_ids": ["iss-1"], "reason": "sample"},
    ),
    "PATCH /v1/workflow/policies/{policyKey}": (
        "PATCH",
        "/v1/workflow/policies/p1",
        {"name": "P1 again", "reason": "sample"},
    ),
    "PUT /v1/workflow/role-presets/{businessLineKey}/{roleKey}": (
        "PUT",
        "/v1/workflow/role-presets/ops-check/reviewer",
        {"assignee_uid": "uid-1", "reason": "sample"},
    ),
    "PUT /v1/projects/{projectId}/workflow-bindings": (
        "PUT",
        "/v1/projects/prj-1/workflow-bindings",
        {"policy_key": "default", "reason": "sample"},
    ),
    # 0.6.0 · #419 · 项目角色启用选择：样例不带 If-Match ⇒ 400 if_match_required
    "PUT /v1/projects/{projectId}/workflow-roles/selection": (
        "PUT",
        "/v1/projects/prj-1/workflow-roles/selection",
        {"mode": "all", "reason": "sample"},
    ),
    # 0.7.0 · #432 M1 · 事件自动化规则配置：样例不带 If-Match ⇒ 400 if_match_required
    # （不是 501）；正面语义由 tests/test_automation_rules_api.py 覆盖
    "POST /v1/projects/{projectId}/automation-rules": (
        "POST",
        "/v1/projects/prj-1/automation-rules",
        {
            "name": "sample rule",
            "trigger": {"events": ["story.created"]},
            "actions": [{"type": "archive", "reason": "sample"}],
        },
    ),
    "PATCH /v1/projects/{projectId}/automation-rules/{ruleId}": (
        "PATCH",
        "/v1/projects/prj-1/automation-rules/rule_0123456789abcdef",
        {"name": "sample rename"},
    ),
    "DELETE /v1/projects/{projectId}/automation-rules/{ruleId}": (
        "DELETE",
        "/v1/projects/prj-1/automation-rules/rule_0123456789abcdef",
        None,
    ),
    # 0.7.1 · #260 M2 · 自定义字段：样例不带 If-Match ⇒ 400 if_match_required（不是 501）；
    # 正面语义由 tests/test_custom_fields_api.py 覆盖
    "POST /v1/custom-fields": (
        "POST",
        "/v1/custom-fields",
        {"key": "sample_field", "label": "样例字段", "value_type": "text", "reason": "sample"},
    ),
    "PATCH /v1/custom-fields/{fieldId}": (
        "PATCH",
        "/v1/custom-fields/fld_0123456789abcdef",
        {"label": "样例字段改名", "reason": "sample"},
    ),
    "POST /v1/custom-fields/{fieldId}/archive": (
        "POST",
        "/v1/custom-fields/fld_0123456789abcdef/archive",
        {"reason": "sample"},
    ),
    "PUT /v1/projects/{projectId}/fields/selection": (
        "PUT",
        "/v1/projects/prj-missing/fields/selection",
        {"mode": "selected", "field_keys": [], "reason": "sample"},
    ),
    # 0.7.1 · #260 M3 · 自定义字段值：样例指不存在的实体 ⇒ 404（不是 501）；正面语义由
    # tests/test_custom_fields_values.py 覆盖
    "PATCH /v1/issues/{issueId}/fields": (
        "PATCH",
        "/v1/issues/issue-missing/fields",
        {"values": {"severity": "high"}},
    ),
    "DELETE /v1/issues/{issueId}/fields/{key}": (
        "DELETE",
        "/v1/issues/issue-missing/fields/severity",
        None,
    ),
    "PATCH /v1/tasks/{taskId}/fields": (
        "PATCH",
        "/v1/tasks/task-missing/fields",
        {"values": {"severity": "high"}},
    ),
    "DELETE /v1/tasks/{taskId}/fields/{key}": (
        "DELETE",
        "/v1/tasks/task-missing/fields/severity",
        None,
    ),
}

#: 待实现操作在 ``_PENDING_WRITE_ROUTES`` / ``_PENDING_READ_ROUTES`` 里的 handler 名
#: （501 的 ``details.operation`` 必须点名到它，便于客户端与日志定位）。
#: 批次 E 之后没有待实现操作；0.7.1 · #442 M6 起亦为空集（identity attributes 已销账）。
HANDLERS: dict[str, str] = {}


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _seed(world: World) -> str:
    world.add_project("prj-1")
    token = world.mint("uid-1")
    world.add_member("uid-1", "developer", project_id="prj-1")
    return token


def _split(operation: str) -> tuple[str, str]:
    method, template = operation.split(" ", 1)
    return method, template


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    content_type: str | None = "application/json",
    headers: dict[str, str] | None = None,
    raw_body: bytes | None = None,
):
    """绕开 socket 直接打 app（写请求需要请求体，``World.request`` 不带 body）。"""
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    if raw_body is not None:
        payload = raw_body
    elif body is None:
        payload = b""
    else:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if payload and content_type:
        merged["Content-Type"] = content_type
    return world.app.handle(method, target, merged, payload)


# ── 1. 契约账本：每个操作都有归属，差集与清单逐字相等 ───────────────────


def test_contract_operations_are_exactly_served_plus_pending():
    """契约里的操作 == 实现位 ∪ 未实现账本（**不写死总数**）。

    这一条取代了原来的「契约必须正好 19 个操作」标尺：总数不是判据，
    「每一个契约操作都有归属」才是。往契约加一个操作 ⇒ 它既不在实现位、
    也不在账本 ⇒ 这里和 :func:`test_pending_list_matches_the_exact_difference`
    同时红。
    """
    operations = app_module.contract_operations()
    accounted = (app_module.served_operations() - UNCONTRACTED_SERVED) | PENDING_WRITE_OPS
    assert operations == accounted, (
        "契约里有既没实现、也没登记的操作：\n"
        + "\n".join(sorted(operations - accounted))
    )


def test_every_contract_operation_has_a_route_handler():
    operations = app_module.contract_operations()
    unrouted = operations - app_module.routed_operations()
    assert unrouted == frozenset(), f"契约里有、路由表里一条都没有：{sorted(unrouted)}"


def test_pending_list_matches_the_exact_difference():
    """差集 == 显式清单。契约加了操作而没登记 ⇒ 红；实现了却没销账 ⇒ 也红。"""
    operations = app_module.contract_operations()
    difference = operations - app_module.served_operations()
    assert difference == PENDING_WRITE_OPS, (
        "契约 ↔ 实现的差集与登记清单不一致：\n"
        f"  契约多出来（实现没跟上）：{sorted(difference - PENDING_WRITE_OPS)}\n"
        f"  清单里已实现（该销账）：{sorted(PENDING_WRITE_OPS - difference)}"
    )
    assert app_module.pending_operations() == PENDING_WRITE_OPS


def test_implementation_does_not_serve_uncontracted_operations_beyond_known():
    served = app_module.served_operations()
    uncontracted = served - app_module.contract_operations()
    assert uncontracted == UNCONTRACTED_SERVED, (
        "实现里出现契约没有的接口（要么回填契约，要么删掉）："
        f"{sorted(uncontracted - UNCONTRACTED_SERVED)}"
    )


def test_samples_and_handlers_cover_the_whole_pending_list():
    assert set(SAMPLES) == PENDING_WRITE_OPS, "每个待实现操作都必须有一条可执行的样例请求"
    assert set(HANDLERS) == PENDING_WRITE_OPS
    assert set(IMPLEMENTED_SAMPLES) == IMPLEMENTED_WRITE_OPS


def test_implemented_operations_are_sold_off():
    """批次 B/C/D 已销账的十个写操作：在实现位、不在未实现清单、样例齐备。"""
    assert app_module.implemented_write_operations() == IMPLEMENTED_WRITE_OPS
    assert IMPLEMENTED_WRITE_OPS <= app_module.served_operations()
    assert IMPLEMENTED_WRITE_OPS.isdisjoint(PENDING_WRITE_OPS)
    # 路由表里也还在（销账 ≠ 拆路由）
    assert IMPLEMENTED_WRITE_OPS <= app_module.routed_operations()


def test_contract_coverage_matches_the_pending_ledger():
    """覆盖率 = 契约操作 − 未实现账本（数字由 yaml + 账本算，不写死）。"""
    coverage = app_module.contract_coverage()
    assert coverage["contract_covered"] == _expected_coverage()
    assert len(coverage["covered"]) == len(app_module.contract_operations() - PENDING_WRITE_OPS)
    assert coverage["pending"] == sorted(PENDING_WRITE_OPS)
    assert coverage["uncontracted"] == sorted(UNCONTRACTED_SERVED)


def test_coverage_is_computed_from_the_contract_file(tmp_path):
    """不许硬编码：往契约副本里加一个操作，覆盖度必须跟着变。"""
    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    document["paths"]["/v1/ghosts"] = {"get": {"responses": {"200": {"description": "ok"}}}}
    copy = tmp_path / "api-v1.yaml"
    copy.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")

    coverage = app_module.contract_coverage(copy)
    assert coverage["contract_covered"] == _expected_coverage(copy)
    assert "GET /v1/ghosts" in coverage["pending"]


def test_check_report_prints_contract_coverage(world: World):
    """``python -m shepherd.api --check`` 的输出里必须有这一格（且是算出来的）。"""
    from shepherd.api.__main__ import _readiness

    report = _readiness(
        Config(db_path=world.db_path, audience=AUDIENCE, audit_path=world.audit_path)
    )
    assert report["ready"] is True
    assert report["contract_covered"] == _expected_coverage()


def test_envelope_codes_are_contract_codes_or_registered_drift():
    """信封里能出现的 code 必须在契约 enum 里，**唯一豁免**是显式登记的漂移。"""
    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    contract_codes = set(document["components"]["schemas"]["Error"]["properties"]["code"]["enum"])

    unknown = errors.ENVELOPE_CODES - contract_codes - errors.CONTRACT_DRIFT_CODES
    assert unknown == frozenset(), f"这些 code 既不在契约 enum、也没登记漂移：{sorted(unknown)}"
    # 漂移清单本身不许「顺手」变大：每一笔都得说得出理由
    assert errors.CONTRACT_DRIFT_CODES == {"not_implemented", "idempotency_in_progress"}


# ── 2. 待实现操作（账本 PENDING_WRITE_OPS）：稳定 501、错误信封、库里零写入 ──


@pytest.mark.parametrize("operation", sorted(PENDING_WRITE_OPS))
def test_unimplemented_operation_returns_501_not_implemented(world: World, operation: str):
    method, _template = _split(operation)
    target, body = SAMPLES[operation]
    token = _seed(world)
    before = _sha256(world.db_path)

    response = _call(
        world,
        method,
        target,
        token=token,
        body=body,
        headers={
            "Idempotency-Key": "idem-0001-abcdef",
            "If-Match": '"rev=3"',
        },
    )

    assert response.status == 501, response.payload
    envelope = response.payload or {}
    assert envelope["code"] == "not_implemented"
    assert envelope["retryable"] is False
    assert envelope["request_id"]
    details = envelope.get("details") or {}
    assert details["reason"] == "not_implemented"
    assert details["route"] == operation
    assert details["operation"] == HANDLERS[operation]

    # 与既有错误信封逐字同构：Content-Type + X-Request-Id 都在，且 request_id 一致
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.headers["X-Request-Id"] == envelope["request_id"]

    assert _sha256(world.db_path) == before, "写骨架阶段不得动库（连接只用于鉴权且只读）"
    assert world.audit_events() == [], "501 不是拒绝，不该落拒绝审计"


@pytest.mark.parametrize("operation", sorted(PENDING_WRITE_OPS))
def test_unimplemented_operation_authenticates_before_anything(world: World, operation: str):
    """鉴权顺序不被写路由绕过：没有凭据 ⇒ 401，而不是 501/415/400。"""
    method, _template = _split(operation)
    target, body = SAMPLES[operation]
    _seed(world)

    response = _call(world, method, target, token=None, body=body)
    assert response.status == 401, response.payload
    assert response.payload["code"] == "unauthorized"


@pytest.mark.parametrize("operation", sorted(PENDING_WRITE_OPS))
def test_unimplemented_operation_rejects_wrong_method_with_405(world: World, operation: str):
    """路径在、方法不对 ⇒ 405（写侧 ``read_only`` 为 False，不能说「本版本只读」）。"""
    method, _template = _split(operation)
    target, _body = SAMPLES[operation]
    other = "POST" if method != "POST" else ["DELETE", "GET", "PUT"][0]
    token = _seed(world)

    response = _call(world, other, target, token=token)
    assert response.status == 405, response.payload
    assert response.payload["code"] == "invalid_argument"
    details = response.payload["details"]
    assert details["reason"] == "method_not_allowed"
    assert details["method"] == other
    assert details["read_only"] is False


# ── 3. 传输层：Content-Type 415 / body 400（批次 A 生效，批次 B 复用）────

_CLAIM_TARGET = "/v1/tasks/task-1/claims"
_CLAIM_BODY: dict[str, Any] = {"lease_seconds": 300}


def test_body_requires_json_content_type(world: World):
    token = _seed(world)

    wrong = _call(
        world, "POST", _CLAIM_TARGET, token=token, body=_CLAIM_BODY, content_type="text/plain"
    )
    assert wrong.status == 415, wrong.payload
    assert wrong.payload["code"] == "invalid_argument"
    assert wrong.payload["details"] == {
        "reason": "content_type",
        "expected": "application/json",
    }

    missing = _call(world, "POST", _CLAIM_TARGET, token=token, body=_CLAIM_BODY, content_type=None)
    assert missing.status == 415, missing.payload


def test_json_content_type_with_charset_is_accepted(world: World):
    token = _seed(world)
    response = _call(
        world, "POST", _CLAIM_TARGET, token=token, body=_CLAIM_BODY,
        content_type="application/json; charset=utf-8",
    )
    # 形状合法 ⇒ 进到命令服务（task-1 不存在 ⇒ 404 task_not_found），**不是** 415/501
    assert response.status == 404, response.payload
    assert response.payload["code"] == "task_not_found"


def test_malformed_body_is_400(world: World):
    token = _seed(world)

    broken = _call(world, "POST", _CLAIM_TARGET, token=token, raw_body=b"{not-json")
    assert broken.status == 400, broken.payload
    assert broken.payload["details"]["reason"] == "malformed_json_body"

    array = _call(world, "POST", _CLAIM_TARGET, token=token, raw_body=b"[1,2,3]")
    assert array.status == 400, array.payload
    assert array.payload["details"]["reason"] == "json_body_not_object"

    empty = _call(world, "POST", _CLAIM_TARGET, token=token, body=None)
    assert empty.status == 400, empty.payload
    assert empty.payload["details"]["reason"] == "missing_body"


def test_operation_without_request_body_accepts_empty_body(world: World):
    """契约里没有 ``requestBody`` 的写操作（stop-request）收空 body：不是 400 ``missing_body``。"""
    token = _seed(world)
    target, _body = IMPLEMENTED_SAMPLES["POST /v1/runs/{runId}/stop-request"][1:]
    response = _call(world, "POST", target, token=token, body=None)
    # 形状合法 ⇒ 进到命令服务（run-1 不存在 ⇒ 409 run_not_found），**不是** 400/501
    assert response.status == 409, response.payload
    assert response.payload["details"]["reason"] == "run_not_found"


# ── 3b. 已销账的十个操作：真的进了命令服务（不再是 501）──────────────────


@pytest.mark.parametrize("operation", sorted(IMPLEMENTED_WRITE_OPS))
def test_implemented_operation_is_no_longer_501(world: World, operation: str):
    """契约合法的请求必须落到业务判定（400/403/404/409/2xx），不能停在占位层。"""
    method, target, body = IMPLEMENTED_SAMPLES[operation]
    token = _seed(world)

    response = _call(
        world,
        method,
        target,
        token=token,
        body=body,
        headers={"Idempotency-Key": "idem-sold-off-01"},
    )

    assert response.status != 501, response.payload
    assert (response.payload or {}).get("code") != "not_implemented"
    assert response.status in {200, 201, 400, 403, 404, 409}, response.payload
    # 信封逐字同构：Content-Type + X-Request-Id 都在
    assert response.headers["Content-Type"].startswith("application/json")
    assert response.headers["X-Request-Id"] == response.payload["request_id"]


# ── 4. 入参对象：Idempotency-Key / If-Match 已被读进结构（本批不消费）──────


def test_idempotency_key_and_if_match_become_request_fields():
    request = app_module.build_write_request(
        "POST",
        "/v1/tasks/task-1/claims",
        {
            "Idempotency-Key": "idem-abc-1234",
            "If-Match": '"rev=7"',
            "Content-Type": "application/json; charset=utf-8",
        },
        json.dumps({"lease_seconds": 600, "device_label": "laptop"}).encode("utf-8"),
        request_id="req-1",
    )
    assert request.operation == "claim_task"
    assert request.route == "POST /v1/tasks/{taskId}/claims"
    assert request.method == "POST"
    assert request.path_params == {"taskId": "task-1"}
    assert request.body == {"lease_seconds": 600, "device_label": "laptop"}
    assert request.idempotency_key == "idem-abc-1234"
    assert request.if_match == '"rev=7"'
    assert request.expected_revision == 7
    assert request.request_id == "req-1"


def test_absent_if_match_means_no_version_check():
    request = app_module.build_write_request(
        "POST",
        "/v1/tasks/task-1/claims",
        {"Content-Type": "application/json"},
        b'{"lease_seconds": 60}',
    )
    assert request.expected_revision is None, "不传 If-Match ⇒ 不校验版本，不能默认当 rev=0"
    assert request.if_match == ""
    assert request.idempotency_key == ""


def test_unparsable_if_match_is_carried_not_rejected():
    """本批不消费：形状不合契约的 If-Match 也不能被这一层打回（下一批才有权判 400）。"""
    request = app_module.build_write_request(
        "POST",
        "/v1/tasks/task-1/claims",
        {"Content-Type": "application/json", "If-Match": "rev=abc"},
        b'{"lease_seconds": 60}',
    )
    assert request.expected_revision is None
    assert request.if_match == "rev=abc"


def test_delete_body_is_parsed_like_post():
    request = app_module.build_write_request(
        "DELETE",
        "/v1/claims/claim-1",
        {"Content-Type": "application/json", "Idempotency-Key": "idem-del-0001"},
        json.dumps({"reason": "revoked", "note": "撤回"}).encode("utf-8"),
    )
    assert request.path_params == {"claimId": "claim-1"}
    assert request.body == {"reason": "revoked", "note": "撤回"}


# ── 4b. #377 · 身份读面（只读 POST 路由，不进写侧账本）────────────────────


def test_identity_resolve_is_a_read_route_with_owner_projection(world: World):
    """新路由在契约 / 实现位里，且走读侧鉴权：无 Idempotency-Key 也 200。"""
    operation = "POST /v1/identities/resolve"
    assert operation in app_module.contract_operations()
    assert operation in app_module.served_operations()
    assert operation in app_module.routed_operations()
    assert operation not in app_module.pending_operations()
    assert operation not in app_module.implemented_write_operations()

    token = _seed(world)
    response = _call(
        world,
        "POST",
        "/v1/identities/resolve",
        token=token,
        body={"uids": ["Z9Z9Z9Z9Z9Z9Z9Z9"]},
    )
    assert response.status == 200, response.payload
    assert response.payload["identities"] == [
        {
            "exists": False,
            "uid": "Z9Z9Z9Z9Z9Z9Z9Z9",
            "status": "never_provisioned",
            "bindings": [],
            "owner_uid": "",
            "owner_display_name": "",
            "owner_nickname": "",
            "nickname": "",
            # 0.7.1 · #442 M6：投影恒带 attributes（最小投影 = {}）
            "attributes": {},
            # 0.7.3 · #425：投影恒带 last_seen_at_ms（最小投影 = null）
            "last_seen_at_ms": None,
        }
    ]


# ── 4c. #384 · 批量 Issue 任务计数读面（只读 GET 路由）──────────────────────


def test_issue_task_counts_is_a_read_route_served_from_the_contract(world: World):
    """新路由在契约 / 实现位里，走读侧鉴权，且写方法仍是 405 read_only。"""
    operation = "GET /v1/projects/{projectId}/issue-task-counts"
    assert operation in app_module.contract_operations()
    assert operation in app_module.served_operations()
    assert operation in app_module.routed_operations()
    assert operation not in app_module.pending_operations()
    assert operation not in app_module.implemented_write_operations()

    token = _seed(world)
    target = "/v1/projects/prj-1/issue-task-counts?issueIds=story-ghost"
    response = _call(world, "GET", target, token=token)
    assert response.status == 200, response.payload
    assert response.payload == {"items": [], "missing_ids": ["story-ghost"]}

    post = _call(world, "POST", target, token=token, body={})
    assert post.status == 405, post.payload
    assert post.payload["details"] == {
        "reason": "method_not_allowed",
        "method": "POST",
        "read_only": True,
    }


# ── 4d. 0.7.2 · Issue 按 ID 批量解析读面（只读 POST 路由）────────────────────


def test_issue_resolve_is_a_read_route_served_from_the_contract(world: World):
    """新路由在契约 / 实现位里，走读侧鉴权，其它方法 405 read_only。"""
    operation = "POST /v1/issues/resolve"
    assert operation in app_module.contract_operations()
    assert operation in app_module.served_operations()
    assert operation in app_module.routed_operations()
    assert operation not in app_module.pending_operations()
    assert operation not in app_module.implemented_write_operations()

    token = _seed(world)
    response = _call(
        world,
        "POST",
        "/v1/issues/resolve",
        token=token,
        body={"issue_ids": ["story-ghost"]},
    )
    assert response.status == 200, response.payload
    assert response.payload == {"items": [], "missing_ids": ["story-ghost"]}

    get = _call(world, "GET", "/v1/issues/resolve", token=token)
    assert get.status == 404, get.payload
    assert get.payload["code"] == "story_not_found"


# ── 5. 读侧零回归（本批只允许「加」，不允许「改」）────────────────────────


def test_read_side_is_unchanged(world: World):
    token = _seed(world)
    world.add_story("story-1", "prj-1", title="读了三年", status="active")
    world.add_phase("phase-1", "story-1")
    world.add_task("task-1", phase_id="phase-1", story_id="story-1")
    world.add_flow_binding("story-1", "coding-flow")
    world.add_event("story.created", resource_id="story-1", project_id="prj-1")

    projects = world.get("/v1/projects", token=token)
    assert projects.status == 200 and [i["id"] for i in projects.payload["items"]] == ["prj-1"]

    stories = world.get("/v1/projects/prj-1/stories", token=token)
    assert stories.status == 200 and [i["id"] for i in stories.payload["items"]] == ["story-1"]

    detail = world.get("/v1/stories/story-1", token=token)
    assert detail.status == 200, detail.payload
    assert detail.headers["ETag"].startswith('"rev=')
    assert [t["id"] for t in detail.payload["tasks"]] == ["task-1"]

    events = world.get("/v1/stories/story-1/events", token=token)
    assert events.status == 200 and events.payload["items"][0]["action"] == "story.created"

    flow = world.get("/v1/stories/story-1/flow", token=token)
    assert flow.status == 200 and flow.payload["flow"] == "coding-flow"

    ghost = world.get("/v1/stories/story-ghost", token=token)
    assert ghost.status == 404 and ghost.payload["code"] == "story_not_found"

    # 读侧 405 信封逐字不变（POST 到只读路由仍是 read_only=true）
    post_projects = _call(world, "POST", "/v1/projects", token=token, body={})
    assert post_projects.status == 405, post_projects.payload
    assert post_projects.payload["details"] == {
        "reason": "method_not_allowed",
        "method": "POST",
        "read_only": True,
    }

    # 完全不认识的路径仍是 404 unknown_route（不因为加了写路由就变成 405）
    unknown = _call(world, "POST", "/v1/nowhere", token=token, body={})
    assert unknown.status == 404, unknown.payload
    assert unknown.payload["details"]["reason"] == "unknown_route"


# ── 6. /openapi.json：公开、单一真源、与 yaml 深度相等 ────────────────────


def test_openapi_json_is_public_and_deeply_equal_to_the_contract(world: World):
    """不需要凭据，且**逐字段等于** yaml 解析结果（不裁剪、不补全、不手抄）。"""
    response = world.get("/openapi.json")
    assert response.status == 200, response.payload
    assert response.headers["Content-Type"].startswith("application/json")

    source = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    assert response.payload == source, "服务出去的文档与真源分叉了"

    # 路径集合也对得上「契约里声明的操作」——两边算，不写死名字
    assert set(response.payload["paths"]) == {
        operation.split(" ", 1)[1] for operation in app_module.contract_operations()
    }


def test_openapi_json_follows_the_contract_file(world: World, tmp_path, monkeypatch):
    """换一份契约文件，端点输出**跟着变** —— 证明它读的是文件，不是常量。"""
    document = yaml.safe_load(app_module.contract_path().read_text(encoding="utf-8"))
    document["paths"]["/v1/ghosts"] = {
        "get": {"responses": {"200": {"description": "ok"}}}
    }
    copy = tmp_path / "api-v1.yaml"
    copy.write_text(yaml.safe_dump(document, allow_unicode=True), encoding="utf-8")
    monkeypatch.setenv("SHEPHERD_API_CONTRACT_PATH", str(copy))

    response = world.get("/openapi.json")
    assert response.status == 200, response.payload
    assert "/v1/ghosts" in response.payload["paths"]
    assert response.payload == yaml.safe_load(copy.read_text(encoding="utf-8"))


def test_openapi_json_ignores_authorization_header(world: World):
    """公开端点：带一把假凭据也照常 200（不鉴权 = 不会因为凭据坏掉而 401）。"""
    response = world.get("/openapi.json", token="not-a-real-token")
    assert response.status == 200, response.payload
    assert "openapi" in response.payload
