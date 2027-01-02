"""对外 API · 应用层（传输无关：``(method, target, headers) → Response``）。

契约：``docs/contracts/api-v1.yaml``。本层只做三件事（设计 §3.2）：

1. **认证** —— 只读 ``Authorization``，其余一切（query / body / 普通 Header）不参与。
2. **参数校验** —— 只认白名单参数；``offset`` / 客户端自带 ``project_ids`` / ``uid`` 一律拒。
3. **调用读模型** —— SQL 全在 :mod:`shepherd.api.reads`；本层没有一条 SQL。
4. **写侧** —— 契约里的 11 个写操作**全部接上** ``flow/commands.py``（批次 B claims
   三件 / C run 四件 / D 交付验收三件 / E 改派一件）；契约里唯一的读操作
   ``GET /v1/operations/{key}`` 读的正是写侧落的那本幂等账，与写侧同批落地。
   ``/openapi.json`` 把契约文件**原样**转成 JSON 对外发布（单一真源，不手抄第二份）。
   🔴 **本层一条 SQL 都没有**：写库全部发生在命令服务的 ``BEGIN IMMEDIATE`` 事务里。

刻意不依赖任何 web 框架：传输层（``server.py``）用标准库，``import shepherd.cli``
不会连带引入 web 依赖。响应对象是纯数据（``Response``），因此契约测试可以绕开
socket 直接断言状态码/头/体。
"""

from __future__ import annotations

import hmac
import json
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit

from shepherd import identity_ownership as ownership
from shepherd import schema_baseline
from shepherd.api import audit as audit_sink
from shepherd.api import auth, db as db_access, errors, reads, status_semantics
from shepherd.approval import project_actions as approval_actions
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_env as branch_env
from shepherd.flow import agent_branch_store as branch_store
from shepherd.flow import agent_run_context
from shepherd.flow import agent_run_messages as run_messages
from shepherd.flow import agent_run_routes
from shepherd.flow import agent_wake_inbox as wake_inbox
from shepherd.flow import commands as flow_commands
from shepherd.flow import custom_fields as flow_custom_fields
from shepherd.flow import field_selection as flow_field_selection
from shepherd.flow import field_values as flow_field_values
from shepherd.flow import automation_config as flow_automation_config
from shepherd.flow import lifecycle_actions as flow_lifecycle
from shepherd.flow import pagination
from shepherd.flow import grant_ceiling
from shepherd.flow import gate_results as flow_gate_results
from shepherd.flow import subjects as flow_subjects
from shepherd.flow import subscriptions as flow_subscriptions
from shepherd.flow import status_policy as flow_status_policy
from shepherd.flow import workflow_config

SERVICE_NAME = "shepherd-api"
SERVICE_VERSION = "0.10.0"

#: 客户端**不得**用这些参数表达身份或范围（身份只来自凭据，范围只来自授权）。
FORBIDDEN_PARAMS: tuple[str, ...] = (
    "uid",
    "user",
    "user_id",
    "as",
    "on_behalf",
    "owner",
    "project_ids",
)

#: 智能体注册请求体里**绝不接受**的身份自述字段（#93a：身份只从已验签断言取）。
_ENROLLMENT_IDENTITY_FIELDS: frozenset[str] = frozenset(
    {"uid", "kind", "owner_uid", "status", "grants", "handle", "display_name", "sub"}
)

_TEMPLATE_PARAM = re.compile(r"\{([^/}]+)\}")

#: ``POST /v1/identities/resolve`` 单次最多解析的 uid 数（#377）。
IDENTITY_RESOLVE_MAX = 200

#: ``GET /v1/projects/{projectId}/issue-task-counts`` 的 ``issueIds`` 原始项上限（#384）。
ISSUE_TASK_COUNTS_MAX = 200

#: ``POST /v1/issues/resolve`` 单次最多解析的 Issue id 数（0.7.2）。
ISSUE_RESOLVE_MAX = 200

#: 0.7.2 · #425 · 项目范围身份枚举可收窄的身份种类。``identity_store.KINDS`` 里的
#: ``app``（应用型主体：内核通知 / MCP 工具面）不属于「项目成员目录」，不开放过滤。
PROJECT_IDENTITY_KINDS: tuple[str, ...] = ("human", "agent")

#: OpenAPI ``paths`` 下允许出现的方法键（用来从契约里枚举操作）。
_HTTP_METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})

#: 时间戳查询参数（``since`` / ``until``，epoch ms）的上界：只用于挡住明显非法的
#: 巨值（``_query_int`` 的越界 400），不设业务含义。
_MAX_EPOCH_MS = 2**62


def _compile_template(template: str) -> re.Pattern[str]:
    """``/v1/tasks/{taskId}/claims`` ⇒ 锚定正则（占位符只吃一段，不吃 ``/``）。"""
    parts: list[str] = []
    for chunk in _TEMPLATE_PARAM.split(template):
        if not chunk:
            continue
        if _TEMPLATE_PARAM.fullmatch("{" + chunk + "}"):
            parts.append(r"([^/]+)")
        else:
            parts.append(re.escape(chunk))
    return re.compile("^" + "".join(parts) + "$")


@dataclass(frozen=True)
class RouteSpec:
    """一条路由：方法 + **契约形状**的路径模板 + 处理名。

    ``template`` 一律照 ``api-v1.yaml`` 写（``/v1/tasks/{taskId}/claims``）——
    这样路由表与契约可以直接做集合差，覆盖度 :func:`contract_coverage` 是算出来的，
    不是手抄出来的。
    """

    method: str
    template: str
    handler: str
    body_required: bool = False
    public: bool = False
    #: 是否判**归属级**（#28 P2a）。缺省 ``True``；``False`` 只开在「申请归属」这一个
    #: 端点上 —— 尚未绑定的 agent 要能发起申请，否则「先有绑定才能申请绑定」是死锁。
    #: 关掉它**不关**凭据级 / 账号级 / ``kind == "agent"`` / 路径 uid 与凭据 uid 一致
    #: （后两条在 handler 里判，见 :meth:`ApiApp._request_ownership`）。
    check_ownership: bool = True
    #: 是否同时接受绑定前 bootstrap 受众（#93b）。缺省 ``False``：**只有**两个例外
    #: 路由打开 —— ``POST /v1/agents/{agentUid}/ownership-requests`` 与
    #: ``GET /v1/agent-ownership/requests/{requestId}``。其余端点拿到 bootstrap 凭据
    #: 一律 401 ``audience_mismatch``。
    accepts_bootstrap: bool = False
    pattern: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "pattern", _compile_template(self.template))

    @property
    def key(self) -> str:
        """契约里的操作标识：``"POST /v1/tasks/{taskId}/claims"``。"""
        return f"{self.method} {self.template}"

    @property
    def param_names(self) -> tuple[str, ...]:
        return tuple(_TEMPLATE_PARAM.findall(self.template))


#: 读侧路由（**本批一字不改**：路径 / 状态码 / 信封仍由这些 handler 决定）。
_READ_ROUTES: tuple[RouteSpec, ...] = (
    RouteSpec("GET", "/health", "health", public=True),
    RouteSpec("GET", "/ready", "ready", public=True),
    #: 公开的契约文档（与 /health /ready 同级：不需要鉴权 —— 它就是「怎么调」本身）。
    #: 内容**从 api-v1.yaml 原样转出**，不做第二份手抄（见 :func:`openapi_document`）。
    RouteSpec("GET", "/openapi.json", "openapi", public=True),
    #: 门户换票：门户服务端持共享密钥，为主体换一把**短票据**（不建身份、不铸号）。
    #: 公开路由（不带业务凭据），但必须出示门户密钥；未配置密钥 ⇒ 503（fail closed）。
    RouteSpec("POST", "/v1/auth/exchange", "auth_exchange", body_required=True, public=True),
    #: 智能体绑定后换票（#93b）：接受 bootstrap 凭据（成功即消费）或当前 revision 的
    #: 普通 agent 凭据，按现值铸一把短 TTL 内核受众票。公开路由（自己解析 bearer，
    #: 不走普通 gate）；只认 ``kind=agent`` + active 归属绑定。
    RouteSpec(
        "POST", "/v1/auth/agent-exchange", "agent_exchange", body_required=True, public=True
    ),
    #: 智能体自助注册（#93a）：可信 issuer 携带 HS256 断言自助建身份 + 映射并取
    #: bootstrap 凭据。与门户换票同形：公开路由（不走普通 bearer 鉴权），
    #: 凭断言头与 ``SHEPHERD_AGENT_ENROLLMENT_SECRETS`` 验签；未配置 ⇒ 503。
    RouteSpec("POST", "/v1/agent-enrollments", "agent_enrollment", public=True),
    RouteSpec("GET", "/v1/projects", "projects"),
    #: 0.7.3 · #425 · 全局身份目录（**整库**枚举）：只对「``kind='app'`` active 且
    #: ``app_profiles.scopes`` 精确含 ``identity:directory:read``」的凭据开放（其余一律
    #: 403 ``forbidden`` / ``identity_directory_scope_required``）。静态路径、比
    #: ``/v1/identities/{uid}`` 少一段 ⇒ 排在单段通配之前（与 lookup / resolve 同层）。
    RouteSpec("GET", "/v1/identities", "identity_directory"),
    #: 外部身份只读解析（issuer/tenant/sub → uid）：门户在**没有 uid** 时问
    #: 「这个人开通了没有」。排在 ``/v1/identities/{uid}`` 之前 —— 后者是单段通配，
    #: 放前面会把 ``lookup`` 当成一个 uid（静默 200 exists:false，比报错更坏）。
    RouteSpec("GET", "/v1/identities/lookup", "identity_lookup"),
    #: #377 · 批量身份解析（**只读**）：``{"uids": [...]}`` → 同形状身份投影数组
    #: （含 ``owner_uid`` / ``owner_display_name``）。任意已登录调用者可用（D2）；
    #: 不进写侧审批 / 幂等。与 lookup 同理排在单段通配之前。
    RouteSpec("POST", "/v1/identities/resolve", "identity_resolve", body_required=True),
    #: 身份只读查询（**绝不建号**）：门户用它确认「这个人开通了没有」。
    RouteSpec("GET", "/v1/identities/{uid}", "identity_detail"),
    #: 0.7.1 · #442 identity 全局属性（M6）：任意已认证可读，可见性在 §9.2 裁剪层。
    RouteSpec(
        "GET", "/v1/identities/{uid}/attributes", "get_identity_attributes"
    ),
    # 契约外（未进 api-v1.yaml）：状态语义自查表。刻意保留，并在一致性测试里
    # 显式登记为 UNCONTRACTED_SERVED ——「实现多出来的接口」也必须留痕。
    RouteSpec("GET", "/v1/meta/status-semantics", "status_semantics"),
    RouteSpec("GET", "/v1/projects/{projectId}/issues", "project_stories"),
    #: 0.5.2 · #384 · 一页 Issue 的任务计数聚合读面（消除列表页逐行 detail GET 的 N+1）。
    #: 可见性过滤与计数在同一条 SQL 里（与 list_issues 同一道授权门）。
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/issue-task-counts",
        "project_issue_task_counts",
    ),
    RouteSpec("GET", "/v1/projects/{projectId}/issues/{issueNumber}", "project_issue_detail"),
    RouteSpec("GET", "/v1/projects/{projectId}/versions", "project_versions"),
    RouteSpec(
        "GET", "/v1/projects/{projectId}/versions/{versionId}", "project_version_detail"
    ),
    #: 0.7.2 · 迁移 070 · Sprint（时间承诺轴，与 Version 交付轴分开）：只读列表 + 详情。
    RouteSpec("GET", "/v1/projects/{projectId}/sprints", "project_sprints"),
    RouteSpec(
        "GET", "/v1/projects/{projectId}/sprints/{sprintId}", "project_sprint_detail"
    ),
    RouteSpec("GET", "/v1/projects/{projectId}/stories", "project_stories"),
    #: 0.7.2 · Issue 按 ID 批量只读解析（**读路由**，不走写侧审批 / 幂等）：
    #: ``{"issue_ids": [...], "include"?: "fields"}`` → ``{"items", "missing_ids"}``。
    #: 对齐 `POST /v1/identities/resolve`，排在 `/v1/issues/{issueId}` 之前。
    RouteSpec("POST", "/v1/issues/resolve", "issue_resolve", body_required=True),
    RouteSpec("GET", "/v1/issues/{issueId}", "story_detail"),
    RouteSpec("GET", "/v1/stories/{storyId}", "story_detail"),
    RouteSpec("GET", "/v1/issues/{issueId}/flow", "story_flow"),
    RouteSpec("GET", "/v1/stories/{storyId}/flow", "story_flow"),
    RouteSpec("GET", "/v1/issues/{issueId}/events", "story_events"),
    RouteSpec("GET", "/v1/stories/{storyId}/events", "story_events"),
    #: 054（0.4.0）· Issue 级门禁结论历史（只追加、倒序）；gateKey ∈ review | qa。
    RouteSpec("GET", "/v1/issues/{issueId}/gates/{gateKey}/decisions", "issue_gate_decisions"),
    #: 幂等结果查询（批次 E）：只读幂等表，**不重放副作用**。
    RouteSpec("GET", "/v1/operations/{key}", "idempotency_result"),
    # #28 P2a · 归属只读：绑定（agent 本人或当前 owner 可读）与请求（发起 agent 或
    # 目标 owner 可读）。两者都走完整体检 —— 未绑定的 agent 在这里仍会被 gate 拒，
    # 拒绝码 ``agent_not_bound`` 按规定映射 404（这个资源确实不存在）。
    RouteSpec("GET", "/v1/agents/{agentUid}/ownership", "agent_ownership"),
    #: #93b · 唯一读侧 bootstrap 例外：发起 agent 用 bootstrap 凭据读**自己的**申请
    #: （``check_ownership=False`` 只解开归属级死锁；handler 仍按
    #: ``who.uid == row.agent_uid`` / ``who.uid == row.target_owner_uid`` 限可见性）。
    #: 目标 owner human 继续用普通受众读取。
    RouteSpec(
        "GET",
        "/v1/agent-ownership/requests/{requestId}",
        "ownership_request",
        check_ownership=False,
        accepts_bootstrap=True,
    ),
    # #28 P2b · owner 反查：某个人名下的绑定清单。可见性只有一个人 —— 路径 uid
    # 必须与凭据 uid 逐字相等；读别人的名册不做（那不是「可见性问题」，是越权）。
    RouteSpec("GET", "/v1/owners/{ownerUid}/agents", "owner_agents"),
    # #321 · owner 侧待确认归属请求列表（只读自己的）：可见性判据与 owner_agents
    # 同一条（路径 uid = 凭据 uid、kind == human）；状态过滤按 #320 同源
    # ``effective_status`` 派生，读面不写库。
    RouteSpec(
        "GET",
        "/v1/owners/{ownerUid}/ownership-requests",
        "owner_ownership_requests",
    ),
    # 044 · 0.3.0 S0：子智能体分支只读基础视图（owner 隔离，见 reads.list_agent_branches）。
    # `/audit` 排在 `{branchId}` 之前（多段路径先匹配），避免被当成 branchId。
    RouteSpec("GET", "/v1/agent-branches", "agent_branch_list"),
    # 0.3.0 · S2c1 · 分支树的只读投影（branch + 挂在分支上的 runs 森林）
    RouteSpec("GET", "/v1/agent-branches/{branchId}/tree", "agent_branch_tree"),
    RouteSpec("GET", "/v1/agent-branches/{branchId}/audit", "agent_branch_audit"),
    # 0.3.0 · S2d2 · 分支验收任务列表（owner 隔离；含历史 decided）
    RouteSpec(
        "GET",
        "/v1/agent-branches/{branchId}/acceptance-tasks",
        "agent_branch_acceptance_tasks",
    ),
    # 0.3.0 · S2e1 · 分支合回记录列表（owner 隔离；含失败/冲突记录）
    RouteSpec(
        "GET",
        "/v1/agent-branches/{branchId}/merges",
        "agent_branch_merges",
    ),
    RouteSpec("GET", "/v1/agent-branches/{branchId}", "agent_branch_detail"),
    # 0.3.0 · S1a：agent run 生命周期只读视图（owner 隔离；不可见 ≡ 404
    # ``agent_run_not_found``，不泄露存在性）。
    RouteSpec("GET", "/v1/agent-runs", "agent_run_list"),
    # 0.3.0 · S2c1 · 观测面（0.3.0 S2c）：run 子树 / 长轮询 wait / 父 run 的 wake inbox。
    # 静态子路径排在 ``{runId}`` 详情之前（多段先匹配）。
    RouteSpec("GET", "/v1/agent-runs/{runId}/tree", "agent_run_tree"),
    RouteSpec("GET", "/v1/agent-runs/{runId}/wait", "agent_run_wait"),
    RouteSpec("GET", "/v1/agent-runs/{runId}/wake-inbox", "agent_run_wake_inbox"),
    # 0.3.0 · S2c2 · run 指令消息（默认 queued + delivered；owner 可读）
    RouteSpec("GET", "/v1/agent-runs/{runId}/messages", "agent_run_messages"),
    # 0.3.0 · S2d1 · 结构化 handoff manifest（owner 隔离；返回 manifest 元数据与 digest）
    RouteSpec("GET", "/v1/agent-runs/{runId}/handoff", "agent_run_handoff"),
    RouteSpec("GET", "/v1/agent-runs/{runId}", "agent_run_detail"),
    # 0.3.0 · S2a：route 目录只读视图（只暴露名字 + 一行描述；owner / profile 隔离）
    RouteSpec("GET", "/v1/agent-run-routes", "agent_run_routes"),
    # #110b · owner-tier 项目动作审批请求（项目作用域）：owner 可见全部，
    # 其他项目成员只可见自己发起的；详情 owner 或 requester 可见。
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/approval-requests",
        "project_approval_requests",
    ),
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/approval-requests/{approvalId}",
        "project_approval_request_detail",
    ),
    # #128 项目成员查询（可见性同项目读：非成员 404，不泄露其他项目成员）
    RouteSpec("GET", "/v1/projects/{projectId}/members", "project_members"),
    # 0.7.2 · #425 · 项目范围身份枚举：有效成员 × 身份投影 + ``project_role``
    # （``project:read``；非成员 / 项目不存在 ⇒ 404 project_not_found）。
    RouteSpec("GET", "/v1/projects/{projectId}/identities", "project_identities"),
    # 成员变更事件读回：必须排在 /members/{subjectUid} 之前，
    # 否则 events 会被当成一个成员 uid。
    RouteSpec(
        "GET", "/v1/projects/{projectId}/members/events", "project_member_events"
    ),
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/members/{subjectUid}",
        "project_member_detail",
    ),
    # 0.5.0 · #315B · Task 执行读面（claims / runs / agent_runs 三层派生；只读）
    RouteSpec("GET", "/v1/tasks/{taskId}/execution", "task_execution"),
    # 0.5.0 · #317 4A · 项目级事件流（跨 Issue 的全部 project_id 事件；只读）
    RouteSpec("GET", "/v1/projects/{projectId}/events", "project_events"),
    #: 0.8.2 · #541 · 项目内的业务 4xx 拒绝（``api_rejections``；只读、维护者档
    #: ``audit:read``）：把错误信封里的 ``X-Request-Id`` 变成可反查的账本行。
    RouteSpec(
        "GET", "/v1/projects/{projectId}/audit/rejections", "project_audit_rejections"
    ),
    # 0.5.0 · #317 4B · 内核事件订阅定义读面（只投影策略字段；`subscription_not_found`）
    RouteSpec(
        "GET", "/v1/projects/{projectId}/subscriptions", "project_subscriptions"
    ),
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/subscriptions/{subscriptionId}",
        "project_subscription_detail",
    ),
    # 0.6.0 · #407 M1c · 全局工作流配置读面（状态 / 角色 / 预设 / 策略目录）
    RouteSpec("GET", "/v1/workflow", "workflow_catalog"),
    # 0.6.0 · #407 M1c · 项目策略绑定清单（可见性同项目读）
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/workflow-bindings",
        "project_workflow_bindings",
    ),
    # 0.6.0 · #407 M1c · 单 Issue 的工作流投影（策略 / 可用迁移 / Issue 角色）
    RouteSpec("GET", "/v1/issues/{issueId}/workflow", "issue_workflow"),
    # 0.7.1 - #260 M3 - custom field value read surface (values + history; Issue / Task)
    RouteSpec("GET", "/v1/issues/{issueId}/fields", "issue_fields"),
    RouteSpec("GET", "/v1/issues/{issueId}/fields/{key}/history", "issue_field_history"),
    RouteSpec("GET", "/v1/tasks/{taskId}/fields", "task_fields"),
    RouteSpec("GET", "/v1/tasks/{taskId}/fields/{key}/history", "task_field_history"),
    # 0.6.0 · #419 · 项目角色启用选择读面（selection + 有效角色 + unavailable_references）
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/workflow-roles",
        "project_workflow_roles",
    ),
    # 0.7.0 · #432 M1 · 事件自动化规则配置读面（项目内规则清单 / 单条规则详情）
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/automation-rules",
        "project_automation_rules",
    ),
    # 0.7.0 · #432 M2 · 规则只读预览（dry-run）：只评估、不写 run、不动游标、不执行动作
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/automation-rules/{ruleId}/dry-run",
        "project_automation_rule_dry_run",
    ),
    RouteSpec(
        "GET",
        "/v1/projects/{projectId}/automation-rules/{ruleId}",
        "project_automation_rule_detail",
    ),
    # 0.7.0 · #432 M1 · 自动化事件目录（全局公共目录，任意已认证调用者；只读）
    RouteSpec("GET", "/v1/automation/event-types", "automation_event_types"),
    # 0.7.1 · #260 M2 · 自定义字段：全局定义目录 / 单条定义 / usage（治理读面）
    RouteSpec("GET", "/v1/custom-fields", "custom_fields_catalog"),
    RouteSpec("GET", "/v1/custom-fields/{fieldId}", "custom_field_detail"),
    RouteSpec("GET", "/v1/custom-fields/{fieldId}/usage", "custom_field_usage"),
    # 0.7.1 · #260 M2 · 项目字段选择读面（selection + 逐字段 selected/available + 不可用引用）
    RouteSpec("GET", "/v1/projects/{projectId}/fields", "project_fields"),
)

#: 写侧**已接业务**的路由（批次 B：claims 三个操作；批次 C：run 生命周期四个；
#: 批次 D：交付 / 建验收 / 落结论三个；批次 E：改派一个；
#: 指派三态补齐：拒绝一个）。
#: 命中后：鉴权 → 传输解析 → ``flow/commands.py``（事务与 SQL 全在那边）。
_IMPLEMENTED_WRITE_ROUTES: tuple[RouteSpec, ...] = (
    # 0.9.1 · #593 · M2：active human 本人开通 agent 身份（写 identity.db，
    # 归属类 handler：``_OWNERSHIP_WRITE_HANDLERS``）。静态路径 ``/v1/identities``
    # 与 ``POST /v1/identities/resolve``（多一段）不互相遮蔽；GET 目录照旧。
    RouteSpec("POST", "/v1/identities", "create_agent_identity", body_required=True),
    # #386 · 身份昵称（用户自选展示名）：本人或 active owner 可改；只写
    # ``identities.nickname``，不碰 ``display_name`` / ``handle``。
    RouteSpec("PATCH", "/v1/identities/{uid}", "update_identity_nickname",
              body_required=True),
    # 0.7.1 · #442 identity 全局属性写面（M6）：body 闭集 + Idempotency-Key 必填；
    # source 由主体推导；HTTP 面 override: true 一律 403 platform_admin_required。
    RouteSpec(
        "PUT",
        "/v1/identities/{uid}/attributes",
        "set_identity_attributes",
        body_required=True,
    ),
    RouteSpec(
        "POST", "/v1/projects/{projectId}/issues", "create_issue", body_required=True
    ),
    # Issue 编辑（#43 + #47）：改 title / content / type。body 白名单四字段，
    # 未知字段 400；`Idempotency-Key` + `If-Match` 两个头**都必填**（编辑是并发敏感动作）。
    RouteSpec(
        "PATCH", "/v1/issues/{issueId}", "update_issue", body_required=True
    ),
    RouteSpec("POST", "/v1/tasks/{taskId}/claims", "claim_task", body_required=True),
    RouteSpec("DELETE", "/v1/claims/{claimId}", "release_claim", body_required=True),
    RouteSpec("POST", "/v1/claims/{claimId}/runs", "start_run", body_required=True),
    RouteSpec("POST", "/v1/runs/{runId}/heartbeat", "run_heartbeat", body_required=True),
    RouteSpec("POST", "/v1/runs/{runId}/block", "run_block", body_required=True),
    # 契约这一小节**没有** requestBody（只是通知，没有 fence 可比）⇒ 空 body 合法
    RouteSpec("POST", "/v1/runs/{runId}/stop-request", "run_stop_request"),
    RouteSpec("POST", "/v1/runs/{runId}/stop-confirm", "run_stop_confirm", body_required=True),
    RouteSpec("POST", "/v1/tasks/{taskId}/deliveries", "submit_delivery", body_required=True),
    RouteSpec(
        "POST", "/v1/deliveries/{deliveryId}/acceptances", "create_acceptance", body_required=True
    ),
    RouteSpec(
        "POST", "/v1/acceptances/{acceptanceId}/verdict", "record_verdict", body_required=True
    ),
    # 036 阶段 4 · 联调 Gate 结论（只追加）。binding / gate 都在路径上，body 只给结论。
    RouteSpec(
        "POST",
        "/v1/issues/{issueId}/flow-bindings/{bindingId}/gates/{gateKey}/decisions",
        "record_gate_decision",
        body_required=True,
    ),
    # 生命周期基座 · Flow 绑定：绑定时刻固定版本；换绑 = 新行 + 旧行 superseded。
    RouteSpec("POST", "/v1/issues/{issueId}/flow-bindings", "bind_flow", body_required=True),
    # 停用绑定：只标 superseded，不原地改版本（reason 可选 ⇒ body 非必填）。
    RouteSpec(
        "POST",
        "/v1/issues/{issueId}/flow-bindings/{bindingId}/supersede",
        "supersede_binding",
    ),
    # 生命周期迁移：actionKey ∈ start / resolve / confirm / reopen，按词表分派。
    RouteSpec(
        "POST",
        "/v1/issues/{issueId}/transitions/{actionKey}",
        "transition_issue",
        body_required=True,
    ),
    # 0.7.0 · #434 M5：管理员状态纠错（maintainer+；任意来源 → 项目有效目录内任意状态；
    # 强制 reason + 审计；不是 reopen 语义、不走迁移矩阵）
    RouteSpec(
        "POST",
        "/v1/issues/{issueId}/status-corrections",
        "correct_issue_status",
        body_required=True,
    ),
    # 054（0.4.0）· Issue 级 Review / QA 门禁判定（设计 §3.2.1 / §六）。
    # pass ⇒ reviewed / accepted；rework ⇒ reopen（reopen_count + 1，旧 pass 失效）。
    RouteSpec("POST", "/v1/issues/{issueId}/review", "issue_review", body_required=True),
    RouteSpec("POST", "/v1/issues/{issueId}/qa", "issue_qa", body_required=True),
    # 0.8.3 · #434 M1 · done Issue 事后门禁 verdict 补记（late verdict）：只允许
    # decision=pass、status=done 且未归档；追加 verdict_origin='late' 结论行（不改状态）。
    RouteSpec(
        "POST",
        "/v1/issues/{issueId}/gates/{gateKey}/late-verdicts",
        "issue_gate_late_verdict",
        body_required=True,
    ),
    # 0.4.0 · 卡 7：Issue 级门禁策略覆盖（review_policy / qa_policy + reason；maintainer）
    RouteSpec(
        "PATCH",
        "/v1/issues/{issueId}/gate-policy",
        "update_issue_gate_policy",
        body_required=True,
    ),
    # Issue 负责人（需求 / 缺陷）：assignee_uid 空串 = 撤销指派
    RouteSpec(
        "POST", "/v1/issues/{issueId}/assign", "assign_issue", body_required=True
    ),
    RouteSpec("POST", "/v1/tasks/{taskId}/reassign", "reassign_task", body_required=True),
    # 拒绝指派（指派三态的第三态）：契约里 requestBody 非必填（reason 可选）
    RouteSpec("POST", "/v1/tasks/{taskId}/decline", "decline_task"),
    # 053（0.4.0 · #284）：Task 生命周期 —— 追加 Task / 取消 / 拒绝（两个终态）
    RouteSpec("POST", "/v1/issues/{issueId}/tasks", "append_task", body_required=True),
    RouteSpec("POST", "/v1/tasks/{taskId}/cancel", "cancel_task", body_required=True),
    RouteSpec("POST", "/v1/tasks/{taskId}/refuse", "refuse_task", body_required=True),
    # 0.6.0 · #411：同项目跨 Issue 移动 Task（task:reassign；保留 task_key / role_key /
    # assignee；phase_id 可选；Idempotency-Key 必填，If-Match 可选）
    RouteSpec("POST", "/v1/tasks/{taskId}/move", "move_task", body_required=True),
    # Idempotency-Key + If-Match 都必填；格式/唯一性在命令层校验）
    RouteSpec("POST", "/v1/tasks/{taskId}/task-key", "rekey_task", body_required=True),
    # 0.5.3 · #401：Task / Phase 标题编辑（body 白名单只认 title；If-Match 必填）
    RouteSpec("PATCH", "/v1/tasks/{taskId}", "update_task_title", body_required=True),
    RouteSpec("PATCH", "/v1/phases/{phaseId}", "update_phase_title", body_required=True),
    # 0.4.5 · #362：Task 自完成 —— assignee（或 maintainer）直接把 Task 标 resolved
    # （复用 progress 路径的 record_task_resolved；body 可选，Idempotency-Key 必填）
    RouteSpec("POST", "/v1/tasks/{taskId}/complete", "complete_task"),
    # 项目运行模式（solo 个人 / team 协作）：maintainer+ 可改（#110），body 只有 operating_mode
    RouteSpec("PATCH", "/v1/projects/{projectId}", "update_project", body_required=True),
    # 052（0.4.0 · #246/#283）：项目级 Task 编号 / 必填设置（task_key_mode / task_required / ...）
    RouteSpec(
        "PATCH",
        "/v1/projects/{projectId}/task-settings",
        "update_task_settings",
        body_required=True,
    ),
    # 项目显示名（042）：改 display_name（可变 / 不唯一）；body 出现 name ⇒ 422 name_immutable
    RouteSpec(
        "POST", "/v1/projects/{projectId}/rename", "set_project_display_name", body_required=True
    ),
    # 删除项目：owner；项目内不能有未删除 Issue（先 batch-delete）
    RouteSpec("DELETE", "/v1/projects/{projectId}", "delete_project", body_required=True),
    # 批量删除项目内 Issue：owner 清理项目的前置步骤；all=true 需带 expected_count
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/issues/batch-delete",
        "batch_delete_issues",
        body_required=True,
    ),
    # #110b · owner-tier 项目动作审批请求：仅 active human 项目 owner 可决定
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/approval-requests/{approvalId}/decision",
        "decide_project_action_approval",
        body_required=True,
    ),
    # 项目版本（target version）：项目级实体 + Issue 目标关系
    RouteSpec(
        "POST", "/v1/projects/{projectId}/versions", "create_version", body_required=True
    ),
    RouteSpec(
        "PATCH",
        "/v1/projects/{projectId}/versions/{versionId}",
        "update_version",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/versions/{versionId}/start",
        "start_version",
        body_required=False,
    ),
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/versions/{versionId}/archive",
        "archive_version",
        body_required=False,
    ),
    # 064 · 版本发布动作：受守卫（目标 Issue 全 done + 无完成门禁），写 released_by 等
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/versions/{versionId}/release",
        "release_version",
        body_required=False,
    ),
    # Issue 的目标版本：PUT 设置、DELETE 清空；历史关系不删除。
    RouteSpec(
        "PUT", "/v1/issues/{issueId}/target-version", "set_target_version", body_required=True
    ),
    RouteSpec(
        "DELETE",
        "/v1/issues/{issueId}/target-version",
        "clear_target_version",
        body_required=False,
    ),
    # 0.7.2 · 迁移 070 · 项目 Sprint 写面（§8.5）：建 / 改计划字段 / start / close。
    RouteSpec(
        "POST", "/v1/projects/{projectId}/sprints", "create_sprint", body_required=True
    ),
    RouteSpec(
        "PATCH",
        "/v1/projects/{projectId}/sprints/{sprintId}",
        "update_sprint",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/sprints/{sprintId}/start",
        "start_sprint",
        body_required=False,
    ),
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/sprints/{sprintId}/close",
        "close_sprint",
        body_required=False,
    ),
    # Issue 的 Sprint 归属：PUT 设置、DELETE 清空；换 Sprint 保留历史关系。
    RouteSpec(
        "PUT", "/v1/issues/{issueId}/sprint", "set_sprint", body_required=True
    ),
    RouteSpec(
        "DELETE",
        "/v1/issues/{issueId}/sprint",
        "clear_sprint",
        body_required=False,
    ),
    # #28 P2a · 归属请求 / 确认 / 拒绝（revoke 与 owner 反查留 P2b）。
    # 🔴 三件里**只有「申请」**关归属级：未绑定的 agent 必须先能发起申请。
    RouteSpec(
        "POST",
        "/v1/agents/{agentUid}/ownership-requests",
        "request_ownership",
        body_required=True,
        check_ownership=False,
        accepts_bootstrap=True,
    ),
    RouteSpec(
        "POST",
        "/v1/agent-ownership/requests/{requestId}/confirm",
        "confirm_ownership",
    ),
    RouteSpec(
        "POST",
        "/v1/agent-ownership/requests/{requestId}/reject",
        "reject_ownership",
    ),
    # #28 P2b · 撤销归属（当前 owner 本人）。**完整五级 gate**：撤销改的是一条
    # 已存在的绑定，没有 bootstrap 例外可讲；``check_ownership=False`` 仍只有「申请」一处。
    # 请求体可选（``{"reason": "..."}``）⇒ ``body_required=False``。
    # 🔴 HTTP **不开放 admin 撤销**：API 没有 admin 凭据种类，管理员撤销走 CLI
    # （``shepherd ownership revoke --admin``），不为一个端点凭空造一个身份种类。
    RouteSpec("DELETE", "/v1/agents/{agentUid}/ownership", "revoke_ownership"),
    # #51 P5b · owner 自管授权：**完整替换**授权集合（PUT 语义）。完整六级 gate；
    # 只有当前 owner 本人能调，且每个作用域都要过 owner 天花板（``flow/grant_ceiling``）。
    # 请求体必需（``grants`` + ``expected_revision``）⇒ ``body_required=True``。
    RouteSpec(
        "PUT",
        "/v1/agents/{agentUid}/ownership/grants",
        "set_ownership_grants",
        body_required=True,
    ),
    # #395 · 默认授权开关（agent 长期以 owner 身份操作的 standing delegation）。
    # 打开 = 给该 agent 加一行 ``(owner:delegate, owner)``；关闭 = 只删这一行。
    # 同样只有当前 owner 本人（human）能调，同样过 owner 天花板、抬 revision、落 grant 事件。
    RouteSpec(
        "PUT",
        "/v1/agents/{agentUid}/ownership/default-authorization",
        "set_default_authorization",
        body_required=True,
    ),
    # 0.9.1 · #593 · M3 · owner 为自有 agent 铸造长期 kernel key（追加语义）。
    # 请求体可选（``{"label": "..."}``）⇒ ``body_required=False``；明文只回一次。
    # 排在 ``/keys/rotate`` 之前无所谓：路由是锚定正则（占位符只吃一段），两者不遮蔽。
    RouteSpec("POST", "/v1/agents/{agentUid}/keys", "create_agent_key"),
    # 0.9.1 · #593 · M3 · owner 重置 / 重新生成（lost-key reset）：**不需要旧 key**，
    # 撤销该 agent 全部 active 凭据（含 bootstrap）再铸一把新的。
    RouteSpec("POST", "/v1/agents/{agentUid}/keys/rotate", "rotate_agent_key"),
    # #128 项目成员管理（owner 直通；maintainer+ 非 owner 走 202 审批）
    RouteSpec(
        "PUT",
        "/v1/projects/{projectId}/members/{subjectUid}",
        "put_project_member",
        body_required=True,
    ),
    RouteSpec(
        "DELETE",
        "/v1/projects/{projectId}/members/{subjectUid}",
        "delete_project_member",
        body_required=True,
    ),
    # 0.3.0 · S2b2 · branch + worktree + file_scope（POST /v1/agent-branches）
    RouteSpec("POST", "/v1/agent-branches", "agent_branch_create", body_required=True),
    # 0.3.0 · S2b3 · branch env recipe（verify 重算指纹 + 跑 prepare/verify；
    # cleanup 只清环境、不删 worktree）。body 可空（空对象）。
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/env:verify",
        "agent_branch_env_verify",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/env:cleanup",
        "agent_branch_env_cleanup",
        body_required=True,
    ),
    # 0.3.0 · F1 · #208 · env 基线推进（重算当前 head 指纹并持久化；仅需返工分支）
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/env:rebaseline",
        "agent_branch_env_rebaseline",
        body_required=True,
    ),
    # 0.3.0 · S1a · agent run 生命周期（create / claim / heartbeat / finish / cancel）。
    # 创建按 body ``request_id`` 幂等；claim / heartbeat / finish 由持有 attempt 的
    # worker 调用，旧 attempt 一律 409 stale_attempt；cancel 默认级联子树。
    RouteSpec("POST", "/v1/agent-runs", "agent_run_create", body_required=True),
    # 0.3.0 · S2a · route 解析预览（只解析不落库；与 create 共用同一解析判据）。
    RouteSpec("POST", "/v1/agent-runs/preview", "agent_run_preview", body_required=True),
    # 0.3.0 · S2b1 · context manifest 解析预览 / 一次性 attach（write-once）。
    RouteSpec(
        "POST",
        "/v1/agent-runs/context-manifest:preview",
        "agent_context_preview",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/agent-runs/{runId}/context-manifest",
        "agent_context_attach",
        body_required=True,
    ),
    RouteSpec("POST", "/v1/agent-runs/{runId}/claim", "agent_run_claim", body_required=True),
    RouteSpec(
        "POST",
        "/v1/agent-runs/{runId}/heartbeat",
        "agent_run_heartbeat",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/agent-runs/{runId}/attempts/{attemptId}/finish",
        "agent_run_finish",
        body_required=True,
    ),
    RouteSpec("POST", "/v1/agent-runs/{runId}/cancel", "agent_run_cancel"),
    # 0.3.0 · S1b · checkpoint / effect / reconcile / pause / resume
    RouteSpec(
        "POST",
        "/v1/agent-runs/{runId}/checkpoints",
        "agent_checkpoint_create",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/agent-runs/{runId}/checkpoints/{checkpointId}/verify",
        "agent_checkpoint_verify",
    ),
    RouteSpec(
        "POST",
        "/v1/agent-runs/{runId}/checkpoints/{checkpointId}/invalidate",
        "agent_checkpoint_invalidate",
    ),
    RouteSpec(
        "POST", "/v1/agent-runs/{runId}/effects", "agent_effect_intent", body_required=True
    ),
    RouteSpec(
        "POST",
        "/v1/agent-runs/{runId}/effects/{effectKey}/resolve",
        "agent_effect_resolve",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/agent-runs/{runId}/effects/{effectKey}/reconcile",
        "agent_effect_reconcile",
        body_required=True,
    ),
    RouteSpec("POST", "/v1/agent-runs/{runId}/pause", "agent_run_pause"),
    RouteSpec("POST", "/v1/agent-runs/{runId}/resume", "agent_run_resume"),
    # 0.3.0 · S2c1 · 步骤边界进度（append-only 事件；不写回 run.status）
    RouteSpec("POST", "/v1/agent-runs/{runId}/progress", "agent_run_progress", body_required=True),
    # 0.3.0 · S2c1 · 父 run 唤醒收件箱 ack（按 wake_id / wake_ids 或 all=true）
    RouteSpec("POST", "/v1/agent-runs/{runId}/wake-inbox:ack", "agent_run_wake_ack"),
    # 0.3.0 · S2c2 · run 指令消息入队 / ack（checkpoint 边界投递）
    RouteSpec("POST", "/v1/agent-runs/{runId}/messages", "agent_run_message_create", body_required=True),
    RouteSpec("POST", "/v1/agent-runs/{runId}/messages:ack", "agent_run_messages_ack"),
    # 0.3.0 · S2d1 · 结构化 handoff manifest 提交（fail closed 校验 + 幂等）
    RouteSpec("POST", "/v1/agent-runs/{runId}/handoff", "agent_run_handoff", body_required=True),
    # 0.3.0 · S2d2 · 分支验收任务 / 复核结论 / 返工（acceptance + review + rework）
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/acceptance-tasks",
        "agent_branch_acceptance_task_create",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/review",
        "agent_branch_review",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/rework",
        "agent_branch_rework",
        body_required=True,
    ),
    # 0.3.0 · S2e1 · rebase 合回（accepted 前置 + 合并权限 + post-rebase 复核 + 幂等）
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/merge",
        "agent_branch_merge",
        body_required=True,
    ),
    # 0.3.0 · S2e2 · 分支放弃（worktree / integration 清理 + 审计记录 + 幂等）
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/discard",
        "agent_branch_discard",
        body_required=True,
    ),
    # 0.3.0 · S2f · Story 解绑 / 归档切换守卫
    RouteSpec(
        "POST",
        "/v1/stories/{storyId}/switch-request",
        "story_switch_request",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/stories/{storyId}/switch-decision",
        "story_switch_decision",
        body_required=True,
    ),
    # 0.3.0 · S2c2 · 分支干预：pause / resume / cancel / messages（默认不级联）
    RouteSpec("POST", "/v1/agent-branches/{branchId}/pause", "agent_branch_pause"),
    RouteSpec("POST", "/v1/agent-branches/{branchId}/resume", "agent_branch_resume"),
    RouteSpec("POST", "/v1/agent-branches/{branchId}/cancel", "agent_branch_cancel"),
    RouteSpec(
        "POST",
        "/v1/agent-branches/{branchId}/messages",
        "agent_branch_message_create",
        body_required=True,
    ),
    # 0.5.0 · #317 4B · 内核事件订阅定义（只存策略；桥的游标 / 目标不进内核）
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/subscriptions",
        "create_subscription",
        body_required=True,
    ),
    RouteSpec(
        "PATCH",
        "/v1/projects/{projectId}/subscriptions/{subscriptionId}",
        "update_subscription",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/subscriptions/{subscriptionId}/pause",
        "pause_subscription",
    ),
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/subscriptions/{subscriptionId}/resume",
        "resume_subscription",
    ),
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/subscriptions/{subscriptionId}/reset-cursor",
        "reset_subscription_cursor",
    ),
    RouteSpec(
        "DELETE",
        "/v1/projects/{projectId}/subscriptions/{subscriptionId}",
        "delete_subscription",
    ),
    # 0.6.0 · #407 M1c · 全局工作流配置：状态目录（新增 / 改 / 删）
    RouteSpec("POST", "/v1/workflow/statuses", "create_workflow_status", body_required=True),
    RouteSpec(
        "PATCH", "/v1/workflow/statuses/{key}", "update_workflow_status", body_required=True
    ),
    RouteSpec(
        "DELETE",
        "/v1/workflow/statuses/{key}",
        "delete_workflow_status",
        body_required=True,
    ),
    # 0.6.0 · #407 M1c · 全局工作流配置：Issue 角色目录（新增 / 改 / 删）
    RouteSpec("POST", "/v1/workflow/roles", "create_workflow_role", body_required=True),
    RouteSpec(
        "PATCH", "/v1/workflow/roles/{key}", "update_workflow_role", body_required=True
    ),
    RouteSpec(
        "DELETE", "/v1/workflow/roles/{key}", "delete_workflow_role", body_required=True
    ),
    # 0.6.0 · #407 M1c · 全局工作流配置：迁移策略（新增 / 改）
    RouteSpec("POST", "/v1/workflow/policies", "create_workflow_policy", body_required=True),
    # 0.8.2 · #511 M1 · 克隆全局策略成新策略（源在路径；含内置 default）
    RouteSpec(
        "POST",
        "/v1/workflow/policies/{policyKey}/clone",
        "clone_workflow_policy",
        body_required=True,
    ),
    # 0.8.2 · #511 M2 · 存量 Issue 重绑到目标策略（目标在路径）
    RouteSpec(
        "POST",
        "/v1/workflow/policies/{policyKey}/rebind-issues",
        "rebind_issue_policies",
        body_required=True,
    ),
    RouteSpec(
        "PATCH",
        "/v1/workflow/policies/{policyKey}",
        "update_workflow_policy",
        body_required=True,
    ),
    # 0.6.0 · #407 M1c · 全局工作流配置：业务线角色预设（upsert）
    RouteSpec(
        "PUT",
        "/v1/workflow/role-presets/{businessLineKey}/{roleKey}",
        "set_workflow_role_preset",
        body_required=True,
    ),
    # 0.6.0 · #407 M1c · 项目策略绑定（upsert）
    RouteSpec(
        "PUT",
        "/v1/projects/{projectId}/workflow-bindings",
        "set_project_workflow_binding",
        body_required=True,
    ),
    # 0.6.0 · #419 · 项目自定义角色启用选择（upsert：mode=all 全量 / selected 白名单）
    RouteSpec(
        "PUT",
        "/v1/projects/{projectId}/workflow-roles/selection",
        "set_project_role_selection",
        body_required=True,
    ),
    # 0.7.0 · #432 M1 · 事件自动化规则配置（创建 / 修改或启停 / 软删）
    RouteSpec(
        "POST",
        "/v1/projects/{projectId}/automation-rules",
        "create_automation_rule",
        body_required=True,
    ),
    RouteSpec(
        "PATCH",
        "/v1/projects/{projectId}/automation-rules/{ruleId}",
        "update_automation_rule",
        body_required=True,
    ),
    RouteSpec(
        "DELETE",
        "/v1/projects/{projectId}/automation-rules/{ruleId}",
        "delete_automation_rule",
    ),
    # 0.7.1 · #260 M2 · 自定义字段：全局定义写入（新增 / 修改 / 归档）
    RouteSpec("POST", "/v1/custom-fields", "create_custom_field", body_required=True),
    RouteSpec(
        "PATCH",
        "/v1/custom-fields/{fieldId}",
        "update_custom_field",
        body_required=True,
    ),
    RouteSpec(
        "POST",
        "/v1/custom-fields/{fieldId}/archive",
        "archive_custom_field",
        body_required=True,
    ),
    # 0.7.1 · #260 M2 · 项目字段选择（upsert：mode=all 全量 / selected 白名单）
    RouteSpec(
        "PUT",
        "/v1/projects/{projectId}/fields/selection",
        "set_project_field_selection",
        body_required=True,
    ),
    # 0.7.1 - #260 M3 - custom field value write surface (Issue / Task share handlers)
    RouteSpec(
        "PATCH",
        "/v1/issues/{issueId}/fields",
        "set_issue_custom_fields",
        body_required=True,
    ),
    RouteSpec("DELETE", "/v1/issues/{issueId}/fields/{key}", "clear_issue_custom_field"),
    RouteSpec(
        "PATCH",
        "/v1/tasks/{taskId}/fields",
        "set_task_custom_fields",
        body_required=True,
    ),
    RouteSpec("DELETE", "/v1/tasks/{taskId}/fields/{key}", "clear_task_custom_field"),
)

#: 写侧骨架（批次 A 遗留）：路由**在**、业务**不在** ⇒ 稳定 501。
#: 契约全覆盖之后这张表是**空的**；保留它是因为「差集 == 占位表」这条判据
#: 还要继续用 —— 契约以后新增操作，差集立刻非空，那时才又有东西要登记。
#: 命中后：鉴权 → 传输解析（Content-Type / JSON body / Idempotency-Key / If-Match）
#: → 统一 501 ``not_implemented``。
_PENDING_WRITE_ROUTES: tuple[RouteSpec, ...] = ()

#: 全部写路由（已实现 + 占位）——路由匹配只认这一张表。
_WRITE_ROUTES: tuple[RouteSpec, ...] = _IMPLEMENTED_WRITE_ROUTES + _PENDING_WRITE_ROUTES

#: 契约里已声明、实现里还没有的读操作。批次 A 的「12 个未实现」里它是第 12 个
#: （11 个写 + 这 1 个读）；批次 B/C/D 落掉 10 个写操作、批次 E 落掉改派之后，
#: 只剩它 —— 它读的正是写侧落的那本幂等账，所以与写侧同批落地（批次 E）。
_PENDING_READ_ROUTES: tuple[RouteSpec, ...] = ()

#: 全部已进路由表的操作（读侧实现 + 写侧：已实现 / 占位）。
_ROUTES: tuple[RouteSpec, ...] = _READ_ROUTES + _WRITE_ROUTES + _PENDING_READ_ROUTES


@dataclass(frozen=True)
class WriteRequest:
    """一次写请求的**传输层入参**。

    批次 A 只解析、不消费；批次 B 起，已接上命令服务的 handler 从这里取
    ``body`` / ``path_params`` / ``idempotency_key`` / ``expected_revision``。
    """

    operation: str
    route: str
    method: str
    path: str
    path_params: dict[str, str]
    body: dict[str, Any] | None
    idempotency_key: str
    if_match: str
    expected_revision: int | None
    request_id: str


_IF_MATCH_REV = re.compile(r'^"?rev=(?P<rev>[0-9]+)"?$')


@dataclass(frozen=True)
class Response:
    """纯数据响应：状态码 / JSON 体 / 头。"""

    status: int
    payload: Any = None
    headers: dict[str, str] = field(default_factory=dict)

    def body_bytes(self) -> bytes:
        if self.payload is None:
            return b""
        return json.dumps(self.payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


@dataclass(frozen=True)
class Config:
    """运行配置（显式入参 > 环境变量 > 默认）。"""

    db_path: str | None = None
    audience: str | None = None
    cursor_secret: str | bytes | None = None
    audit_path: str | None = None
    service: str = SERVICE_NAME
    #: Profile 目录根（S2a route 目录：``profiles/*/route.yaml``）。缺省走
    #: :func:`shepherd.paths.get_profiles_dir`（``SHEPHERD_HOME`` 可覆盖）。
    profiles_dir: str | None = None
    #: 0.3.0 · S2b3 · env recipe 服务端声明目录（缺省走
    #: :func:`shepherd.flow.agent_branch_env.default_recipes_path`）。
    env_recipes_path: str | None = None
    #: 0.3.0 · S2f · 运行时库路径（``story_session_bindings`` 真源；缺省走
    #: :func:`shepherd.paths.get_runtime_db_path`）。
    runtime_db_path: str | None = None

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            db_path=guard.flow_db_path(),
            audience=auth.expected_audience(),
            cursor_secret=None,  # 由 pagination 自己读 SHEPHERD_CURSOR_HMAC_KEY
            audit_path=audit_sink.audit_db_path(),
        )

    def resolved_db_path(self) -> str | None:
        return self.db_path or guard.flow_db_path()

    def resolved_audience(self) -> str:
        return (self.audience or auth.expected_audience()).strip()

    def resolved_audit_path(self) -> str:
        return self.audit_path or audit_sink.audit_db_path()

    def resolved_profiles_dir(self) -> str:
        if self.profiles_dir:
            return str(self.profiles_dir)
        from shepherd import paths

        return str(paths.get_profiles_dir())

    def resolved_env_recipes_path(self) -> str:
        if self.env_recipes_path:
            return str(self.env_recipes_path)
        return branch_env.default_recipes_path()

    def resolved_runtime_db_path(self) -> str:
        if self.runtime_db_path:
            return str(self.runtime_db_path)
        from shepherd import paths

        return str(paths.get_runtime_db_path())

    def route_catalog(self) -> agent_run_routes.RouteCatalog:
        """route 目录（builtin 预设 + 已 opt-in 导出的 profile route；读配置，不碰库）。"""
        return agent_run_routes.load_route_catalog(self.resolved_profiles_dir())


class ApiApp:
    """只读 API 的应用对象。线程安全：不持有连接，每请求开一条只读连接。"""

    def __init__(self, config: Config | None = None, *, now_fn: Callable[[], int] | None = None):
        self.config = config or Config.from_env()
        self._now = now_fn or guard.now_ms

    # ── 入口 ────────────────────────────────────────────────────────────

    def handle(
        self,
        method: str,
        target: str,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
        *,
        client: str = "",
    ) -> Response:
        """处理一次请求。**永不抛**：任何异常都变成错误信封。"""
        request_id = _request_id(headers)
        del client  # 来源地址不参与任何判定
        try:
            response = self._dispatch(method.upper(), target, headers, body, request_id)
        except errors.ApiError as exc:
            response = _error_response(exc, request_id)
        except ownership.OwnershipError as exc:
            # #28 P1b：归属层的拒绝是**领域结论**（没绑定 / 绑定被撤 / 凭据过期 /
            # owner 不一致 / owner 停用），不是服务端故障。在**入口**统一翻译成
            # 403 + 稳定 code —— 任何 handler 里漏接的 `except` 都不会再落成 500。
            response = _error_response(errors.from_ownership_error(exc), request_id)
        except schema_baseline.SchemaUnsupportedError as exc:
            # flow.db schema 低于升级支持基线 / 无法判定：503 稳定码 + 安全 details
            response = _error_response(
                errors.schema_unsupported(exc.to_details()), request_id
            )
        except Exception as exc:  # noqa: BLE001 - 500 也要有信封与 request_id
            response = _error_response(errors.internal_error(type(exc).__name__), request_id)
        # 信封逐字同构：成功与失败都带同一个 request id（排障靠它对日志）
        response.headers.setdefault("X-Request-Id", request_id)
        return response

    # ── 路由 ────────────────────────────────────────────────────────────

    def _dispatch(
        self,
        method: str,
        target: str,
        headers: Mapping[str, str] | None,
        body: bytes | None,
        request_id: str,
    ) -> Response:
        split = urlsplit(target)
        path = _normalize_path(split.path)
        query = parse_qs(split.query, keep_blank_values=True)

        read = _match(_READ_ROUTES, method, path)
        if read is None:
            write = _match(_WRITE_ROUTES + _PENDING_READ_ROUTES, method, path)
            if write is None:
                # 路径在表里、方法不对 ⇒ 405；连路径都不认识 ⇒ 404（不泄露存在性）。
                raise _unrouted(method, path)
            # ``write[1]`` 是已匹配的路径参数：拒绝时要拿它们算 project_id / resource_id
            # （今天在这里被丢掉，拒绝路径就只能靠猜）。
            return self._write_operation(write[0], write[1], path, headers, body, request_id)

        spec, params = read
        if spec.public:
            if spec.handler == "auth_exchange":
                return self._portal_exchange(headers, body, request_id)
            if spec.handler == "agent_exchange":
                return self._agent_exchange(headers, body, request_id)
            if spec.handler == "agent_enrollment":
                return self._agent_enrollment(headers, body, request_id)
            return self._ops(path, request_id)

        conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            if spec.handler == "projects":
                who = self._authenticate(conn, headers)
                return self._list_projects(conn, who, query, request_id)
            if spec.handler == "story_events":
                who = self._authenticate(conn, headers)
                return self._events(
                    conn,
                    who,
                    query,
                    ident=params.get("storyId") or params.get("issueId", ""),
                    path=path,
                    request_id=request_id,
                )
            if spec.handler == "issue_gate_decisions":
                who = self._authenticate(conn, headers)
                return self._issue_gate_decisions(
                    conn,
                    who,
                    query,
                    ident=params.get("issueId", ""),
                    gate_key=params.get("gateKey", ""),
                    path=path,
                    request_id=request_id,
                )
            if spec.handler == "identity_directory":
                # 0.7.3 · #425：鉴权（任何有效 bearer）→ 能力标签 scope 判据 → 参数闭集。
                who = self._authenticate(conn, headers)
                return self._identity_directory(who, query, request_id)
            if spec.handler == "identity_lookup":
                self._authenticate(conn, headers)
                return self._identity_lookup(query, request_id)
            if spec.handler == "identity_detail":
                who = self._authenticate(conn, headers)
                return self._identity_detail(params.get("uid", ""), who, request_id)
            if spec.handler == "identity_resolve":
                # #377 · 只读路由：鉴权与 identity_detail 同级（任意已登录调用者，
                # D2 全局可见），不走写侧审批 / 幂等。
                who = self._authenticate(conn, headers)
                return self._identity_resolve(body, who, request_id)
            if spec.handler == "issue_resolve":
                # 0.7.2 · Issue 按 ID 批量只读解析：任意已登录调用者可用，逐条复用
                # 项目读权限（可见性在 SQL 里）；不走写侧审批 / 幂等。
                who = self._authenticate(conn, headers)
                return self._issue_resolve(conn, body, who, query, request_id)
            if spec.handler == "get_identity_attributes":
                # 0.7.1 · #442 M6：鉴权与 identity_detail 同级（任意已认证）；可见性裁剪
                # 在 flow/identity_attributes.py（§9.2 三档，不可见 / 无值一律缺失）。
                who = self._authenticate(conn, headers)
                return self._identity_attributes_get(
                    conn, who, params.get("uid", ""), request_id
                )
            if spec.handler == "status_semantics":
                self._authenticate(conn, headers)
                return _json(200, status_semantics.payload())
            if spec.handler == "task_execution":
                who = self._authenticate(conn, headers)
                return self._task_execution(
                    conn,
                    who,
                    params.get("taskId", ""),
                    query,
                    path=path,
                    request_id=request_id,
                )
            if spec.handler == "project_issue_task_counts":
                # #384 · 权限为项目成员读（``issue:read``，与 list_issues 同一 action）：
                # 非成员 / 项目不存在 ⇒ 404（落拒绝审计），与既有项目读同口径。
                who = self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_ISSUE_READ,
                )
                return self._issue_task_counts(
                    conn, who, params.get("projectId", ""), query
                )
            if spec.handler == "project_events":
                # 权限为项目成员读（``issue:read``）：非成员 / 项目不存在 ⇒ 404，
                # 与既有项目读同口径（``_authenticate_project`` 落拒绝审计）。
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_ISSUE_READ,
                )
                return self._project_events(
                    conn, query, project_id=params.get("projectId", "")
                )
            if spec.handler == "project_audit_rejections":
                # 0.8.2 · #541 · 维护者档（``audit:read``）：非成员 / 项目不存在 ⇒ 404
                # ``project_not_found``；成员但角色不足 ⇒ 403 ``forbidden_role``
                # （两者都按读侧口径落 ``read.denied``，见 ``_authenticate_project``）。
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_AUDIT_READ,
                )
                return self._project_audit_rejections(
                    query, project_id=params.get("projectId", "")
                )
            if spec.handler in ("project_subscriptions", "project_subscription_detail"):
                # 权限为项目成员读（``project:read``）：非成员 / 项目不存在 ⇒ 404，
                # 与既有项目读同口径（``_authenticate_project`` 落拒绝审计）。
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_PROJECT_READ,
                )
                return self._project_subscriptions_route(
                    conn,
                    spec.handler,
                    params,
                    query,
                )
            if spec.handler == "idempotency_result":
                who = self._authenticate(conn, headers)
                return self._operation_result(
                    conn,
                    who,
                    key=params.get("key", ""),
                    path=path,
                    request_id=request_id,
                )
            if spec.handler in ("agent_ownership", "ownership_request"):
                # #28 P2a 读侧：走完整体检，但把 ``agent_not_bound`` 对外映射成 404
                # （这个资源确实不存在，403 会让人以为「我有权但被拒」）。
                # #93b：GET 申请是唯一读侧 bootstrap 例外（见路由表注释）。
                who = self._authenticate_agent_ownership(
                    conn,
                    headers,
                    check_ownership=spec.check_ownership,
                    audiences=self._audiences(spec),
                )
                if spec.handler == "agent_ownership":
                    return self._agent_ownership_view(who, params.get("agentUid", ""))
                return self._ownership_request_view(who, params.get("requestId", ""))
            if spec.handler == "owner_agents":
                # #28 P2b · owner 反查：走**普通**五级体检，不做 ``agent_not_bound``→404
                # 的改写 —— 这条路由的判据是「你是不是这个人」，与调用方有没有绑定无关
                # （人类主体本来就不在归属级里）。
                who = self._authenticate(conn, headers)
                return self._owner_agents_view(who, params.get("ownerUid", ""), query)
            if spec.handler == "owner_ownership_requests":
                # #321 · 与 owner_agents 同一套可见性判据（只读自己的请求列表）；
                # 读面不写库、不落过期事件。
                who = self._authenticate(conn, headers)
                return self._owner_ownership_requests_view(
                    who, params.get("ownerUid", ""), query
                )
            if spec.handler in (
                "agent_branch_list",
                "agent_branch_detail",
                "agent_branch_audit",
                "agent_branch_tree",
                "agent_branch_acceptance_tasks",
                "agent_branch_merges",
            ):
                who = self._authenticate(conn, headers)
                return self._agent_branch_route(
                    conn, who, spec.handler, params, query
                )
            if spec.handler in (
                "agent_run_list",
                "agent_run_detail",
                "agent_run_routes",
                "agent_run_tree",
                "agent_run_wait",
                "agent_run_wake_inbox",
                "agent_run_messages",
                "agent_run_handoff",
            ):
                who = self._authenticate(conn, headers)
                return self._agent_run_route(conn, who, spec.handler, params, query)
            if spec.handler in ("project_approval_requests", "project_approval_request_detail"):
                who = self._authenticate(conn, headers)
                return self._approval_requests_view(
                    conn,
                    who,
                    spec.handler,
                    params,
                    query,
                    path=path,
                    request_id=request_id,
                )
            if spec.handler == "project_identities":
                # 0.7.2 · #425 · 权限复用 ``project:read``（与 members 同口径）：
                # 非成员 / 项目不存在 ⇒ 404 project_not_found（不区分，不泄露存在性）。
                who = self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_PROJECT_READ,
                )
                return self._project_identities(
                    conn, who, params.get("projectId", ""), query
                )
            if spec.handler in (
                "project_members",
                "project_member_detail",
                "project_member_events",
            ):
                who = self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_PROJECT_READ,
                )
                return self._project_members_route(
                    conn,
                    who,
                    spec.handler,
                    params,
                    query,
                    path=path,
                    request_id=request_id,
                )
            if spec.handler in ("project_versions", "project_version_detail"):
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_VERSION_READ,
                )
                if spec.handler == "project_version_detail":
                    _reject_unknown(query, ())
                    version = reads.get_version(
                        conn,
                        params.get("projectId", ""),
                        params.get("versionId", ""),
                    )
                    if version is None:
                        raise errors.ApiError(
                            code=errors.CODE_VERSION_NOT_FOUND, http_status=404
                        )
                    return _json(200, version)
                _reject_unknown(query, ("state",))
                return _json(
                    200,
                    reads.list_versions(
                        conn,
                        params.get("projectId", ""),
                        state=_single(query, "state"),
                    ),
                )
            if spec.handler in ("project_sprints", "project_sprint_detail"):
                # 0.7.2 · 迁移 070 · Sprint 读面（§8.5）：sprint:read（reporter 及以上）。
                # 读面不分叉：项目开关 off 也照常返回既有数据（不 403、不藏）。
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_SPRINT_READ,
                )
                if spec.handler == "project_sprint_detail":
                    _reject_unknown(query, ())
                    sprint = reads.get_sprint(
                        conn,
                        params.get("projectId", ""),
                        params.get("sprintId", ""),
                    )
                    if sprint is None:
                        raise errors.ApiError(
                            code=errors.CODE_SPRINT_NOT_FOUND, http_status=404
                        )
                    return _json(200, sprint)
                _reject_unknown(query, ("state",))
                return _json(
                    200,
                    reads.list_sprints(
                        conn,
                        params.get("projectId", ""),
                        state=_single(query, "state"),
                    ),
                )
            if spec.handler == "workflow_catalog":
                # 0.6.0 · #407 M1c：全局配置读面 —— 任意已认证调用者（配置是全局公共
                # 目录，不是某个项目的数据；写侧才按 workflow:manage 判）。
                self._authenticate(conn, headers)
                _reject_unknown(query, ())
                return self._workflow_catalog(conn)
            if spec.handler == "project_workflow_bindings":
                # 可见性同项目读：非成员 / 项目不存在 ⇒ 404（落拒绝审计）
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_PROJECT_READ,
                )
                _reject_unknown(query, ())
                return self._workflow_bindings(conn, params.get("projectId", ""))
            if spec.handler in (
                "project_automation_rules",
                "project_automation_rule_detail",
                "project_automation_rule_dry_run",
            ):
                # 0.7.0 · #432 M1/M2：自动化规则配置读面 + 只读预览（权限同项目读：
                # 非成员 / 项目不存在 ⇒ 404，落拒绝审计）。
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_PROJECT_READ,
                )
                if spec.handler == "project_automation_rule_dry_run":
                    _reject_unknown(query, ("event_id", "limit"))
                    return self._automation_rule_dry_run(conn, params, query)
                _reject_unknown(query, ())
                return self._project_automation_rules_route(conn, spec.handler, params)
            if spec.handler == "automation_event_types":
                # 0.7.0 · #432 M1：自动化事件目录 —— 全局公共目录（与 ``/v1/workflow``
                # 同口径：任意已认证调用者；它不是某个项目的数据）。
                self._authenticate(conn, headers)
                _reject_unknown(query, ())
                return self._automation_event_types()
            if spec.handler == "project_workflow_roles":
                # 0.6.0 · #419：项目角色启用选择读面（权限同项目读：非成员 / 不存在 ⇒ 404）
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_PROJECT_READ,
                )
                _reject_unknown(query, ())
                return self._project_workflow_roles(conn, params.get("projectId", ""))
            if spec.handler in (
                "custom_fields_catalog",
                "custom_field_detail",
                "custom_field_usage",
            ):
                # 0.7.1 · #260 M2 · 自定义字段全局定义读面：
                # - 目录 / 详情：全局公共目录（与 ``GET /v1/workflow`` 同口径：任意已认证
                #   调用者；写侧才按 ``workflow:manage`` 判）；**不按项目过滤**。
                # - usage（引用 / 值计数 / 选择分布）：治理读面，要 ``workflow:manage``
                #   （能读全部项目的使用情况），与定义写同一权限档。
                who = self._authenticate(conn, headers)
                if spec.handler == "custom_fields_catalog":
                    _reject_unknown(query, ("include", "applies_to"))
                    return self._custom_fields_catalog(conn, query)
                if spec.handler == "custom_field_usage":
                    _reject_unknown(query, ())
                    gate = flow_commands.require_workflow_manage(
                        _credential_of(who), conn=conn, now_ms=self._now()
                    )
                    if not gate.ok:
                        raise _command_error(gate)
                    return self._custom_field_usage(conn, params.get("fieldId", ""))
                _reject_unknown(query, ())
                return self._custom_field_detail(conn, params.get("fieldId", ""))
            if spec.handler in (
                "issue_fields",
                "issue_field_history",
                "task_fields",
                "task_field_history",
            ):
                # 0.7.1 - #260 M3 - custom field value read surface (values + history).
                who = self._authenticate(conn, headers)
                return self._entity_fields_route(
                    conn,
                    who,
                    spec.handler,
                    params,
                    query,
                    path=path,
                    request_id=request_id,
                )
            if spec.handler == "project_fields":
                # 0.7.1 · #260 M2 · 项目字段选择读面（权限同项目读：非成员 / 不存在 ⇒ 404）
                self._authenticate_project(
                    conn,
                    headers,
                    params.get("projectId", ""),
                    path=path,
                    request_id=request_id,
                    action=reads.ACTION_PROJECT_READ,
                )
                _reject_unknown(query, ())
                return _json(
                    200,
                    flow_field_selection.project_view(conn, params.get("projectId", "")),
                )
            return self._story_route(conn, who_headers=headers, route=spec.handler,
                                     ident=(params.get("storyId") or params.get("issueId")
                                        or params.get("projectId", "")),
                                     number=params.get("issueNumber", ""),
                                     query=query, path=path, request_id=request_id)
        finally:
            db_access.close_quietly(conn)

    # -- 0.6.0 | #407 M1c | 全局工作流配置（状态 / 角色 / 策略 / 预设 / 项目绑定）--

    @staticmethod
    def _require_workflow_write_headers(request: WriteRequest) -> None:
        """全局工作流配置写入：``Idempotency-Key`` 与 ``If-Match`` 两个头都必填。

        缺 ``If-Match`` 不当作「不校验版本」：配置写入是「读一版、改一版」，
        没有版本前提就只能靠覆盖（设计 §6.2：所有写入必须带 reason + If-Match）。
        """
        if not request.idempotency_key:
            raise errors.invalid_argument("idempotency_key_required", header="Idempotency-Key")
        if not request.if_match:
            raise errors.invalid_argument("if_match_required", header="If-Match")
        if request.expected_revision is None:
            raise errors.invalid_argument("if_match_invalid", header="If-Match")

    def _workflow_catalog(self, conn: sqlite3.Connection) -> Response:
        """``GET /v1/workflow`` —— 全局配置读面：状态 / 角色 / 预设 / 策略目录。"""
        return _json(200, workflow_config.catalog(conn))

    def _workflow_bindings(self, conn: sqlite3.Connection, project_id: str) -> Response:
        """``GET /v1/projects/{projectId}/workflow-bindings`` —— 项目策略绑定清单。

        每行带派生**漂移块** ``existing_issues``（不落库）：本项目非归档 Issue 里
        按当前绑定解析、胜出的是本行的有多少、其中有多少仍停在别的 policy_key 上。
        """
        bindings = workflow_config.list_bindings(conn, project_id)
        for row in bindings:
            row["existing_issues"] = workflow_config.binding_drift(conn, project_id, row)
        return _json(
            200,
            {
                "project_id": project_id,
                "bindings": bindings,
            },
        )

    def _project_workflow_roles(
        self, conn: sqlite3.Connection, project_id: str
    ) -> Response:
        """``GET /v1/projects/{projectId}/workflow-roles`` —— 项目角色启用选择读面。

        ``selection``（头行 / 缺行默认 all）+ ``roles``（按项目过滤并标 selected /
        available / 原因）+ ``unavailable_references``（策略迁移 / 预设 / issue_roles
        里引用了不可用角色的项，显式暴露不静默忽略）。
        """
        return _json(200, workflow_config.project_workflow_roles_view(conn, project_id))

    # -- 0.7.0 | #432 M1 | 事件自动化规则配置（读面）--

    def _project_automation_rules_route(
        self,
        conn: sqlite3.Connection,
        handler: str,
        params: dict[str, str],
    ) -> Response:
        """``GET /v1/projects/{projectId}/automation-rules`` 与单条详情（0.7.0 · #432 M1）。

        权限在调用方按项目读（``project:read``）校验。只投影规则本体（读侧函数在
        :mod:`shepherd.flow.automation_config`）：

        - 清单：``{"project_id", "items"}`` —— 只含未软删规则，按 ``created_at_ms, id``
          升序（读面确定性）；缺表（067 之前）⇒ 空清单，不 500；
        - 详情：规则视图；不存在 / 已软删 / 属于别的项目 ⇒ 404
          ``automation_rule_not_found``（对外不区分，不泄露存在性）。
        """
        project_id = params.get("projectId", "")
        if handler == "project_automation_rules":
            return _json(200, flow_automation_config.list_rules(conn, project_id))
        rule = flow_automation_config.get_rule(
            conn, project_id, params.get("ruleId", "")
        )
        if rule is None:
            raise errors.ApiError(
                code=errors.CODE_AUTOMATION_RULE_NOT_FOUND,
                http_status=404,
                details={"reason": "automation_rule_not_found"},
            )
        return _json(200, rule)

    def _automation_rule_dry_run(
        self,
        conn: sqlite3.Connection,
        params: dict[str, str],
        query: dict[str, list[str]],
    ) -> Response:
        """``GET /v1/projects/{projectId}/automation-rules/{ruleId}/dry-run``（0.7.0 · #432 M2）。

        **只读预览**：按 :func:`shepherd.flow.automation_runner.dry_run_rule` 评估「这条规则
        会对哪些事件命中、会执行什么动作」—— **不写 run、不动游标、不执行动作**（可以
        安全地打到生产库）。

        参数：

        - ``event_id``：只看指定事件（缺省：最近 ``limit`` 条该项目事件）；
        - ``limit``：最近 N 条，默认 20、上限 100（超出上限按上限截断，不报错）。

        错误：规则不存在 / 已软删 / 属于别的项目 ⇒ 404 ``automation_rule_not_found``（与
        详情同口径，不泄露存在性）；``event_id`` / ``limit`` 非法 ⇒ 400 ``invalid_argument``。
        """
        from shepherd.flow import automation_runner as flow_automation_runner

        project_id = params.get("projectId", "")
        rule_id = params.get("ruleId", "")
        raw_event_id = _single(query, "event_id").strip()
        raw_limit = _single(query, "limit").strip()
        event_id: int | None = None
        limit = flow_automation_runner.DRY_RUN_DEFAULT_LIMIT
        if raw_event_id:
            try:
                event_id = int(raw_event_id)
            except ValueError as exc:
                raise errors.invalid_argument("invalid_event_id", param="event_id") from exc
            if event_id <= 0:
                raise errors.invalid_argument("invalid_event_id", param="event_id")
        if raw_limit:
            try:
                limit = int(raw_limit)
            except ValueError as exc:
                raise errors.invalid_argument("invalid_limit", param="limit") from exc
            if limit <= 0:
                raise errors.invalid_argument("invalid_limit", param="limit")
        try:
            result = flow_automation_runner.dry_run_rule(
                conn,
                project_id=project_id,
                rule_id=rule_id,
                event_id=event_id,
                limit=limit,
            )
        except LookupError as exc:
            raise errors.ApiError(
                code=errors.CODE_AUTOMATION_RULE_NOT_FOUND,
                http_status=404,
                details={"reason": "automation_rule_not_found"},
            ) from exc
        if event_id is not None and not result.get("evaluated_events"):
            raise errors.ApiError(
                code=errors.CODE_AUTOMATION_RULE_NOT_FOUND,
                http_status=404,
                details={"reason": "automation_event_not_found", "event_id": event_id},
            )
        return _json(200, result)

    def _automation_event_types(self) -> Response:
        """``GET /v1/automation/event-types`` —— 事件目录（0.7.0 · #432 M1）。

        数据源只有 :func:`shepherd.flow.automation_events.catalog`（经
        :func:`shepherd.flow.automation_config.event_catalog`），不手抄第二套目录 ——
        目录漂移会让「校验通过的事件」与「能配出来的事件」分家。
        """
        return _json(200, flow_automation_config.event_catalog())

    def _issue_workflow(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        ident: str,
        *,
        path: str,
        request_id: str,
    ) -> Response:
        """``GET /v1/issues/{issueId}/workflow`` —— 策略 / 可用迁移 / Issue 角色。

        可见性同 ``GET /v1/issues/{issueId}``（看不见 ⇒ 404 ``story_not_found``）。
        策略坏配置 ⇒ 409 ``workflow_config_invalid``（读侧 fail closed，不回落宽松默认）。
        """
        detail = reads.get_issue(conn, ident, who.uid, now_ms=self._now())
        if detail is None:
            self._deny_story(conn, ident, who, path, request_id)
        issue_id = str(detail.get("issue_id") or ident)
        row = conn.execute("SELECT * FROM issues WHERE id = ?", (issue_id,)).fetchone()
        if row is None:
            self._deny_story(conn, issue_id, who, path, request_id)
        try:
            payload = workflow_config.issue_workflow_view(conn, row, issue_id=issue_id)
        except flow_status_policy.PolicyError as exc:
            raise errors.ApiError(
                code=errors.CODE_WORKFLOW_CONFIG_INVALID,
                http_status=409,
                details={"reason": exc.code, **exc.detail},
            ) from exc
        return _json(200, payload)

    def _create_workflow_status(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.create_workflow_status(
            credential,
            key=_optional_text(body, "key") or "",
            label=_optional_text(body, "label") or "",
            category=_optional_text(body, "category") or "",
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_STATUS_RESULT_FIELDS
        )

    def _update_workflow_status(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.update_workflow_status(
            credential,
            key=request.path_params.get("key", ""),
            label=_optional_text(body, "label") if "label" in body else None,
            category=_optional_text(body, "category") if "category" in body else None,
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_STATUS_RESULT_FIELDS
        )

    def _delete_workflow_status(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.delete_workflow_status(
            credential,
            key=request.path_params.get("key", ""),
            migrate_to=_optional_text(body, "migrate_to") or "",
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_STATUS_DELETE_FIELDS
        )

    def _create_workflow_role(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.create_workflow_role(
            credential,
            key=_optional_text(body, "key") or "",
            label=_optional_text(body, "label") or "",
            business_line_key=_optional_text(body, "business_line_key") or "",
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_ROLE_RESULT_FIELDS
        )

    def _update_workflow_role(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.update_workflow_role(
            credential,
            key=request.path_params.get("key", ""),
            label=_optional_text(body, "label") if "label" in body else None,
            business_line_key=(
                _optional_text(body, "business_line_key")
                if "business_line_key" in body
                else None
            ),
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_ROLE_RESULT_FIELDS
        )

    def _delete_workflow_role(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.delete_workflow_role(
            credential,
            key=request.path_params.get("key", ""),
            mode=_optional_text(body, "mode") or "",
            migrate_to_role=_optional_text(body, "migrate_to_role") or "",
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_ROLE_DELETE_FIELDS
        )

    def _create_workflow_policy(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        if "gate_deciders" in body and body["gate_deciders"] is None:
            raise errors.invalid_argument("invalid_gate_deciders", field="gate_deciders")
        result = flow_commands.create_workflow_policy(
            credential,
            policy_key=_optional_text(body, "policy_key") or "",
            name=_optional_text(body, "name") or "",
            initial_status=_optional_text(body, "initial_status") or "open",
            transitions=body.get("transitions"),
            gate_deciders=body.get("gate_deciders"),
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_POLICY_RESULT_FIELDS
        )

    def _clone_workflow_policy(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/workflow/policies/{policyKey}/clone``（201）—— 克隆一份策略。

        ``{policyKey}`` 是**源**（含内置 ``default``）；body 只描述**新**策略
        （``policy_key`` / ``name`` / ``reason``，未知字段 400 ``unknown_field``）。
        """
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        unknown = sorted(
            str(key) for key in body if str(key) not in _WORKFLOW_POLICY_CLONE_BODY_FIELDS
        )
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        result = flow_commands.clone_workflow_policy(
            credential,
            source_policy_key=request.path_params.get("policyKey", ""),
            policy_key=_optional_text(body, "policy_key") or "",
            name=_optional_text(body, "name") or "",
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_POLICY_CLONE_RESULT_FIELDS
        )

    def _rebind_issue_policies(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/workflow/policies/{policyKey}/rebind-issues``（200）—— 存量 Issue 重绑。

        ``{policyKey}`` 是**目标**策略；body 选择器二选一（``issue_ids`` 或
        ``project_id`` + ``from_policy_key`` + 可选过滤），未知字段 400
        ``unknown_field``。``dry_run`` 走同一段代码只读不写（不登记幂等）。
        """
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        unknown = sorted(
            str(key) for key in body if str(key) not in _WORKFLOW_ISSUE_REBIND_BODY_FIELDS
        )
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        raw_dry = body.get("dry_run", False)
        if not isinstance(raw_dry, bool):
            raise errors.invalid_argument("invalid_dry_run", field="dry_run")
        result = flow_commands.rebind_issue_policies(
            credential,
            policy_key=request.path_params.get("policyKey", ""),
            issue_ids=body["issue_ids"] if "issue_ids" in body else None,
            project_id=_optional_text(body, "project_id") or "",
            from_policy_key=_optional_text(body, "from_policy_key") or "",
            statuses=body["status"] if "status" in body else None,
            issue_type=_optional_text(body, "issue_type") or "",
            business_line_key=_optional_text(body, "business_line_key") or "",
            reason=_optional_text(body, "reason") or "",
            dry_run=raw_dry,
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_ISSUE_REBIND_RESULT_FIELDS
        )

    def _update_workflow_policy(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        if "gate_deciders" in body and body["gate_deciders"] is None:
            raise errors.invalid_argument("invalid_gate_deciders", field="gate_deciders")
        result = flow_commands.update_workflow_policy(
            credential,
            policy_key=request.path_params.get("policyKey", ""),
            name=_optional_text(body, "name") if "name" in body else None,
            initial_status=(
                _optional_text(body, "initial_status")
                if "initial_status" in body
                else None
            ),
            transitions=body.get("transitions"),
            gate_deciders=body.get("gate_deciders"),
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_POLICY_RESULT_FIELDS
        )

    def _set_workflow_role_preset(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.set_workflow_role_preset(
            credential,
            business_line_key=request.path_params.get("businessLineKey", ""),
            role_key=request.path_params.get("roleKey", ""),
            assignee_uid=_optional_text(body, "assignee_uid") or "",
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_ROLE_PRESET_RESULT_FIELDS
        )

    def _set_project_workflow_binding(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.set_project_workflow_binding(
            credential,
            project_id=request.path_params.get("projectId", ""),
            issue_type=_optional_text(body, "issue_type") or "",
            business_line_key=_optional_text(body, "business_line_key") or "",
            policy_key=_optional_text(body, "policy_key") or "",
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _WORKFLOW_BINDING_RESULT_FIELDS
        )

    def _set_project_role_selection(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PUT /v1/projects/{projectId}/workflow-roles/selection`` —— 项目角色启用选择。

        body：``{mode: "all" | "selected", role_keys: [...], reason}``；必须带
        ``Idempotency-Key`` + ``If-Match``（与其余全局配置写入同一套头要求）。
        """
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        result = flow_commands.set_project_role_selection(
            credential,
            project_id=request.path_params.get("projectId", ""),
            mode=_optional_text(body, "mode") or "",
            role_keys=body.get("role_keys"),
            reason=_optional_text(body, "reason") or "",
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _PROJECT_ROLE_SELECTION_RESULT_FIELDS
        )

    # -- 0.7.1 | #260 M2 | 自定义字段：全局定义读面 / 治理读面 --

    def _custom_fields_catalog(
        self, conn: sqlite3.Connection, query: dict[str, list[str]]
    ) -> Response:
        """``GET /v1/custom-fields`` —— 全局字段定义目录（完整定义，**不按项目过滤**）。

        query：

        - ``include=archived``：连已归档定义一起返回（缺省只返回未归档）；
        - ``applies_to=issue|task|both|identity``（可逗号给多个）：按落点过滤。

        参数非法 ⇒ 400 ``invalid_argument``（``details.reason`` 点名）。
        """
        raw_include = _single(query, "include").strip().lower()
        include_archived = False
        if raw_include:
            if raw_include in ("archived", "archived=true", "true"):
                include_archived = True
            elif raw_include not in ("active", "false"):
                raise errors.invalid_argument(
                    "invalid_include", param="include", allowed=["archived"]
                )
        raw_applies = _single(query, "applies_to").strip()
        applies_to: list[str] | None = None
        if raw_applies:
            parts = [part.strip() for part in raw_applies.split(",") if part.strip()]
            invalid = [
                part for part in parts if part not in flow_custom_fields.APPLIES_TO_VALUES
            ]
            if invalid or not parts:
                raise errors.invalid_argument(
                    "invalid_applies_to",
                    param="applies_to",
                    allowed=list(flow_custom_fields.APPLIES_TO_VALUES),
                )
            applies_to = parts
        return _json(
            200,
            flow_field_selection.definitions_list(
                conn, include_archived=include_archived, applies_to=applies_to
            ),
        )

    def _custom_field_detail(self, conn: sqlite3.Connection, field_id: str) -> Response:
        """``GET /v1/custom-fields/{fieldId}`` —— 单个字段定义（含已归档，带 ``archived``）。"""
        fid = str(field_id or "").strip()
        row = flow_field_selection.field_def_by_id(conn, fid) if fid else None
        if row is None:
            raise errors.ApiError(
                code=errors.CODE_UNKNOWN_FIELD,
                http_status=404,
                details={"reason": "custom_field_not_found", "field_id": fid},
            )
        return _json(200, flow_custom_fields.definition_view(row))

    def _custom_field_usage(self, conn: sqlite3.Connection, field_id: str) -> Response:
        """``GET /v1/custom-fields/{fieldId}/usage`` —— 引用 / 值计数 / 选择分布。

        归档后仍可查（带 ``archived: true``）；不存在 ⇒ 404 ``unknown_field``。
        权限：``workflow:manage``（能看全部项目的使用情况；见读分发处）。
        """
        fid = str(field_id or "").strip()
        usage = flow_field_selection.usage_view(conn, fid) if fid else None
        if usage is None:
            raise errors.ApiError(
                code=errors.CODE_UNKNOWN_FIELD,
                http_status=404,
                details={"reason": "custom_field_not_found", "field_id": fid},
            )
        return _json(200, usage)

    # -- 0.7.1 | #260 M2 | 自定义字段：全局定义写面 + 项目字段选择（写面）--

    @staticmethod
    def _reject_unknown_custom_field_body(body: Mapping[str, Any]) -> None:
        """定义写 body 闭集（未知键 400，不静默忽略）。"""
        allowed = flow_commands.FIELD_DEFINITION_BODY_FIELDS
        unknown = sorted(str(key) for key in body if str(key) not in allowed)
        if unknown:
            raise errors.invalid_argument(
                "unknown_body_field", field=unknown[0], allowed=list(allowed)
            )

    def _create_custom_field(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/custom-fields``（201）—— 新增全局字段定义。

        body：``key`` / ``label`` / ``description`` / ``value_type`` / ``applies_to`` /
        ``required_at`` / ``visibility`` / ``editable_roles_json`` / ``default_json`` /
        ``validation_json`` / ``enum_options`` / ``acknowledge_all_projects`` / ``reason``。
        头：``Idempotency-Key`` + ``If-Match: rev=0``。权限 / 校验 / 事件 / 幂等全在
        :func:`shepherd.flow.commands.create_custom_field`。
        """
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        self._reject_unknown_custom_field_body(body)
        result = flow_commands.create_custom_field(
            credential,
            key=_optional_text(body, "key"),
            label=_optional_text(body, "label"),
            description=_optional_text(body, "description"),
            value_type=_optional_text(body, "value_type"),
            applies_to=_optional_text(body, "applies_to") or "issue",
            required_at=_optional_text(body, "required_at") or "none",
            visibility=_optional_text(body, "visibility") or "project",
            editable_roles_json=body.get("editable_roles_json"),
            default_json=body.get("default_json"),
            validation_json=body.get("validation_json"),
            enum_options=body.get("enum_options"),
            acknowledge_all_projects=body.get("acknowledge_all_projects", False),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _CUSTOM_FIELD_RESULT_FIELDS)

    def _update_custom_field(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/custom-fields/{fieldId}``（200，同值 ``changed=false``）。

        只改出现的键（缺省 = 保持原值）；``key`` 不可变（409 ``field_key_immutable``）。
        ``reason`` 必填、``Idempotency-Key`` + ``If-Match`` 必填。
        """
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        self._reject_unknown_custom_field_body(body)
        optional: dict[str, Any] = {}
        for name in ("key", "label", "description", "value_type", "applies_to", "required_at", "visibility"):
            if name in body:
                value = body[name]
                if value is not None and not isinstance(value, str):
                    raise errors.invalid_argument(f"{name}_not_string", field=name)
                optional[name] = "" if value is None else value
        result = flow_commands.update_custom_field(
            credential,
            field_id=request.path_params.get("fieldId", ""),
            editable_roles_json=body.get("editable_roles_json") if "editable_roles_json" in body else None,
            default_json=body.get("default_json") if "default_json" in body else None,
            validation_json=body.get("validation_json") if "validation_json" in body else None,
            enum_options=body.get("enum_options") if "enum_options" in body else None,
            acknowledge_all_projects=body.get("acknowledge_all_projects", False),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            **optional,
        )
        return self._command_result(request, credential, result, _CUSTOM_FIELD_RESULT_FIELDS)

    def _archive_custom_field(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/custom-fields/{fieldId}/archive``（200，没有硬删除）。

        跨**全部项目**扫描未软删 automation 规则引用：命中 ⇒ 409
        ``automation_reference_conflict``（``details.rule_ids`` / ``project_ids``）；
        通过后置 ``archived_at_ms`` 并清理所有项目的选择明细。
        """
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        unknown = sorted(str(key) for key in body if str(key) not in ("reason",))
        if unknown:
            raise errors.invalid_argument(
                "unknown_body_field", field=unknown[0], allowed=["reason"]
            )
        result = flow_commands.archive_custom_field(
            credential,
            field_id=request.path_params.get("fieldId", ""),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _CUSTOM_FIELD_ARCHIVE_RESULT_FIELDS
        )

    def _set_project_field_selection(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PUT /v1/projects/{projectId}/fields/selection`` —— 项目启用哪些全局字段。

        body：``{mode: "all" | "selected", field_keys: [...], reason}``；必须带
        ``Idempotency-Key`` + ``If-Match``（与其余全局配置写入同一套头要求）。
        校验 / 移除保护 / 事件全在
        :func:`shepherd.flow.commands.set_project_field_selection`。
        """
        self._require_workflow_write_headers(request)
        body = dict(request.body or {})
        allowed = flow_commands.FIELD_SELECTION_BODY_FIELDS
        unknown = sorted(str(key) for key in body if str(key) not in allowed)
        if unknown:
            raise errors.invalid_argument(
                "unknown_body_field", field=unknown[0], allowed=list(allowed)
            )
        result = flow_commands.set_project_field_selection(
            credential,
            project_id=request.path_params.get("projectId", ""),
            mode=_optional_text(body, "mode"),
            field_keys=body.get("field_keys"),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _PROJECT_FIELD_SELECTION_RESULT_FIELDS
        )

    # -- 0.7.1 | #260 M3 | custom field values (issue / task read + write surface) --

    @staticmethod
    def _require_idempotency_key(request: WriteRequest) -> None:
        """Value writes require ``Idempotency-Key`` only (conflicts use ``expected_revisions``)."""
        if not request.idempotency_key:
            raise errors.invalid_argument(
                "idempotency_key_required", header="Idempotency-Key"
            )

    def _set_custom_fields(
        self,
        request: WriteRequest,
        credential: flow_subjects.Credential,
        *,
        entity_type: str,
    ) -> flow_commands.CommandResult:
        """``PATCH /v1/issues/{issueId}/fields`` / ``PATCH /v1/tasks/{taskId}/fields``.

        校验与命令执行在此共享；结果写审计由 4 个入口 handler 各自走
        ``self._command_result``（审计静态检查按 handler 源码取函数体）。
        """
        self._require_idempotency_key(request)
        body = dict(request.body or {})
        allowed = flow_field_values.FIELD_VALUE_BODY_FIELDS
        unknown = sorted(str(key) for key in body if str(key) not in allowed)
        if unknown:
            raise errors.invalid_argument(
                "unknown_body_field", field=unknown[0], allowed=list(allowed)
            )
        param = "issueId" if entity_type == "issue" else "taskId"
        return flow_field_values.write_values(
            credential,
            entity_type=entity_type,
            entity_id=request.path_params.get(param, ""),
            values=body.get("values"),
            expected_revisions=body.get("expected_revisions"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )

    def _clear_custom_field(
        self,
        request: WriteRequest,
        credential: flow_subjects.Credential,
        *,
        entity_type: str,
    ) -> flow_commands.CommandResult:
        """``DELETE /v1/issues/{issueId}/fields/{key}`` / Task twin.

        同 ``_set_custom_fields``：校验与命令执行共享，结果由入口 handler 走
        ``self._command_result``。
        """
        self._require_idempotency_key(request)
        param = "issueId" if entity_type == "issue" else "taskId"
        return flow_field_values.clear_value(
            credential,
            entity_type=entity_type,
            entity_id=request.path_params.get(param, ""),
            field_key=request.path_params.get("key", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )

    def _set_issue_custom_fields(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        result = self._set_custom_fields(request, credential, entity_type="issue")
        return self._command_result(
            request, credential, result, _CUSTOM_FIELD_VALUES_RESULT_FIELDS
        )

    def _set_task_custom_fields(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        result = self._set_custom_fields(request, credential, entity_type="task")
        return self._command_result(
            request, credential, result, _CUSTOM_FIELD_VALUES_RESULT_FIELDS
        )

    def _clear_issue_custom_field(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        result = self._clear_custom_field(request, credential, entity_type="issue")
        return self._command_result(
            request, credential, result, _CUSTOM_FIELD_VALUES_RESULT_FIELDS
        )

    def _clear_task_custom_field(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        result = self._clear_custom_field(request, credential, entity_type="task")
        return self._command_result(
            request, credential, result, _CUSTOM_FIELD_VALUES_RESULT_FIELDS
        )

    def _entity_fields_route(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        handler: str,
        params: dict[str, str],
        query: dict[str, list[str]],
        *,
        path: str,
        request_id: str,
    ) -> Response:
        """``GET /v1/{issues/{issueId}|tasks/{taskId}}/fields[/{key}/history]``."""
        _reject_unknown(query, ())
        entity_type = "issue" if handler.startswith("issue_") else "task"
        history = handler.endswith("_history")
        project_id = ""
        entity_id = ""
        if entity_type == "issue":
            ident = params.get("issueId", "")
            ctx = reads.issue_field_context(conn, ident, who.uid)
            if ctx is None:
                self._deny_story(conn, ident, who, path, request_id)
            assert ctx is not None
            entity_id, project_id = ctx
        else:
            ident = params.get("taskId", "")
            row = reads._task_execution_row_by_ref(conn, ident)
            visible = False
            if row is not None:
                visible, _reason, project_id = reads._task_execution_visible(
                    conn, row, who.uid
                )
            if not visible:
                self._deny_task_execution(conn, ident, who, path, request_id)
            assert row is not None
            entity_id = str(row["id"])
        role = reads.role_in_project(conn, who.uid, project_id)
        if history:
            return _json(
                200,
                self._field_history_payload(
                    conn, entity_type, entity_id, project_id, role, params.get("key", "")
                ),
            )
        return _json(
            200,
            {
                "fields": flow_field_values.read_values(
                    conn, entity_type, entity_id, project_id, context=role
                )
            },
        )

    @staticmethod
    def _field_history_payload(
        conn: sqlite3.Connection,
        entity_type: str,
        entity_id: str,
        project_id: str,
        role: str,
        key: str,
    ) -> dict[str, Any]:
        """History for one field on one entity (set / clear events, chronological)."""
        field_def, reason = flow_field_values.usable_field(
            conn,
            project_id=project_id,
            entity_type=entity_type,
            project_role=role,
            key=key,
        )
        if field_def is None:
            code = (
                errors.CODE_UNKNOWN_FIELD
                if reason == "unknown_field"
                else errors.CODE_FIELD_NOT_SELECTED_IN_PROJECT
            )
            raise errors.ApiError(
                code=code, http_status=400, details={"reason": reason, "field_key": key}
            )
        return {
            "field_key": str(field_def["key"]),
            "field_id": str(field_def["field_id"]),
            "entity_type": entity_type,
            "entity_id": entity_id,
            "events": flow_field_values.history(
                conn,
                entity_type=entity_type,
                entity_id=entity_id,
                field_def=field_def,
            ),
        }

    # -- 0.7.0 | #432 M1 | 事件自动化规则配置（写面）--

    @staticmethod
    def _require_automation_write_headers(request: WriteRequest) -> None:
        """自动化规则配置写入：与 0.6 全局配置**同一套**头要求。

        ``Idempotency-Key``（写操作必须可重放）与 ``If-Match``（读一版改一版，
        缺了就是覆盖写）两个头都必填 —— 缺 ``If-Match`` 不当作「不校验版本」。
        """
        ApiApp._require_workflow_write_headers(request)

    def _create_automation_rule(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/projects/{projectId}/automation-rules``（201）。

        body：``name`` / ``description`` / ``enabled`` / ``trigger`` / ``condition`` /
        ``actions``；校验（含 0.6 引用校验）、权限（``workflow:manage``，最低
        maintainer / owner）、幂等、审计全在命令层
        （:func:`shepherd.flow.commands.create_automation_rule`）。校验失败 ⇒ 400
        ``automation_rule_invalid``（``details.reason`` / ``details.field``）。
        ``If-Match`` 对新规则是 ``rev=0``（给别的值 ⇒ 409 ``version_conflict``）。
        """
        self._require_automation_write_headers(request)
        result = flow_commands.create_automation_rule(
            credential,
            project_id=request.path_params.get("projectId", ""),
            payload=dict(request.body or {}),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AUTOMATION_RULE_RESULT_FIELDS
        )

    def _update_automation_rule(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/projects/{projectId}/automation-rules/{ruleId}``（200）。

        body：``RULE_INPUT_FIELDS`` 的**子集**（同值 PATCH ⇒ 200 ``changed=false``）；
        语义是整体重新校验（补丁叠到当前规则上重跑校验）。``If-Match`` 必须是当前
        ``revision``（不符 ⇒ 409 ``version_conflict``，不落库）；不存在 / 已软删 ⇒
        404 ``automation_rule_not_found``。启用（0→1）刷新激活边界并清空失败计数。
        """
        self._require_automation_write_headers(request)
        result = flow_commands.update_automation_rule(
            credential,
            project_id=request.path_params.get("projectId", ""),
            rule_id=request.path_params.get("ruleId", ""),
            payload=dict(request.body or {}),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AUTOMATION_RULE_RESULT_FIELDS
        )

    def _delete_automation_rule(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``DELETE /v1/projects/{projectId}/automation-rules/{ruleId}``（200）。

        软删除（写 ``deleted_at_ms`` + ``revision + 1``）：**不碰** ``automation_runs``，
        run 历史保留（§9.2）。无请求体；``If-Match`` 必须是当前 revision（不符 ⇒ 409），
        不存在 / 已软删 ⇒ 404 ``automation_rule_not_found``。
        """
        self._require_automation_write_headers(request)
        result = flow_commands.delete_automation_rule(
            credential,
            project_id=request.path_params.get("projectId", ""),
            rule_id=request.path_params.get("ruleId", ""),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AUTOMATION_RULE_DELETE_FIELDS
        )

    def _identity_lookup(self, query: dict[str, list[str]], request_id: str) -> Response:
        """``GET /v1/identities/lookup?issuer=&tenant=&sub=`` → uid，**纯读**；三参缺一不可。
        开通 ⇒ 200 ``exists: true``；从未开通 ⇒ 200 ``never_provisioned``（不是错误，也不写
        ``identity_unresolved``）；其余各自明确的拒绝码；多余 ``uid`` 等参数一律 400。"""
        from shepherd import identity_lookup

        _reject_unknown(query, ("issuer", "tenant", "sub"))
        try:
            result = identity_lookup.resolve_external_identity(
                _single(query, "issuer"),
                _single(query, "tenant"),
                _single(query, "sub"),
            )
        except identity_lookup.InvalidExternalKey as exc:
            raise errors.invalid_argument(
                f"{exc.field}_{exc.reason}", param=exc.field
            ) from exc
        except identity_lookup.UnknownIssuer as exc:
            raise errors.identity_lookup_error(
                errors.CODE_UNKNOWN_ISSUER, status=403
            ) from exc
        except identity_lookup.TenantNotAllowed as exc:
            raise errors.identity_lookup_error(
                errors.CODE_TENANT_NOT_ALLOWED, status=403
            ) from exc
        except identity_lookup.IdentityDisabled as exc:
            raise errors.identity_lookup_error(
                errors.CODE_IDENTITY_DISABLED, status=403
            ) from exc
        except identity_lookup.NotHuman as exc:
            raise errors.identity_lookup_error(
                errors.CODE_IDENTITY_NOT_HUMAN, status=403
            ) from exc
        except identity_lookup.AmbiguousBinding as exc:
            raise errors.identity_lookup_error(
                errors.CODE_AMBIGUOUS_BINDING, status=409
            ) from exc
        except identity_lookup.DanglingBinding as exc:
            raise errors.identity_lookup_error(
                errors.CODE_IDENTITY_BINDING_DANGLING, status=409
            ) from exc
        except identity_lookup.LedgerUnavailable as exc:
            raise errors.identity_lookup_error(
                errors.CODE_IDENTITY_LEDGER_UNAVAILABLE, status=503
            ) from exc
        return _json(200, result.to_payload())

    # ── 0.7.3 · #425 全局身份目录 ────────────────────────────────────────

    def _identity_directory(
        self, who: auth.Authenticated, query: dict[str, list[str]], request_id: str
    ) -> Response:
        """``GET /v1/identities`` —— 整库身份目录（只读；0.7.3 · #425）。

        鉴权（§6.3.1 唯一判据）：有效 bearer 凭据 + 凭据的 **effective uid** 是账本里
        ``kind='app'`` 且 ``status='active'`` 的身份 + 该 uid 的 ``app_profiles.scopes``
        精确含 ``identity:directory:read``。三条件任一不满足 ⇒ 403 ``forbidden``
        （``details.reason=identity_directory_scope_required``）—— 人类 / agent / 无 scope
        的 app / 老库缺 ``app_profiles`` 表 **响应逐字相同**（不区分「你是不是 app」）。
        无凭据 / 凭据无效照旧 401（``_authenticate`` 已判）。不加人类角色、不读任何自述
        header、不接受 query 口令。

        查询参数闭集 ``kind`` ∈ ``human`` / ``agent`` / ``app``（其余 400 ``invalid_kind``）、
        ``status`` ∈ ``active`` / ``disabled``（其余 400 ``invalid_status``）、``limit``
        （默认 50 / 上限 200）、``cursor``；``offset`` 400 ``offset_not_supported``、
        未知 / 重复参数 400。**没有** ``project_id`` 过滤（项目维度走
        ``GET /v1/projects/{projectId}/identities``）。

        条目 = ``IdentityProjection``（含可见 ``attributes`` 与 ``last_seen_at_ms``），
        不带 ``project_role``、不会出现 ``exists:false``（行来自账本本身）。
        游标签名 scope 绑 ``(kind, status, viewer_uid)``：换过滤 / 换主体 / 跨路由复用
        ⇒ 400 ``invalid_cursor``。枚举调用本身**不写事件**（读面与点读同节奏）。
        """
        del request_id
        from shepherd import identity_store as id_store
        from shepherd.flow import identity_attributes as identity_attrs

        ledger = id_store.open_ledger_readonly()
        try:
            if not _identity_directory_allowed(ledger, who):
                raise _forbidden(identity_attrs.REASON_IDENTITY_DIRECTORY_SCOPE_REQUIRED)
            limit, cursor = _paging_params(query, extra=("kind", "status"))
            kind = _single(query, "kind").strip().lower()
            if kind and kind not in id_store.KINDS:
                raise errors.invalid_argument(
                    "invalid_kind", param="kind", allowed=list(id_store.KINDS)
                )
            status = _single(query, "status").strip().lower()
            if status and status not in id_store.STATUSES:
                raise errors.invalid_argument(
                    "invalid_status", param="status", allowed=list(id_store.STATUSES)
                )
            payload = reads.list_directory_identities(
                ledger,
                viewer_uid=who.uid,
                kind=kind,
                status=status,
                limit=limit,
                cursor=cursor,
                secret=self.config.cursor_secret,
                projector=lambda uids: self._identity_projections(
                    uids, caller_uid=who.uid, caller_kind=who.kind
                ),
            )
        finally:
            if ledger is not None:
                guard.close_quietly(ledger)
        return _json(200, payload)

    def _identity_detail(self, uid: str, who: auth.Authenticated, request_id: str) -> Response:
        """``GET /v1/identities/{uid}`` —— 纯读：身份状态 + 通信绑定 + 当前归属。

        #377（D2）：``kind == "agent"`` 且 ``agent_ownership`` 为 **active** 时，
        响应带 ``owner_uid`` 与 ``owner_display_name``（owner 的
        ``identities.display_name``）；其余情况两者都是空串。**所有已登录调用者**
        都可读（不按项目 / 调用者裁剪），但只有这几个字段 —— 归属申请明细、
        grants 仍在原有的 owner-only 端点上。

        #397：同一投影还带 ``owner_nickname``（owner 的 ``identities.nickname``，
        与 ``owner_display_name`` **同一次查询**取回）；无 active owner / 非 agent
        ⇒ 空串，键恒定存在。``owner_display_name`` 语义不变。

        #442（M6）：同一投影还带**恒定键** ``attributes: {key: value}``（只有值，
        不带元数据；按 §9.2 可见性裁剪；不存在的最小投影也是 ``{}``）。
        """
        del request_id
        return _json(
            200, self._identity_projections([uid], caller_uid=who.uid, caller_kind=who.kind)[0]
        )

    def _identity_resolve(
        self, body: bytes | None, who: auth.Authenticated, request_id: str
    ) -> Response:
        """``POST /v1/identities/resolve`` —— 批量只读解析（#377）。

        请求体只认 ``{"uids": [...]}``：必须是非空数组、最多 200 项、每项非空
        字符串；重复 uid 去重并保留首次出现顺序；非法输入一律 400。响应
        ``{"identities": [...]}`` 与请求去重后顺序逐项对齐，每项与
        ``GET /v1/identities/{uid}`` 同形状（含 ``owner_uid`` /
        ``owner_display_name`` / ``owner_nickname`` / ``attributes``），不存在者
        给 ``exists:false`` 最小投影。

        #397：owner 的 ``display_name`` + ``nickname`` 一次查回（每批一条查询，
        不随 agent / owner 数增长）。

        #442（M6）：``attributes`` 一次批量取值（定义 1 次 + 值 1 次 + 共享项目
        至多 1 次，不随 uid 数增长，§9.2.3）。

        只读：不建库、不建身份、不写库；不走写侧审批 / 幂等。
        """
        del request_id
        payload = _require_json_object(body or b"")
        unknown = sorted(field for field in payload if field != "uids")
        if unknown:
            raise errors.invalid_argument("unknown_body_field", field=unknown[0])
        raw_uids = payload.get("uids")
        if not isinstance(raw_uids, list) or not raw_uids:
            raise errors.invalid_argument("uids_required")
        if len(raw_uids) > IDENTITY_RESOLVE_MAX:
            raise errors.invalid_argument(
                "uids_too_many", max=IDENTITY_RESOLVE_MAX, count=len(raw_uids)
            )
        uids: list[str] = []
        seen: set[str] = set()
        for item in raw_uids:
            if not isinstance(item, str) or not item.strip():
                raise errors.invalid_argument("uid_invalid")
            uid = item.strip()
            if uid in seen:
                continue
            seen.add(uid)
            uids.append(uid)
        return _json(
            200,
            {
                "identities": self._identity_projections(
                    uids, caller_uid=who.uid, caller_kind=who.kind
                )
            },
        )

    def _identity_attributes_get(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        raw_uid: str,
        request_id: str,
    ) -> Response:
        """``GET /v1/identities/{uid}/attributes``（#442 · M6，§9.5.1）。

        任意已认证主体（与 ``identity_detail`` 同级）。只返回**有值且可见**的字段
        （按 key 升序，无元数据以外的键）；无可见值 / 未知 uid / 畸形 uid / 目标
        已停用 ⇒ 200 + ``attributes: {}``（按缺失，**不 404**）。
        """
        del request_id
        from shepherd import identity
        from shepherd import identity_store as id_store
        from shepherd.flow import identity_attributes as identity_attrs

        try:
            normalized = identity.normalize_uid(raw_uid)
        except identity.IdentityError:
            return _json(200, {"uid": raw_uid, "attributes": {}})

        ledger = id_store.open_ledger_readonly()
        try:
            identities = id_store.read_identities(ledger, [normalized])
            ident = identities.get(normalized)
            binding = None
            if (
                ident is not None
                and ledger is not None
                and str(ident.kind or "").lower() == "agent"
            ):
                binding = ownership.load_binding(ledger, normalized)
        finally:
            if ledger is not None:
                guard.close_quietly(ledger)

        if ident is None or str(ident.status or "").lower() != "active":
            return _json(200, {"uid": normalized, "attributes": {}})
        is_manager = identity_attrs.is_identity_owner(
            who.uid,
            normalized,
            caller_kind=who.kind,
            target_kind=ident.kind,
            binding=binding,
        )
        attributes = identity_attrs.read_attributes(
            conn,
            caller_uid=who.uid,
            target_uid=normalized,
            is_manager=is_manager,
        )
        return _json(200, {"uid": normalized, "attributes": attributes})

    def _identity_projections(
        self, uids: list[str], *, caller_uid: str = "", caller_kind: str = ""
    ) -> list[dict[str, Any]]:
        """按请求顺序返回身份投影（读端点与昵称写回共用的唯一投影）。

        数据源全部**只读**（不建库、不建表、不写库）：身份行 + 有效账号绑定来自
        身份账本；``owner_uid`` 只取 active ``agent_ownership``（``bindings_of``），
        ``owner_display_name`` 取 owner 的 ``identities.display_name``、``owner_nickname``
        取 owner 的 ``identities.nickname``（#397；两者由
        :func:`identity_ownership.identity_names_of` **一次查询**取回）。**不回退**
        到 legacy ``agent_keys.owner_uid`` 自述。账本 / 表 / uid 缺失一律按
        ``exists:false`` 最小投影，不猜不伪造。``nickname``（#386）与
        ``owner_nickname``（#397）每项恒带（最小投影给空串）：展示优先 nickname，
        为空回落 display_name。

        #442（M6）：恒定键 ``attributes: {key: value}``（只值，不带元数据）——
        一次批量取值（定义 1 次 + 值 1 次 + 共享项目至多 1 次，不随 uid 数增长），
        可见性按 §9.2 同一裁剪（不可见 / 无值 / 停用 / 不存在 ⇒ ``{}``）。

        0.7.3 · #425：恒定键 ``last_seen_at_ms``（``integer|null``）—— 只读账本的
        ``identities.last_seen_at`` 列（不盖章、不写库）；可见性走 §6.4.4 同一判据
        （:func:`identity_attributes.last_seen_visible`：本人 / active owner / 共享 active
        项目 / 持 ``identity:directory:read`` 的 app / 进程内 platform-admin；停用目标
        与未知 / 不可见一律 ``null``，刻意不区分）。
        """
        from shepherd import identity
        from shepherd import identity_store as id_store
        from shepherd.flow import identity_attributes as identity_attrs

        normalized: dict[str, str] = {}
        for raw in uids:
            try:
                normalized[raw] = identity.normalize_uid(raw)
            except identity.IdentityError:
                continue

        conn = id_store.open_ledger_readonly()
        try:
            identities = id_store.read_identities(conn, normalized.values())
            bindings = id_store.read_account_bindings(conn, identities.keys())
            # 0.7.3 · #425：调用者是否持全局目录 scope（app 能力标签，读账本即得）。
            directory_scope = bool(
                caller_uid
                and identity_attrs.SCOPE_DIRECTORY
                in identity_attrs.app_scopes(conn, caller_uid)
            )
        finally:
            if conn is not None:
                guard.close_quietly(conn)

        agent_uids = [
            uid for uid, ident in identities.items() if str(ident.kind or "").lower() == "agent"
        ]
        ownerships = ownership.bindings_of(agent_uids, path=id_store.get_identity_db_path())
        owners = {
            uid: binding.owner_uid
            for uid, binding in ownerships.items()
            if str(binding.status or "").lower() == "active" and binding.owner_uid
        }
        owner_names = ownership.identity_names_of(owners.values()) if owners else {}

        # 0.7.1 · #442 M6：一次批量取 identity 属性（只值），可见性按 §9.2 裁剪。
        attributes_by_uid: dict[str, dict[str, Any]] = {}
        # 0.7.3 · #425：与调用者共享 active 项目的目标 uid（同一条 SQL，批量一次）。
        shared_members: set[str] = set()
        active_uids = [
            uid
            for uid, ident in identities.items()
            if str(ident.status or "").lower() == "active"
        ]
        if active_uids:
            flow_conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
            try:
                if flow_conn is not None:
                    managers = [
                        uid
                        for uid in active_uids
                        if uid == caller_uid or owners.get(uid) == caller_uid
                    ]
                    attributes_by_uid = identity_attrs.attribute_value_maps(
                        flow_conn,
                        caller_uid=caller_uid,
                        target_uids=active_uids,
                        manager_uids=managers,
                    )
                    if caller_uid and not directory_scope:
                        shared_members = identity_attrs._shared_project_members(
                            flow_conn, caller_uid, active_uids
                        )
            finally:
                if flow_conn is not None:
                    db_access.close_quietly(flow_conn)

        projections: list[dict[str, Any]] = []
        for raw in uids:
            ident = identities.get(normalized.get(raw, ""))
            if ident is None:
                projections.append(
                    {
                        "exists": False,
                        "uid": raw,
                        "status": "never_provisioned",
                        "bindings": [],
                        "owner_uid": "",
                        "owner_display_name": "",
                        # #397：最小投影也带 owner_nickname（空串）—— 形状恒定。
                        "owner_nickname": "",
                        # #386：最小投影也带 nickname（空串）—— 形状恒定。
                        "nickname": "",
                        # #442：最小投影也带 attributes（空对象）—— 形状恒定。
                        "attributes": {},
                        # 0.7.3 · #425：最小投影也带 last_seen_at_ms（null）—— 形状恒定。
                        "last_seen_at_ms": None,
                    }
                )
                continue
            owner_uid = owners.get(ident.uid, "")
            owner_named = owner_names.get(owner_uid) if owner_uid else None
            last_seen_ms: int | None = None
            if ident.last_seen_at and identity_attrs.last_seen_visible(
                caller_uid=caller_uid,
                target_uid=ident.uid,
                caller_kind=caller_kind,
                target_kind=ident.kind,
                target_status=ident.status,
                binding=ownerships.get(ident.uid),
                shared_project=ident.uid in shared_members,
                has_directory_scope=directory_scope,
            ):
                last_seen_ms = db_access.local_ms(ident.last_seen_at) or None
            projections.append(
                {
                    "exists": True,
                    "uid": ident.uid,
                    "kind": ident.kind,
                    "status": ident.status,
                    "handle": ident.handle,
                    "display_name": ident.display_name,
                    "nickname": ident.nickname,
                    "attributes": attributes_by_uid.get(ident.uid, {}),
                    "last_seen_at_ms": last_seen_ms,
                    "bindings": [
                        {
                            "channel": b.channel,
                            "claim": b.claim,
                            "external_id": b.external_id,
                            "label": b.label,
                            "scope": b.scope,
                        }
                        for b in bindings.get(ident.uid, [])
                    ],
                    "owner_uid": owner_uid,
                    "owner_display_name": owner_named.display_name if owner_named else "",
                    "owner_nickname": owner_named.nickname if owner_named else "",
                }
            )
        return projections

    #: #386 · ``PATCH /v1/identities/{uid}`` 请求体白名单。
    _IDENTITY_NICKNAME_BODY_FIELDS: frozenset[str] = frozenset({"nickname"})

    def _update_identity_nickname(
        self, request: WriteRequest, who: auth.Authenticated
    ) -> Response:
        """``PATCH /v1/identities/{uid}`` —— 改用户自选展示名（#386）。

        只写 ``identities.nickname``（不碰 ``display_name`` / ``handle`` /
        ``owner_uid`` 判据）；响应与 ``GET /v1/identities/{uid}`` 同形状。

        鉴权：调用方是本人（``who.uid == uid``）**或** 路径身份是 agent 且
        调用方是 human 且 active ``agent_ownership.owner_uid == who.uid``；
        其余 403 ``forbidden``（``details.reason=identity_nickname_forbidden``）。
        不存在 ⇒ 404 ``identity_not_found``（绝不创建身份）；账本缺失同样 404。

        校验：trim；≤80 字符；不得含控制字符 / 换行；不得等于 uid；``""``
        表示清除。失败一律 400 ``invalid_argument``（``details.reason`` 固定）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - self._IDENTITY_NICKNAME_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if "nickname" not in body:
            raise errors.invalid_argument("nickname_required", field="nickname")
        raw_nickname = body.get("nickname")
        if not isinstance(raw_nickname, str):
            raise errors.invalid_argument("nickname_not_string", field="nickname")

        from shepherd import identity
        from shepherd import identity_store as id_store

        raw_uid = request.path_params.get("uid", "")
        try:
            normalized = identity.normalize_uid(raw_uid)
        except identity.IdentityError:
            raise errors.identity_not_found() from None

        nickname = raw_nickname.strip()
        if len(nickname) > id_store.NICKNAME_MAX:
            raise errors.invalid_argument(
                "nickname_too_long",
                field="nickname",
                max_length=id_store.NICKNAME_MAX,
            )
        if any(ch in "\r\n" or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in nickname):
            raise errors.invalid_argument("nickname_control_char", field="nickname")
        if nickname.casefold() == normalized.casefold():
            raise errors.invalid_argument("nickname_equals_uid", field="nickname")

        # 先只读看存在性与归属：账本 / 表缺失不建库、不 ALTER（自愈留给写侧）。
        conn = id_store.open_ledger_readonly()
        try:
            identities = id_store.read_identities(conn, [normalized])
            ident = identities.get(normalized)
            binding = None
            if ident is not None and conn is not None:
                binding = ownership.load_binding(conn, normalized)
        finally:
            if conn is not None:
                guard.close_quietly(conn)
        if ident is None:
            raise errors.identity_not_found()

        # #442：与 identity 属性的「owner 关系」同一 helper（§9.2.1 单一判据）。
        from shepherd.flow import identity_attributes as identity_attrs

        allowed = identity_attrs.is_identity_owner(
            who.uid,
            normalized,
            caller_kind=who.kind,
            target_kind=ident.kind,
            binding=binding,
        )
        if not allowed:
            raise _forbidden("identity_nickname_forbidden")

        with id_store.IdentityStore() as store:
            updated = store.set_nickname(normalized, nickname)
        if not updated:
            raise errors.identity_not_found()
        return _json(
            200,
            self._identity_projections([normalized], caller_uid=who.uid, caller_kind=who.kind)[0],
        )

    def _set_identity_attributes(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PUT /v1/identities/{uid}/attributes``（#442 · M6，§9.5.2）。

        传输层（Content-Type / JSON / ``Idempotency-Key``）→ body 闭集与形状 →
        HTTP ``override: true`` 一律 403 ``platform_admin_required``（handler
        **恒传** ``override=False`` 给命令层 —— API 证明不了 platform-admin）→
        命令 :func:`shepherd.flow.commands.set_identity_attributes`。整批原子；
        响应只回显请求里出现过的 key 集（按 key 升序）。
        """
        self._require_idempotency_key(request)
        body = dict(request.body or {})
        allowed = flow_commands.IDENTITY_ATTRIBUTE_BODY_FIELDS
        unknown = sorted(str(key) for key in body if str(key) not in allowed)
        if unknown:
            raise errors.invalid_argument(
                "unknown_body_field", field=unknown[0], allowed=list(allowed)
            )
        cleaned, expected, override_flag, reason_text, shape_error = (
            flow_commands._normalize_identity_attribute_batch(
                body.get("attributes"),
                body.get("expected_revisions"),
                body.get("override", False),
                body.get("reason", ""),
            )
        )
        if shape_error is not None:
            raise _command_error(shape_error)
        if override_flag:
            # HTTP 面不承认自称的管理员（override 只在进程内 CLI，§9.3.4）。
            raise errors.ApiError(
                code=errors.CODE_PLATFORM_ADMIN_REQUIRED, http_status=403
            )
        result = flow_commands.set_identity_attributes(
            credential,
            uid=request.path_params.get("uid", ""),
            attributes=cleaned,
            expected_revisions=expected,
            override=False,
            reason=reason_text,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(
            request, credential, result, _IDENTITY_ATTRIBUTES_RESULT_FIELDS
        )

    def _portal_exchange(
        self,
        headers: Mapping[str, str] | None,
        body: bytes | None,
        request_id: str,
    ) -> Response:
        """``POST /v1/auth/exchange`` —— 门户以已验证身份换业务短票。

        三条纪律：密钥未配置 ⇒ 503（不降级）；主体必须**已存在**（只读身份账本，
        绝不在此铸号）；有效期夹在 60 秒到 1 小时之间。
        """
        from shepherd.flow import credentials as credential_store
        from shepherd.identity_store import (
            IdentityStore,
            get_identity_db_path,
            touch_last_seen,
        )

        secret = (os.environ.get("SHEPHERD_PORTAL_SECRET") or "").strip()
        if not secret:
            raise errors.ApiError(
                "exchange_not_configured", "未配置门户交换密钥（SHEPHERD_PORTAL_SECRET）", 503
            )
        given = _header(headers, "x-shepherd-portal-secret")
        if not given or not hmac.compare_digest(given, secret):
            raise errors.unauthorized("portal_secret_invalid")
        try:
            payload = json.loads(body or b"{}")
        except ValueError as exc:
            raise errors.invalid_argument("body_not_json") from exc
        if not isinstance(payload, dict):
            raise errors.invalid_argument("body_not_object")
        uid = str(payload.get("uid") or "").strip()
        if not uid:
            raise errors.invalid_argument("uid_required")
        try:
            ttl = int(payload.get("ttl_seconds") or credential_store.PORTAL_DEFAULT_TTL_SECONDS)
        except (TypeError, ValueError) as exc:
            raise errors.invalid_argument("ttl_invalid") from exc

        store = IdentityStore(get_identity_db_path())
        try:
            ident = store.get_identity(uid)
        finally:
            store.close()
        if ident is None:
            raise errors.unauthorized("identity_not_found")
        if str(ident.status or "").lower() != "active":
            raise errors.account_disabled(f"identity_{ident.status}")
        if str(ident.kind or "").lower() != "human":
            raise errors.invalid_argument("uid_not_human")

        try:
            token, ttl = credential_store.mint_for_portal(
                uid, ttl_seconds=ttl, aud=self.config.resolved_audience()
            )
        except RuntimeError as exc:
            raise errors.ApiError(
                "flow_db_unavailable", "业务库不可写，无法换票", 503
            ) from exc
        # 0.7.3 · #425：门户换票成功 = 该人通过门户登录，盖它的 last_seen_at。
        touch_last_seen(ident.uid)
        return _json(200, {
            "token": token,
            "token_type": "Bearer",
            "uid": ident.uid,
            "audience": self.config.resolved_audience(),
            "ttl_seconds": ttl,
            "expires_at_ms": self._now() + ttl * 1000,
        })

    def _agent_enrollment(
        self,
        headers: Mapping[str, str] | None,
        body: bytes | None,
        request_id: str,
    ) -> Response:
        """``POST /v1/agent-enrollments`` —— 可信 issuer 断言注册智能体（#93a）。

        纪律：不走普通 bearer 鉴权（与门户换票同级公开路由，凭断言头证明）；
        身份字段只从已验签断言取，请求体不接受任何字段；身份 + 映射在同一事务
        原子创建/复用；返回一次性 bootstrap 凭据（明文只在响应里出现一次）。
        """
        from shepherd import agent_enrollment as enrollment
        from shepherd import identity_lookup
        from shepherd.flow import credentials as credential_store
        from shepherd.identity_store import (
            EnrollmentRejected,
            IdentityStore,
            get_identity_db_path,
            touch_last_seen,
        )

        if not enrollment.enrollment_configured():
            raise errors.ApiError(
                code=errors.CODE_ENROLLMENT_NOT_CONFIGURED,
                http_status=503,
                details={"reason": "enrollment_not_configured"},
            )

        raw_body = body or b""
        if raw_body:
            if not _is_json_content_type(_header(headers, "content-type")):
                raise errors.unsupported_media_type("content_type")
            payload = _require_json_object(raw_body)
            if payload:
                field_name = sorted(payload)[0]
                if field_name in FORBIDDEN_PARAMS or field_name in _ENROLLMENT_IDENTITY_FIELDS:
                    raise errors.invalid_argument("client_supplied_identity", field=field_name)
                raise errors.invalid_argument("unknown_body_field", field=field_name)

        assertion_token = _header(headers, enrollment.ASSERTION_HEADER)
        if not assertion_token:
            raise errors.unauthorized("assertion_missing")

        try:
            assertion = enrollment.verify_assertion(assertion_token, now_ms=self._now())
        except enrollment.EnrollmentNotConfigured as exc:
            raise errors.ApiError(
                code=errors.CODE_ENROLLMENT_NOT_CONFIGURED,
                http_status=503,
                details={"reason": "enrollment_not_configured"},
            ) from exc
        except enrollment.InvalidAssertion as exc:
            raise errors.ApiError(
                code=errors.CODE_INVALID_ASSERTION,
                http_status=400,
                details={"reason": exc.reason, **exc.details},
            ) from exc
        except enrollment.AssertionUnauthorized as exc:
            raise errors.unauthorized(exc.reason) from exc
        except enrollment.AssertionReplayed as exc:
            raise errors.ApiError(
                code=errors.CODE_ASSERTION_REPLAYED,
                http_status=409,
                details={"reason": "assertion_replayed"},
            ) from exc
        except identity_lookup.UnknownIssuer as exc:
            raise errors.identity_lookup_error(errors.CODE_UNKNOWN_ISSUER, status=403) from exc
        except identity_lookup.TenantNotAllowed as exc:
            raise errors.identity_lookup_error(
                errors.CODE_TENANT_NOT_ALLOWED, status=403
            ) from exc

        store = IdentityStore(get_identity_db_path())
        try:
            result = store.enroll_external_agent(
                issuer=assertion.issuer,
                tenant=assertion.tenant,
                sub=assertion.sub,
                handle=assertion.handle or None,
                display_name=assertion.display_name,
                framework=assertion.issuer,
            )
        except EnrollmentRejected as exc:
            raise _enrollment_rejected(exc) from exc
        except identity_lookup.InvalidExternalKey as exc:
            raise errors.invalid_argument(f"{exc.field}_{exc.reason}", param=exc.field) from exc
        finally:
            store.close()

        conn = credential_store.connect_for_write()
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            token, expires_at_ms = credential_store.mint_enrollment_key(
                conn, result.identity.uid, now_ms=self._now()
            )
            conn.commit()
        finally:
            guard.close_quietly(conn)

        ident = result.identity
        # 0.7.3 · #425：自助注册成功 = 该 agent 身份露面，盖它的 last_seen_at。
        touch_last_seen(ident.uid)
        return _json(200, {
            "uid": ident.uid,
            "kind": ident.kind,
            "status": ident.status,
            "enrollment": {
                "token": token,
                "aud": credential_store.AUDIENCE_OWNERSHIP_BOOTSTRAP,
                "expires_at_ms": expires_at_ms,
            },
        })

    def _agent_exchange(
        self,
        headers: Mapping[str, str] | None,
        body: bytes | None,
        request_id: str,
    ) -> Response:
        """``POST /v1/auth/agent-exchange`` —— 绑定后的智能体换业务短票（#93b）。

        输入凭据（bearer，自己解析；不走普通 gate）：
        - ``aud=shepherd-ownership-bootstrap``（绑定前 bootstrap）：要求归属绑定已
          active；成功后**原子消费**这次出示的那把 bootstrap 凭据；
        - 普通内核受众的现有 agent 凭据：要求归属 active 且凭据
          ``authz_revision == 当前 binding.effective_credential_revision``（**凭据纪元**；
          旧纪元的票不能换新。授权变更只抬 ``revision`` 不动纪元 ⇒ 改授权不影响换票）。

        只认 ``kind=agent`` 且账号 active；按当前凭据纪元用普通 ``mint_key`` 铸造
        短 TTL（缺省 900 秒，夹在 [60, 3600]）内核受众凭据。不自动授予 owner/grants，
        不接受任何 scope 提权参数。
        """
        from shepherd.flow import credentials as credential_store
        from shepherd.flow import subjects as flow_subjects

        kernel_aud = self.config.resolved_audience()
        bootstrap_aud = credential_store.AUDIENCE_OWNERSHIP_BOOTSTRAP

        raw_body = body or b""
        ttl: int | None = None
        if raw_body:
            if not _is_json_content_type(_header(headers, "content-type")):
                raise errors.unsupported_media_type("content_type")
            payload = _require_json_object(raw_body)
            extra = sorted(set(payload) - {"ttl_seconds"})
            if extra:
                field_name = extra[0]
                if field_name in FORBIDDEN_PARAMS or field_name in _ENROLLMENT_IDENTITY_FIELDS:
                    raise errors.invalid_argument("client_supplied_identity", field=field_name)
                raise errors.invalid_argument("unknown_body_field", field=field_name)
            if "ttl_seconds" in payload:
                raw_ttl = payload.get("ttl_seconds")
                if isinstance(raw_ttl, bool) or not isinstance(raw_ttl, int):
                    raise errors.invalid_argument("ttl_invalid")
                ttl = int(raw_ttl)

        token = auth.bearer_token(headers)
        now = int(self._now())
        effective_ttl = credential_store.ENROLLMENT_DEFAULT_TTL_SECONDS if ttl is None else ttl
        effective_ttl = max(
            credential_store.ENROLLMENT_MIN_TTL_SECONDS,
            min(int(effective_ttl), credential_store.ENROLLMENT_MAX_TTL_SECONDS),
        )

        conn = credential_store.connect_for_write(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            credential = auth.resolve_credential(
                conn,
                token,
                audiences=(kernel_aud, bootstrap_aud),
                now_ms=now,
            )
            uid = str(credential.uid or "").strip()
            account = flow_subjects.resolve_account(uid, conn=conn)
            if account is None:
                raise errors.unauthorized("identity_not_found")
            kind = str(account.kind or "").strip().lower()
            if kind != "agent":
                raise _forbidden("kind_not_agent")
            if not account.active:
                raise errors.account_disabled(f"identity_{account.status}")

            binding = ownership.binding_of(uid)
            if binding is None or not binding.active:
                raise errors.ownership_denied(errors.CODE_AGENT_NOT_BOUND)

            if credential.aud == bootstrap_aud:
                if not credential_store.consume_enrollment_key(conn, token, now_ms=now):
                    # 并发出示同一把 bootstrap：只有赢家能换到票。
                    raise errors.unauthorized("key_revoked")
            else:
                if int(credential.authz_revision or 0) != int(
                    binding.effective_credential_revision or 0
                ):
                    raise errors.ownership_denied(errors.CODE_AUTHZ_STALE)
                registered_owner = str(credential.owner_uid or "").strip()
                if registered_owner != str(binding.owner_uid or "").strip():
                    raise errors.ownership_denied(errors.CODE_OWNER_MISMATCH)

            try:
                fresh = credential_store.mint_key(
                    conn,
                    uid,
                    aud=kernel_aud,
                    label="agent-exchange",
                    ttl_seconds=effective_ttl,
                    now_ms=now,
                )
            except ownership.OwnershipRequired as exc:
                raise errors.ownership_denied(errors.CODE_AGENT_NOT_BOUND) from exc
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            guard.close_quietly(conn)

        # 0.7.3 · #425：智能体换票成功 = 出示凭据的 agent 露面，盖它的 last_seen_at。
        from shepherd import identity_store as identity_ledger

        identity_ledger.touch_last_seen(uid)
        return _json(200, {
            "token": fresh,
            "token_type": "Bearer",
            "uid": uid,
            "aud": kernel_aud,
            "ttl_seconds": effective_ttl,
            "expires_at_ms": now + effective_ttl * 1000,
        })

    def _write_operation(
        self,
        spec: RouteSpec,
        params: Mapping[str, str],
        path: str,
        headers: Mapping[str, str] | None,
        body: bytes | None,
        request_id: str,
    ) -> Response:
        """已进路由表的写操作：鉴权 → 传输解析 → 命令服务（未接上的走 501）。

        🔴 顺序是判据：**鉴权先于一切**（没配 agent_keys 时 ``/v1/*`` 仍 401，
        写路由不得成为绕过口），传输校验（415/400）先于业务 —— 形状不对的请求
        根本不该进命令服务。

        🔴 本层**没有一条 SQL**：这里的连接只用于解析凭据，且以 ``mode=ro`` 打开；
        写库发生在 :mod:`shepherd.flow.commands` 的 ``BEGIN IMMEDIATE`` 事务里。

        🔴 业务 4xx 的**唯一记账点**（设计 §2.4）：鉴权通过之后，把
        「``build_write_request`` + handler 分派」整段包进 ``try / except ApiError``
        —— 记一条 ``api_rejections``（旁路写，永不抛）后原样 ``raise``，响应与头
        逐字不变。身份 / 角色族（带 ``audit_details.reason``）已由既有
        ``write.denied`` 记过，这里跳过 ⇒ 不重复。401 在鉴权层就抛了，天然不记；
        501 / 5xx 不在记录的闭集里，同样不记。
        """
        conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            who = self._authenticate(
                conn,
                headers,
                check_ownership=spec.check_ownership,
                audiences=self._audiences(spec),
            )
        finally:
            db_access.close_quietly(conn)
        request: WriteRequest | None = None
        try:
            request = build_write_request(
                spec.method, path, headers, body, request_id=request_id
            )
            handler = _WRITE_HANDLERS.get(request.operation)
            if handler is None:
                # 归属类写操作**不进命令服务**（它们写的是身份账本，不是 flow.db），
                # 所以单独一张表；它们要 ``Authenticated``（含 kind），不是 ``Credential``。
                ownership_handler = _OWNERSHIP_WRITE_HANDLERS.get(request.operation)
                if ownership_handler is not None:
                    return ownership_handler(self, request, who)
                approval_handler = _APPROVAL_WRITE_HANDLERS.get(request.operation)
                if approval_handler is not None:
                    return approval_handler(self, request, who)
                # 批次 A 的占位：路由在、动作未落地（501，不是 404）
                raise errors.not_implemented(request.route, operation=request.operation)
            return handler(self, request, _credential_of(who))
        except errors.ApiError as exc:
            self._record_write_rejection(
                exc,
                who=who,
                spec=spec,
                params=params,
                request=request,
                request_id=request_id,
            )
            raise

    def _record_write_rejection(
        self,
        error: errors.ApiError,
        *,
        who: auth.Authenticated,
        spec: RouteSpec,
        params: Mapping[str, str],
        request: WriteRequest | None,
        request_id: str,
    ) -> None:
        """业务 4xx 拒绝 ⇒ 一条 ``api_rejections``（**旁路写，不改响应**；设计 §2.4）。

        只记闭集 :data:`_REJECTION_HTTP_STATUSES`；带 ``audit_details.reason`` 的
        身份 / 角色族已由 ``write.denied`` 记过 ⇒ 跳过（无重复）。``request`` 在
        传输解析阶段就失败时是 ``None``（415/400/422），字段改从 ``spec`` /
        ``params`` / ``who`` 取。审计失败只留 WARNING（``insert_rejection`` 自己降级）。
        """
        status = int(error.http_status)
        if status not in _REJECTION_HTTP_STATUSES:
            return
        if str(error.audit_details.get("reason") or ""):
            return
        path_params = dict(params or {})
        if request is not None and request.path_params:
            path_params = {**path_params, **request.path_params}
        resource_type, resource_id = _write_resource_from_params(path_params)
        project_id = str(path_params.get("projectId") or "")
        if not project_id:
            project_id = str(
                error.audit_details.get("project_id")
                or error.details.get("project_id")
                or ""
            )
        if not project_id and resource_id:
            # 业务冲突（409 / 400 / 403 非身份族）的命令层 ``_fail`` 不回传 project_id，
            # 响应体又不许改 ⇒ 记账这一侧在只读连接上按路径参数查一次归属（解不出 ⇒ ""）。
            project_id = self._rejection_project_id(path_params)
        audit_sink.insert_rejection(
            occurred_at_ms=self._now(),
            request_id=request_id,
            method=spec.method,
            endpoint=spec.template,
            operation=spec.handler,
            actor_uid=_audit_actor_uid(who),
            actor_agent=str(who.kind or ""),
            project_id=project_id,
            resource_type=resource_type,
            resource_id=resource_id,
            response_status=status,
            code=str(error.code or ""),
            level=str(error.audit_details.get("failed_level") or ""),
            details=dict(error.details or {}),
            path=self.config.resolved_audit_path(),
        )

    def _rejection_project_id(self, params: Mapping[str, str]) -> str:
        """拒绝记账用：按路径参数解析项目归属（只读连接、解不出 ⇒ ``""``、从不抛）。

        只在「业务冲突」这一族走（``projectId`` 路径之外的任务 / Issue / 交付 / 验收
        等资源）；身份 / 角色族不进本表，命令层已回传 ``project_id``。
        """
        try:
            conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
            if conn is None:
                return ""
            try:
                return _rejection_project_from_params(conn, params)
            finally:
                db_access.close_quietly(conn)
        except Exception:  # noqa: BLE001 - 记账辅助不得影响响应
            return ""

    def _audiences(self, spec: RouteSpec) -> tuple[str, ...] | None:
        """路由允许的受众集合：缺省 ``None``（只认服务端受众）；bootstrap 例外路由
        额外接受 ``shepherd-ownership-bootstrap``（#93b）—— 仅这两条路由。"""
        if not spec.accepts_bootstrap:
            return None
        from shepherd.flow import credentials as credential_store

        return (
            self.config.resolved_audience(),
            credential_store.AUDIENCE_OWNERSHIP_BOOTSTRAP,
        )

    def _authenticate(
        self,
        conn: sqlite3.Connection | None,
        headers: Mapping[str, str] | None,
        *,
        project_id: str = "",
        action: str = "",
        check_ownership: bool = True,
        audiences: tuple[str, ...] | None = None,
    ) -> auth.Authenticated:
        return auth.authenticate(
            conn,
            headers,
            audience=self.config.resolved_audience(),
            audiences=audiences,
            project_id=project_id,
            action=action,
            now_ms=self._now(),
            check_ownership=check_ownership,
        )

    def _authenticate_project(
        self,
        conn: sqlite3.Connection,
        headers: Mapping[str, str] | None,
        project_id: str,
        *,
        path: str,
        request_id: str,
        action: str = reads.ACTION_ISSUE_READ,
    ) -> auth.Authenticated:
        """项目级认证 + **项目级拒绝的审计**（非成员 404 / 角色不足 403 都落 ``read.denied``）。

        对外仍是原样两种状态码：非成员 / 项目不存在 ⇒ 404（不泄露存在性）；成员但
        角色不足 ⇒ 403 ``forbidden_role``。既有读动作都是 reporter 级（任何成员都过）
        ⇒ 403 这一格今天只有 ``audit:read``（maintainer+）够得到。
        """
        try:
            return self._authenticate(
                conn, headers, project_id=project_id, action=action
            )
        except errors.ApiError as exc:
            if exc.http_status in (403, 404):
                audit_sink.record_denial(
                    action="read.denied",
                    resource_type="project",
                    resource_id=project_id,
                    actor_uid="",
                    project_id=project_id,
                    request_id=request_id,
                    code=str(exc.audit_details.get("reason", "")),
                    endpoint=path,
                    http_status=int(exc.http_status),
                    audit_status=403,
                    level=str(exc.audit_details.get("failed_level", "project_authorized")),
                    path=self.config.resolved_audit_path(),
                )
            raise

    # ── 端点实现 ────────────────────────────────────────────────────────

    def _ops(self, path: str, request_id: str) -> Response:
        del request_id
        if path == "/health":
            return _json(
                200,
                {"status": "ok", "service": self.config.service, "version": SERVICE_VERSION},
            )
        if path == "/openapi.json":
            # 契约文档：**没有鉴权、没有过滤、没有重写** —— 就是把 yaml 解析成
            # JSON 发出去。任何「顺手裁剪/补全」都会立刻让 /openapi.json 与
            # 真源分叉，而客户端会拿这份分叉去生成代码。
            return _json(200, openapi_document())
        conn, readonly = db_access.connect_readonly(self.config.resolved_db_path())
        try:
            report = db_access.readiness(
                conn, strict_readonly=readonly, db_path=self.config.resolved_db_path()
            )
        finally:
            db_access.close_quietly(conn)
        report.update({"service": self.config.service, "version": SERVICE_VERSION})
        return _json(200 if report.get("ready") else 503, report)

    def _operation_result(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        *,
        key: str,
        path: str,
        request_id: str,
    ) -> Response:
        """``GET /v1/operations/{key}`` —— 幂等结果查询（**只读，不重放副作用**）。

        - 查不到 / 已过 TTL / 不是本主体的键 ⇒ 404 ``operation_not_found``
          （三者对外同一形状：幂等表按主体划作用域，分开说会泄露别人的键）
        - 键在、结果未写回（首次请求仍在执行）⇒ 409 ``idempotency_in_progress``
        - 其余 ⇒ 200 ``{status_code, response}``，就是当时那次的状态码与响应体
        """
        del path  # 审计只记拒绝，这里没有拒绝
        record = reads.operation_result(conn, key, who.uid, now_ms=self._now())
        if record is None:
            raise errors.operation_not_found()
        status_code = int(record.get("status_code") or 0)
        if status_code <= 0:
            raise errors.ApiError(
                code=errors.CODE_IDEMPOTENCY_IN_PROGRESS,
                http_status=409,
                details={"reason": "in_progress"},
                retryable=True,
            )
        return _json(
            200,
            {"status_code": status_code, "response": record.get("response")},
        )

    def _list_projects(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        query: dict[str, list[str]],
        request_id: str,
    ) -> Response:
        del request_id
        limit, cursor = _paging_params(query)
        payload = reads.list_projects(
            conn, who.uid, cursor=cursor, limit=limit, secret=self.config.cursor_secret
        )
        return _json(200, payload)

    def _agent_branch_route(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        route: str,
        params: Mapping[str, str],
        query: dict[str, list[str]],
    ) -> Response:
        """``GET /v1/agent-branches*`` —— 044 · 0.3.0 S0 只读基础视图（owner 隔离）。

        列表：``state`` / ``project_id`` 过滤 + keyset 游标（新 → 旧）；详情与审计
        不接受任何查询参数。不可见与不存在同码 404 ``agent_branch_not_found``。
        """
        if route == "agent_branch_list":
            _reject_unknown(query, ("state", "project_id", "cursor", "limit"))
            state = _single(query, "state").strip()
            if state and state not in branch_store.BRANCH_STATES:
                raise errors.invalid_argument("invalid_state", param="state")
            payload = reads.list_agent_branches(
                conn,
                who.uid,
                state=state,
                project_id=_single(query, "project_id"),
                cursor=_single(query, "cursor"),
                limit=_single(query, "limit") or pagination.LIMIT_DEFAULT,
                secret=self.config.cursor_secret,
            )
            return _json(200, payload)
        branch_id = params.get("branchId", "")
        if route == "agent_branch_acceptance_tasks":
            _reject_unknown(query, ())
            payload = reads.list_agent_branch_acceptances(conn, branch_id, who.uid)
            if payload is None:
                raise errors.ApiError(
                    code=errors.CODE_AGENT_BRANCH_NOT_FOUND, http_status=404
                )
            return _json(200, payload)
        if route == "agent_branch_audit":
            # 0.3.0 · S2e2：审计事件流支持 keyset 分页（limit / cursor）
            _reject_unknown(query, ("limit", "cursor"))
            payload = reads.get_agent_branch_audit(
                conn,
                branch_id,
                who.uid,
                limit=_single(query, "limit"),
                cursor=_single(query, "cursor") or None,
                secret=self.config.cursor_secret,
            )
            if payload is None:
                raise errors.ApiError(
                    code=errors.CODE_AGENT_BRANCH_NOT_FOUND, http_status=404
                )
            return _json(200, payload)
        if route == "agent_branch_merges":
            _reject_unknown(query, ())
            payload = reads.list_agent_branch_merges(conn, branch_id, who.uid)
            if payload is None:
                raise errors.ApiError(
                    code=errors.CODE_AGENT_BRANCH_NOT_FOUND, http_status=404
                )
            return _json(200, payload)
        if route == "agent_branch_tree":
            _reject_unknown(query, ())
            tree = reads.get_agent_branch_tree(conn, branch_id, who.uid)
            if tree is None:
                raise errors.ApiError(
                    code=errors.CODE_AGENT_BRANCH_NOT_FOUND, http_status=404
                )
            return _json(200, tree)
        if route == "agent_branch_detail":
            _reject_unknown(query, ())
            payload = reads.get_agent_branch(conn, branch_id, who.uid)
        else:
            _reject_unknown(query, ())
            payload = reads.get_agent_branch_audit(conn, branch_id, who.uid)
        if payload is None:
            raise errors.ApiError(
                code=errors.CODE_AGENT_BRANCH_NOT_FOUND, http_status=404
            )
        return _json(200, payload)

    # ── agent run 生命周期（0.3.0 · S1a）─────────────────────────────────

    def _agent_run_route(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        route: str,
        params: Mapping[str, str],
        query: dict[str, list[str]],
    ) -> Response:
        """``GET /v1/agent-runs*`` —— 0.3.0 S1a 生命周期只读视图（owner 隔离）。

        列表：``status`` / ``project_id`` / ``parent_run_id`` / ``root_run_id`` 过滤 +
        keyset 游标（新 → 旧）；详情 = run + attempts + events。不可见与不存在同码
        404 ``agent_run_not_found``（不泄露存在性）。
        """
        if route == "agent_run_routes":
            # 0.3.0 · S2a：route 目录（只读；只给 route_id / name / description）。
            _reject_unknown(query, ("profile",))
            owner_profile = _single(query, "profile").strip()
            items = self.config.route_catalog().list_public(
                viewer_uid=who.uid,
                viewer_owner_uid=who.owner_uid,
                owner_profile=owner_profile,
            )
            return _json(200, {"items": items})
        if route == "agent_run_list":
            _reject_unknown(
                query,
                ("status", "project_id", "parent_run_id", "root_run_id", "cursor", "limit"),
            )
            status = _single(query, "status").strip()
            if status and status not in branch_store.RUN_STATUSES:
                raise errors.invalid_argument("invalid_state", param="status")
            payload = reads.list_agent_runs(
                conn,
                who.uid,
                status=status,
                project_id=_single(query, "project_id"),
                parent_run_id=_single(query, "parent_run_id"),
                root_run_id=_single(query, "root_run_id"),
                cursor=_single(query, "cursor"),
                limit=_single(query, "limit") or pagination.LIMIT_DEFAULT,
                secret=self.config.cursor_secret,
            )
            return _json(200, payload)
        run_id = params.get("runId", "")
        if route == "agent_run_tree":
            _reject_unknown(query, ())
            tree = reads.get_agent_run_tree(conn, run_id, who.uid)
            if tree is None:
                raise errors.ApiError(
                    code=errors.CODE_AGENT_RUN_NOT_FOUND, http_status=404
                )
            return _json(200, tree)
        if route == "agent_run_wake_inbox":
            _reject_unknown(query, ("include_consumed", "limit"))
            include_consumed = _query_bool(query, "include_consumed", False)
            limit_raw = _single(query, "limit").strip()
            limit = 200
            if limit_raw:
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise errors.invalid_argument("invalid_limit", param="limit") from exc
                if limit < 1 or limit > 500:
                    raise errors.invalid_argument("invalid_limit", param="limit")
            run = wake_inbox.visible_run(conn, run_id, who.uid)
            if run is None:
                raise errors.ApiError(
                    code=errors.CODE_AGENT_RUN_NOT_FOUND, http_status=404
                )
            return _json(
                200,
                wake_inbox.inbox(
                    conn, run_id, include_consumed=include_consumed, limit=limit
                ),
            )
        if route == "agent_run_messages":
            _reject_unknown(query, ("status", "limit"))
            status_q = _single(query, "status").strip()
            limit_raw = _single(query, "limit").strip()
            limit = 200
            if limit_raw:
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise errors.invalid_argument("invalid_limit", param="limit") from exc
            try:
                payload = run_messages.list_messages(
                    conn, viewer_uid=who.uid, run_id=run_id, status=status_q, limit=limit
                )
            except run_messages.MessageError as exc:
                raise errors.ApiError(
                    code=exc.code,
                    message=exc.message,
                    http_status=flow_commands.http_status_for(exc.code),
                    details=dict(exc.details or {}),
                ) from exc
            return _json(200, payload)
        if route == "agent_run_handoff":
            _reject_unknown(query, ())
            payload = reads.get_agent_run_handoff(conn, run_id, who.uid)
            if payload is None:
                raise errors.ApiError(
                    code=errors.CODE_AGENT_RUN_NOT_FOUND, http_status=404
                )
            return _json(200, payload)
        if route == "agent_run_wait":
            _reject_unknown(query, ("timeout_ms", "poll_ms"))
            timeout_ms = _query_int(query, "timeout_ms", 30000, low=0, high=120000)
            poll_ms = _query_int(query, "poll_ms", 200, low=20, high=5000)
            return _agent_run_wait(conn, who, run_id, timeout_ms, poll_ms)
        _reject_unknown(query, ())
        payload = reads.get_agent_run(conn, run_id, who.uid)
        if payload is None:
            raise errors.ApiError(code=errors.CODE_AGENT_RUN_NOT_FOUND, http_status=404)
        # 0.3.0 · S2b1：返回 manifest 前校验冻结摘要 —— 被篡改 / digest 不匹配 ⇒ 拒绝。
        _require_valid_run_context(payload.get("run") or {})
        return _json(200, payload)

    def _agent_branch_create(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches`` —— 创建工程分支（快照 + worktree + file_scope）。

        0.3.0 · S2b2：工程类只允许 ``git-worktree``（不支持 ⇒ 409
        ``git_worktree_unsupported``，无降级）；非 Git / 非工程项目拒绝；任何
        校验 / Git 失败都发生在写库之前（不留下半条分支或悬空 worktree）。
        """
        body = dict(request.body or {})
        file_scope_raw = body.get("file_scope")
        if file_scope_raw is not None and not isinstance(file_scope_raw, (list, tuple)):
            raise errors.invalid_argument("file_scope_not_array", field="file_scope")
        preset_generation_raw = body.get("preset_generation", 0)
        if isinstance(preset_generation_raw, bool) or not isinstance(preset_generation_raw, int):
            raise errors.invalid_argument(
                "preset_generation_not_integer", field="preset_generation"
            )
        result = flow_commands.create_agent_branch(
            credential,
            project_id=_optional_text(body, "project_id"),
            name=_optional_text(body, "name"),
            file_scope=file_scope_raw,
            base_commit=_optional_text(body, "base_commit"),
            base_checkpoint_id=_optional_text(body, "base_checkpoint_id"),
            base_context_digest=_optional_text(body, "base_context_digest"),
            base_preset_id=_optional_text(body, "base_preset_id"),
            preset_generation=preset_generation_raw,
            coordination_mode=_optional_text(body, "coordination_mode"),
            profile_id=_optional_text(body, "profile_id"),
            created_by_run_id=_optional_text(body, "created_by_run_id"),
            issue_id=_optional_text(body, "issue_id"),
            task_id=_optional_text(body, "task_id"),
            env_recipe_ref=_optional_text(body, "env_recipe_ref"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(request, credential, result, _AGENT_BRANCH_FIELDS)

    def _agent_branch_env_verify(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/env:verify`` —— 重算指纹 / 跑 recipe。

        0.3.0 · S2b3：无 recipe ⇒ 确认 ``baseline``；有 recipe ⇒ ``prepare`` +
        ``verify``（argv 数组、``shell=False``；非零 / 超时 ⇒ ``failed``）；指纹
        不一致 ⇒ ``drift``。响应只给状态、指纹摘要与脱敏步骤摘要（不含 argv /
        子进程环境 / 原始输出）。
        """
        body = dict(request.body or {})
        if body:
            raise errors.invalid_argument("unknown_field", field=sorted(body)[0])
        result = flow_commands.verify_agent_branch_env(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(request, credential, result, _AGENT_BRANCH_ENV_VERIFY_FIELDS)

    def _agent_branch_env_cleanup(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/env:cleanup`` —— 只清环境（不删 worktree）。"""
        body = dict(request.body or {})
        if body:
            raise errors.invalid_argument("unknown_field", field=sorted(body)[0])
        result = flow_commands.cleanup_agent_branch_env(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(
            request, credential, result, _AGENT_BRANCH_ENV_CLEANUP_FIELDS
        )

    def _agent_branch_env_rebaseline(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/env:rebaseline`` —— 推进 env 基线。

        0.3.0 · F1 · #208：分支提交推进 worktree ``head_commit`` 后冻结指纹必然
        drift；本端点显式重算当前 head 指纹并持久化（有 recipe ⇒ ``prepare`` →
        ``verify`` 成功后 ``verified``；无 recipe ⇒ baseline 校验后 ``baseline``）。
        仅 owner / 父 run / 授权控制器可调用（producer / 任意 child run 403
        ``env_rebaseline_not_allowed``），仅 ``changes_requested`` / ``conflicted``
        分支可调用（409 ``env_rebaseline_not_applicable``）；失败 fail closed
        （不写回、不降级）。
        """
        body = dict(request.body or {})
        allowed = ("actor_run_id", "reason")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        result = flow_commands.rebaseline_agent_branch_env(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            actor_run_id=_optional_text(body, "actor_run_id"),
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(
            request, credential, result, _AGENT_BRANCH_ENV_REBASELINE_FIELDS
        )

    def _agent_run_create(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs`` —— 创建 manual run（``request_id`` 幂等）。

        0.3.0 · S2a：可选 ``route_id`` / ``overrides``（ad-hoc 覆盖）在写库前解析并
        冻结进 ``route_snapshot_json``；任何选型拒绝码 ⇒ 400/403/404/409，不落半条 run。
        """
        body = dict(request.body or {})
        overrides_raw = body.get("overrides")
        if overrides_raw is not None and not isinstance(overrides_raw, dict):
            raise errors.invalid_argument("overrides_not_object", field="overrides")
        context_raw = body.get("context")
        if context_raw is not None and not isinstance(context_raw, dict):
            raise errors.invalid_argument("context_not_object", field="context")
        result = flow_commands.create_agent_run(
            credential,
            project_id=_optional_text(body, "project_id"),
            parent_run_id=_optional_text(body, "parent_run_id"),
            owner_profile=_optional_text(body, "owner_profile"),
            role=_optional_text(body, "role") or "executor",
            run_request_id=_optional_text(body, "request_id"),
            provider=_optional_text(body, "provider") or "native",
            route_id=_optional_text(body, "route_id"),
            overrides=overrides_raw,
            context=context_raw,
            branch_id=_optional_text(body, "branch_id"),
            catalog=self.config.route_catalog(),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_FIELDS)

    def _agent_run_preview(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/preview`` —— route 解析预览（**只解析不落库**）。

        与 create 共用 ``resolve_route`` 判据：预览通过 ⇔ 同入参创建也会通过；
        不写 run、不写事件、不写幂等账本。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - _AGENT_RUN_PREVIEW_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        overrides_raw = body.get("overrides")
        if overrides_raw is not None and not isinstance(overrides_raw, dict):
            raise errors.invalid_argument("overrides_not_object", field="overrides")
        result = flow_commands.preview_agent_run(
            credential,
            parent_run_id=_optional_text(body, "parent_run_id"),
            owner_profile=_optional_text(body, "owner_profile"),
            route_id=_optional_text(body, "route_id"),
            overrides=overrides_raw,
            catalog=self.config.route_catalog(),
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_PREVIEW_FIELDS)

    def _agent_context_preview(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/context-manifest:preview`` —— context 解析预览（**只解析不落库**）。

        与 create / attach 共用同一个 ``agent_run_context.resolve_context`` 判据：
        预览通过 ⇔ 同入参创建 / attach 也会通过；不写 run / 事件 / 幂等账本。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - _AGENT_CONTEXT_PREVIEW_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        context_raw = body.get("context")
        if context_raw is not None and not isinstance(context_raw, dict):
            raise errors.invalid_argument("context_not_object", field="context")
        result = flow_commands.preview_agent_run_context(
            credential,
            parent_run_id=_optional_text(body, "parent_run_id"),
            context=context_raw,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_CONTEXT_PREVIEW_FIELDS)

    def _agent_context_attach(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/context-manifest`` —— 一次性 attach（**write-once**）。

        已有 manifest 的 run ⇒ 409 ``context_manifest_immutable``（创建 / attach 写入后不可变）；
        校验与 create 完全相同（fork 只从 verified checkpoint 前缀截取）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - _AGENT_CONTEXT_ATTACH_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        context_raw = body.get("context")
        if context_raw is not None and not isinstance(context_raw, dict):
            raise errors.invalid_argument("context_not_object", field="context")
        result = flow_commands.attach_agent_run_context(
            credential,
            run_id=request.path_params.get("runId", ""),
            context=context_raw,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_FIELDS)

    def _agent_run_claim(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/claim`` —— CAS 领取 + 建 active attempt。"""
        body = dict(request.body or {})
        result = flow_commands.claim_agent_run(
            credential,
            run_id=request.path_params.get("runId", ""),
            worker_id=_require_text(body, "worker_id"),
            provider=_optional_text(body, "provider") or "native",
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_CLAIM_FIELDS)

    def _agent_run_heartbeat(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/heartbeat`` —— 报活 + 续租（30s 周期 / 90s 租约）。"""
        body = dict(request.body or {})
        result = flow_commands.heartbeat_agent_run(
            credential,
            run_id=request.path_params.get("runId", ""),
            attempt_id=_require_text(body, "attempt_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AGENT_RUN_HEARTBEAT_FIELDS
        )

    def _agent_run_finish(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/attempts/{attemptId}/finish`` —— worker 写结果。"""
        body = dict(request.body or {})
        result = flow_commands.finish_agent_run(
            credential,
            run_id=request.path_params.get("runId", ""),
            attempt_id=request.path_params.get("attemptId", ""),
            status=_require_text(body, "status"),
            waiting_reason=_optional_text(body, "waiting_reason"),
            error_code=_optional_text(body, "error_code"),
            error_summary=_optional_text(body, "error_summary"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_CLAIM_FIELDS)

    def _agent_run_cancel(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/cancel`` —— 取消（默认级联子树）。"""
        body = dict(request.body or {})
        cascade_value = body.get("cascade", True)
        if cascade_value is None:
            cascade_value = True
        if not isinstance(cascade_value, bool):
            raise errors.invalid_argument("cascade_not_boolean", field="cascade")
        result = flow_commands.cancel_agent_run(
            credential,
            run_id=request.path_params.get("runId", ""),
            cascade=cascade_value,
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_CANCEL_FIELDS)

    # ── agent run 恢复语义（0.3.0 · S1b）─────────────────────────────────

    def _agent_checkpoint_create(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/checkpoints`` —— 落恢复边界（prepared）。"""
        body = dict(request.body or {})
        raw_state = body.get("state", {})
        if raw_state is None:
            raw_state = {}
        if not isinstance(raw_state, dict):
            raise errors.invalid_argument("state_not_object", field="state")
        step_key = _optional_text(body, "step_key") or _optional_text(body, "current_step")
        result = flow_commands.create_agent_checkpoint(
            credential,
            run_id=request.path_params.get("runId", ""),
            kind=_optional_text(body, "kind") or "step",
            step_key=step_key,
            state=raw_state,
            state_ref=_optional_text(body, "state_ref"),
            state_digest=_optional_text(body, "state_digest"),
            definition_digest=_optional_text(body, "definition_digest"),
            checkpoint_idempotency_key=_optional_text(body, "idempotency_key"),
            attempt_id=_optional_text(body, "attempt_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AGENT_CHECKPOINT_CREATE_FIELDS
        )

    def _agent_checkpoint_verify(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../checkpoints/{checkpointId}/verify`` —— prepared → verified。"""
        result = flow_commands.verify_agent_checkpoint(
            credential,
            run_id=request.path_params.get("runId", ""),
            checkpoint_id=request.path_params.get("checkpointId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AGENT_CHECKPOINT_VERIFY_FIELDS
        )

    def _agent_checkpoint_invalidate(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../checkpoints/{checkpointId}/invalidate`` —— prepared → invalid。"""
        body = dict(request.body or {})
        result = flow_commands.invalidate_agent_checkpoint(
            credential,
            run_id=request.path_params.get("runId", ""),
            checkpoint_id=request.path_params.get("checkpointId", ""),
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AGENT_CHECKPOINT_INVALIDATE_FIELDS
        )

    def _agent_effect_intent(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/effects`` —— 登记 effect intent。"""
        body = dict(request.body or {})
        result = flow_commands.record_agent_effect(
            credential,
            run_id=request.path_params.get("runId", ""),
            effect_key=_require_text(body, "effect_key"),
            kind=_optional_text(body, "kind"),
            target_ref=_optional_text(body, "target_ref"),
            checkpoint_id=_optional_text(body, "checkpoint_id"),
            step_key=_optional_text(body, "step_key"),
            effect_idempotency_key=_optional_text(body, "idempotency_key"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_EFFECT_INTENT_FIELDS)

    def _agent_effect_resolve(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../effects/{effectKey}/resolve`` —— 落 effect 结果。"""
        body = dict(request.body or {})
        result = flow_commands.resolve_agent_effect(
            credential,
            run_id=request.path_params.get("runId", ""),
            effect_key=request.path_params.get("effectKey", ""),
            status=_require_text(body, "status"),
            evidence_ref=_optional_text(body, "evidence_ref"),
            checkpoint_id=_optional_text(body, "checkpoint_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_EFFECT_RESOLVE_FIELDS)

    def _agent_effect_reconcile(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../effects/{effectKey}/reconcile`` —— 显式对账 unknown。"""
        body = dict(request.body or {})
        result = flow_commands.reconcile_agent_effect(
            credential,
            run_id=request.path_params.get("runId", ""),
            effect_key=request.path_params.get("effectKey", ""),
            status=_require_text(body, "status"),
            evidence_ref=_optional_text(body, "evidence_ref"),
            checkpoint_id=_optional_text(body, "checkpoint_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AGENT_EFFECT_RECONCILE_FIELDS
        )

    def _agent_run_pause(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/pause`` —— 请求暂停（checkpoint 边界生效）。"""
        body = dict(request.body or {})
        result = flow_commands.pause_agent_run(
            credential,
            run_id=request.path_params.get("runId", ""),
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_PAUSE_FIELDS)

    def _agent_run_resume(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/resume`` —— 从 verified checkpoint 起新 attempt。"""
        body = dict(request.body or {})
        result = flow_commands.resume_agent_run(
            credential,
            run_id=request.path_params.get("runId", ""),
            checkpoint_id=_optional_text(body, "checkpoint_id"),
            worker_id=_optional_text(body, "worker_id"),
            resume_request_id=_optional_text(body, "resume_request_id"),
            authorization_ref=_optional_text(body, "authorization_ref"),
            provider=_optional_text(body, "provider") or "native",
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_RESUME_FIELDS)

    def _agent_run_progress(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/progress`` —— worker 在步骤边界写进度事件。

        0.3.0 · S2c1：append-only ``agent_events``（``run.progress``），不改
        ``run.status``；只允许当前 active attempt 的授权 worker 写（过期 ⇒ 409
        ``stale_attempt``）；摘要截断、命中密钥模式 ⇒ 400 ``progress_secret_detected``。
        """
        body = dict(request.body or {})
        allowed = ("attempt_id", "step", "summary", "percent")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        result = flow_commands.record_agent_progress(
            credential,
            run_id=request.path_params.get("runId", ""),
            attempt_id=_optional_text(body, "attempt_id"),
            step=body.get("step", ""),
            summary=body.get("summary", ""),
            percent=body.get("percent"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_PROGRESS_FIELDS)

    def _agent_run_wake_ack(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/wake-inbox:ack`` —— ack 父 run 的唤醒收件箱。

        0.3.0 · S2c1：按 ``wake_id`` / ``wake_ids`` 或 ``all=true`` ack；只作用于本 run
        名下的行；已 ack 的保留首次时间（幂等）；跨 owner ⇒ 404 ``agent_run_not_found``。
        """
        body = dict(request.body or {})
        allowed = ("wake_id", "wake_ids", "all")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        ack_all_raw = body.get("all", False)
        if ack_all_raw is not None and not isinstance(ack_all_raw, bool):
            raise errors.invalid_argument("all_not_boolean", field="all")
        result = flow_commands.ack_agent_wake_inbox(
            credential,
            run_id=request.path_params.get("runId", ""),
            wake_id=_optional_text(body, "wake_id"),
            wake_ids=body.get("wake_ids"),
            ack_all=bool(ack_all_raw),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_WAKE_ACK_FIELDS)

    def _agent_run_message_create(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/messages`` —— 入队一条指令消息（queued）。

        0.3.0 · S2c2：只入队，不即时投递（checkpoint 边界 / resume 响应交给 worker）；
        仅 run owner / 父 run owner 可发；终态 run ⇒ 409 ``run_not_active``；
        body 空白 / 超长 / 命中密钥模式 ⇒ 400（不落库）；``request_id`` 同 run 幂等。
        """
        body = dict(request.body or {})
        allowed = ("body", "kind", "request_id")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        raw_body = body.get("body")
        if not isinstance(raw_body, str):
            raise errors.invalid_argument("message_body_not_string", field="body")
        result = flow_commands.create_agent_message(
            credential,
            run_id=request.path_params.get("runId", ""),
            body=raw_body,
            kind=_optional_text(body, "kind") or "instruction",
            message_request_id=_optional_text(body, "request_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_MESSAGE_CREATE_FIELDS)

    def _agent_run_messages_ack(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/messages:ack`` —— active attempt ack 已投递消息。"""
        body = dict(request.body or {})
        allowed = ("attempt_id", "message_id", "message_ids", "all")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        ack_all_raw = body.get("all", False)
        if ack_all_raw is not None and not isinstance(ack_all_raw, bool):
            raise errors.invalid_argument("all_not_boolean", field="all")
        result = flow_commands.ack_agent_messages(
            credential,
            run_id=request.path_params.get("runId", ""),
            attempt_id=_optional_text(body, "attempt_id"),
            message_id=_optional_text(body, "message_id"),
            message_ids=body.get("message_ids"),
            ack_all=bool(ack_all_raw),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_MESSAGES_ACK_FIELDS)

    def _agent_run_handoff(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-runs/{runId}/handoff`` —— 提交结构化 handoff manifest。

        0.3.0 · S2d1：schema 校验（非 Markdown / 非完整对话 / 无密钥模式）→ 工程分支
        commit / head / patch_digest / env_fingerprint / unknown effect 核对 → 写入
        ``delivery_manifests``（``source_kind=agent_run``）并把 branch 从 ``open`` 置
        ``submitted``；同 ``(agent_run_id, manifest_digest)`` 幂等（200 created=false）。
        请求体既接受 manifest 本体，也接受单键包装 ``{"manifest": {...}}``。
        """
        body = dict(request.body or {})
        raw: Any = body
        if len(body) == 1 and "manifest" in body:
            raw = body["manifest"]
        result = flow_commands.submit_agent_handoff(
            credential,
            run_id=request.path_params.get("runId", ""),
            manifest=raw,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_RUN_HANDOFF_FIELDS)

    def _agent_branch_acceptance_task_create(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/acceptance-tasks`` —— 新建验收任务。"""
        body = dict(request.body or {})
        allowed = ("assignee_kind", "assignee_ref", "criteria_version", "grant_json", "grant")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        grant = body.get("grant_json", body.get("grant"))
        if grant is not None and not isinstance(grant, dict):
            raise errors.invalid_argument("grant_not_object", field="grant_json")
        result = flow_commands.create_agent_branch_acceptance(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            assignee_kind=_optional_text(body, "assignee_kind"),
            assignee_ref=_optional_text(body, "assignee_ref"),
            criteria_version=_optional_text(body, "criteria_version"),
            grant=grant,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AGENT_BRANCH_ACCEPTANCE_CREATE_FIELDS
        )

    def _agent_branch_review(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/review`` —— 落验收结论。"""
        body = dict(request.body or {})
        allowed = (
            "acceptance_id",
            "verdict",
            "reasons",
            "evidence_json",
            "evidence",
            "reviewer_run_id",
        )
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        evidence = body.get("evidence_json", body.get("evidence"))
        if evidence is not None and not isinstance(evidence, dict):
            raise errors.invalid_argument("evidence_not_object", field="evidence_json")
        result = flow_commands.review_agent_branch(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            acceptance_id=_optional_text(body, "acceptance_id"),
            verdict=_optional_text(body, "verdict"),
            reasons=body.get("reasons"),
            evidence=evidence,
            reviewer_run_id=_optional_text(body, "reviewer_run_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AGENT_BRANCH_REVIEW_FIELDS
        )

    def _agent_branch_rework(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/rework`` —— 同分支起新 executor run。"""
        body = dict(request.body or {})
        allowed = ("reason", "request_id")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        result = flow_commands.rework_agent_branch(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            reason=_optional_text(body, "reason"),
            rework_request_id=_optional_text(body, "request_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(
            request, credential, result, _AGENT_BRANCH_REWORK_FIELDS
        )

    def _agent_branch_merge(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/merge`` —— rebase 合回。

        0.3.0 · S2e1：accepted 前置（acceptance task pass + accepted head/patch 与
        handoff 一致）、合并权限（producer run 一律 403 ``merge_not_allowed``）、
        固定 ``snapshot..head`` 范围 rebase（无 merge commit）、目标移动时
        post-rebase 复核、幂等（同一 ``request_id`` / 重复 merge）。
        """
        body = dict(request.body or {})
        allowed = (
            "acceptance_id",
            "request_id",
            "actor_run_id",
            "verify_commands",
            "verify_command",
            "verify_evidence",
            "verify_timeout_seconds",
        )
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        commands = body.get("verify_commands", body.get("verify_command"))
        if commands is not None and not isinstance(commands, (list, tuple)):
            raise errors.invalid_argument(
                "verify_commands_not_array", field="verify_commands"
            )
        evidence = body.get("verify_evidence")
        if evidence is not None and not isinstance(evidence, dict):
            raise errors.invalid_argument(
                "verify_evidence_not_object", field="verify_evidence"
            )
        result = flow_commands.merge_agent_branch(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            acceptance_id=_optional_text(body, "acceptance_id"),
            merge_request_id=_optional_text(body, "request_id"),
            actor_run_id=_optional_text(body, "actor_run_id"),
            verify_commands=commands,
            verify_evidence=evidence,
            verify_timeout_seconds=body.get("verify_timeout_seconds"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(request, credential, result, _AGENT_BRANCH_MERGE_FIELDS)

    def _agent_branch_discard(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/discard`` —— 分支放弃 + 清理。

        0.3.0 · S2e2：owner 隔离（404 ``agent_branch_not_found``）；已 merged ⇒ 409
        ``branch_already_merged``；producer 不能放弃已验收分支（403
        ``discard_not_allowed``）；env cleanup → integration 残留 → worktree 移除
        （失败 fail closed 409 ``worktree_cleanup_failed``）→ ``state=discarded`` +
        活动 run 级联取消；重复调用幂等（``deduplicated=true``）。
        """
        body = dict(request.body or {})
        allowed = ("reason", "request_id", "actor_run_id")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        result = flow_commands.discard_agent_branch(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            reason=_optional_text(body, "reason"),
            discard_request_id=_optional_text(body, "request_id"),
            actor_run_id=_optional_text(body, "actor_run_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(
            request, credential, result, _AGENT_BRANCH_DISCARD_FIELDS
        )

    def _agent_branch_pause(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/pause`` —— 对分支当前 run 请求暂停。"""
        body = dict(request.body or {})
        allowed = ("reason",)
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        result = flow_commands.pause_agent_branch(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_BRANCH_PAUSE_FIELDS)

    def _agent_branch_resume(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/resume`` —— 分支当前 run 起新 attempt。"""
        body = dict(request.body or {})
        allowed = ("checkpoint_id", "worker_id", "resume_request_id", "authorization_ref", "provider")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        result = flow_commands.resume_agent_branch(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            checkpoint_id=_optional_text(body, "checkpoint_id"),
            worker_id=_optional_text(body, "worker_id"),
            resume_request_id=_optional_text(body, "resume_request_id"),
            authorization_ref=_optional_text(body, "authorization_ref"),
            provider=_optional_text(body, "provider") or "native",
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
            recipes_path=self.config.resolved_env_recipes_path(),
        )
        return self._command_result(request, credential, result, _AGENT_BRANCH_RESUME_FIELDS)

    def _agent_branch_cancel(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/cancel`` —— 取消分支当前 run（默认级联子树）。"""
        body = dict(request.body or {})
        allowed = ("cascade", "reason")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        cascade_raw = body.get("cascade", True)
        if cascade_raw is not None and not isinstance(cascade_raw, bool):
            raise errors.invalid_argument("cascade_not_boolean", field="cascade")
        result = flow_commands.cancel_agent_branch(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            cascade=bool(cascade_raw) if cascade_raw is not None else True,
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(request, credential, result, _AGENT_BRANCH_CANCEL_FIELDS)

    def _agent_branch_message_create(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/agent-branches/{branchId}/messages`` —— 转投当前 run 的消息队列。"""
        body = dict(request.body or {})
        allowed = ("body", "kind", "request_id")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_field", field=unknown[0])
        raw_body = body.get("body")
        if not isinstance(raw_body, str):
            raise errors.invalid_argument("message_body_not_string", field="body")
        result = flow_commands.send_agent_branch_message(
            credential,
            branch_id=request.path_params.get("branchId", ""),
            body=raw_body,
            kind=_optional_text(body, "kind") or "instruction",
            message_request_id=_optional_text(body, "request_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _AGENT_BRANCH_MESSAGE_FIELDS
        )

    def _story_route(
        self,
        conn: sqlite3.Connection,
        *,
        who_headers: Mapping[str, str] | None,
        route: str,
        ident: str,
        number: str = "",
        query: dict[str, list[str]],
        path: str,
        request_id: str,
    ) -> Response:
        if route == "project_issue_detail":
            who = self._authenticate(conn, who_headers)
            _reject_unknown(query, ())
            detail = reads.get_issue_by_project_number(
                conn, ident, number, who.uid, now_ms=self._now()
            )
            if detail is None:
                self._deny_story(conn, f"{ident}-{number}", who, path, request_id)
            etag = f'"rev={detail["revision"]}"'
            return _json(200, detail, headers={"ETag": etag})

        if route == "project_stories":
            who = self._authenticate_project(
                conn, who_headers, ident, path=path, request_id=request_id
            )
            # 端点级白名单（0.7.2）：本列表自己声明契约里的过滤参数，公共层只剩
            # limit/cursor —— 带上 ``business_line_key``（契约 / design §4.4 早就声明，
            # 却曾漏在公共白名单外 ⇒ 带过滤就 400），projects / members 也不再吞别人的键。
            limit, cursor = _paging_params(
                query,
                extra=(
                    "status",
                    "type",
                    "target_version_id",
                    "business_line_key",
                    # 0.7.2 · 迁移 070 · Sprint 归属过滤（原生参数，不走 field.*；§8.5）
                    "sprint_id",
                    # 0.7.3 · #268：按父工作项过滤（原生参数，不走 field.*）
                    "parent_issue_id",
                    "include",
                    "sort",
                ),
                prefixes=("field.",),
            )
            status = _single(query, "status")
            # 0.7.1 - #260 M3 - list does not carry custom fields by default;
            # include=fields opts in (section 7.4 of the design doc).
            include_raw = _single(query, "include").strip().lower()
            if include_raw not in ("", "fields"):
                raise errors.invalid_argument(
                    "invalid_include", param="include", allowed=["fields"]
                )
            payload = reads.list_issues(
                conn,
                ident,
                who.uid,
                status=status,
                issue_type=_single(query, "type"),
                target_version_id=_single(query, "target_version_id"),
                business_line_key=_single(query, "business_line_key"),
                # 0.7.2 · 迁移 070 · Sprint 过滤：空值不过滤；非空进 cursor scope
                sprint_id=_single(query, "sprint_id"),
                # 0.7.3 · #268 · 父工作项过滤：空值不过滤；非空进 cursor scope
                parent_issue_id=_single(query, "parent_issue_id"),
                cursor=cursor,
                limit=limit,
                secret=self.config.cursor_secret,
                include_fields=(include_raw == "fields"),
                # 0.7.1 · #260 M5 · §4.2–§4.4：``field.<key>[.<op>]`` 过滤 + ``sort=±field.<key>``
                # 排序 + 游标 scope（整个 query 传下去，只消费这两族参数）。
                field_query=query,
            )
            return _json(200, payload)

        who = self._authenticate(conn, who_headers)
        if route == "story_detail":
            _reject_unknown(query, ())
            detail = reads.get_issue(conn, ident, who.uid, now_ms=self._now())
            if detail is None:
                self._deny_story(conn, ident, who, path, request_id)
            etag = f'"rev={detail["revision"]}"'
            return _json(200, detail, headers={"ETag": etag})
        if route == "issue_workflow":
            # 0.6.0 · #407 M1c：成员可读（同一可见性口径：看不见 ⇒ 404 story_not_found）
            _reject_unknown(query, ())
            return self._issue_workflow(conn, who, ident, path=path, request_id=request_id)
        if route == "story_flow":
            _reject_unknown(query, ())
            ident = reads.resolve_issue_id(conn, ident)
            flow = reads.get_story_flow(conn, ident, who.uid)
            if flow is None:
                self._deny_story(conn, ident, who, path, request_id)
            return _json(200, flow)
        raise errors.internal_error(f"unhandled_route:{route}")

    def _issue_task_counts(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        project_id: str,
        query: dict[str, list[str]],
    ) -> Response:
        """``GET /v1/projects/{projectId}/issue-task-counts`` —— 任务计数聚合读面（#384）。

        只读：零写 SQL、不写库、不建迁移。``issueIds`` 必填、逗号分隔：
        原始项最多 200 个（含重复项；超限 400）、去空白后不得有空项、重复 id
        去重并保留首次出现顺序。未知 / 重复 query 参数 400。
        不可见或不存在一律进 ``missing_ids``（不区分二者）。
        """
        _reject_unknown(query, ("issueIds",))
        raw = _single(query, "issueIds")
        parts = [part.strip() for part in raw.split(",")] if raw.strip() else []
        if not parts:
            raise errors.invalid_argument("issue_ids_required", param="issueIds")
        if len(parts) > ISSUE_TASK_COUNTS_MAX:
            raise errors.invalid_argument(
                "issue_ids_too_many",
                param="issueIds",
                max=ISSUE_TASK_COUNTS_MAX,
                count=len(parts),
            )
        if any(not part for part in parts):
            raise errors.invalid_argument("issue_id_invalid", param="issueIds")
        issue_ids: list[str] = []
        seen: set[str] = set()
        for part in parts:
            if part in seen:
                continue
            seen.add(part)
            issue_ids.append(part)
        return _json(
            200,
            reads.issue_task_counts(
                conn,
                project_id,
                who.uid,
                issue_ids,
                action=reads.ACTION_ISSUE_READ,
            ),
        )

    def _issue_resolve(
        self,
        conn: sqlite3.Connection,
        body: bytes | None,
        who: auth.Authenticated,
        query: dict[str, list[str]],
        request_id: str,
    ) -> Response:
        """``POST /v1/issues/resolve`` —— Issue 按 ID 批量只读解析（0.7.2）。

        请求体只认 ``{"issue_ids": [...], "include"?: "fields"}``：``issue_ids`` 必须
        是非空数组、最多 200 项、每项非空字符串；重复 ID 去重并保留首次出现顺序；
        ``include`` 只允许空 / ``"fields"``；未知字段 / 非法形状一律 400
        ``invalid_argument``。响应 ``{"items": [...], "missing_ids": [...]}``：``items``
        与去重后请求顺序对齐，形状与 Issue 列表投影相同（**不含 content**）；不可见 /
        不存在 / 无权 / 已软删一律进 ``missing_ids``，不区分、不泄露存在性。

        只读：不写库、不走写侧审批 / 幂等；未知 query 参数 400（批量请求无分页）。
        """
        del request_id
        _reject_unknown(query, ())
        payload = _require_json_object(body or b"")
        unknown = sorted(
            field for field in payload if field not in ("issue_ids", "include")
        )
        if unknown:
            raise errors.invalid_argument("unknown_body_field", field=unknown[0])
        raw_ids = payload.get("issue_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            raise errors.invalid_argument("issue_ids_required")
        if len(raw_ids) > ISSUE_RESOLVE_MAX:
            raise errors.invalid_argument(
                "issue_ids_too_many",
                max=ISSUE_RESOLVE_MAX,
                count=len(raw_ids),
            )
        issue_ids: list[str] = []
        seen: set[str] = set()
        for item in raw_ids:
            if not isinstance(item, str) or not item.strip():
                raise errors.invalid_argument("issue_id_invalid")
            issue_id = item.strip()
            if issue_id in seen:
                continue
            seen.add(issue_id)
            issue_ids.append(issue_id)
        raw_include = payload.get("include", "")
        if raw_include is None:
            raw_include = ""
        if not isinstance(raw_include, str):
            raise errors.invalid_argument(
                "invalid_include", param="include", allowed=["fields"]
            )
        include_raw = raw_include.strip().lower()
        if include_raw not in ("", "fields"):
            raise errors.invalid_argument(
                "invalid_include", param="include", allowed=["fields"]
            )
        return _json(
            200,
            reads.resolve_issues(
                conn,
                issue_ids,
                who.uid,
                include_fields=(include_raw == "fields"),
            ),
        )

    def _task_execution(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        task_id: str,
        query: dict[str, list[str]],
        *,
        path: str,
        request_id: str,
    ) -> Response:
        """``GET /v1/tasks/{taskId}/execution`` —— Task 执行读面（0.5.0 · #315B）。

        只读：连接是只读连接，读模型零写 SQL、不调用 ``_expire_claims``；
        过期只做投影。不可见与不存在同 404 ``task_not_found``（不泄露存在性）。
        """
        _reject_unknown(query, ("limit", "before_fence"))
        limit = 20
        limit_raw = _single(query, "limit").strip()
        if limit_raw:
            try:
                limit = int(limit_raw)
            except ValueError as exc:
                raise errors.invalid_argument("invalid_limit", param="limit") from exc
            if limit < 1 or limit > 100:
                raise errors.invalid_argument("invalid_limit", param="limit")
        before_fence: int | None = None
        before_raw = _single(query, "before_fence").strip()
        if before_raw:
            try:
                before_fence = int(before_raw)
            except ValueError as exc:
                raise errors.invalid_argument(
                    "invalid_before_fence", param="before_fence"
                ) from exc
            if before_fence < 0:
                raise errors.invalid_argument(
                    "invalid_before_fence", param="before_fence"
                )
        payload = reads.get_task_execution(
            conn,
            task_id,
            who.uid,
            limit=limit,
            before_fence=before_fence,
            now_ms=self._now(),
        )
        if payload is None:
            self._deny_task_execution(conn, task_id, who, path, request_id)
        return _json(200, payload)

    def _deny_task_execution(
        self,
        conn: sqlite3.Connection,
        task_ref: str,
        who: auth.Authenticated,
        path: str,
        request_id: str,
    ) -> None:
        """Task 读面拒绝：不可见与不存在同码 404 ``task_not_found``。

        任务确实存在但不可见时落一条读拒绝审计（不存在 ⇒ 不记，没有拒绝发生）；
        对外响应体一致，不区分「存在但无权」与「不存在」。
        """
        info = reads.task_execution_access_info(conn, task_ref, who.uid)
        if info is not None and not info.get("visible"):
            audit_sink.record_denial(
                action="read.denied",
                resource_type="task",
                resource_id=str(info.get("task_id") or ""),
                actor_uid=_audit_actor_uid(who),
                project_id=str(info.get("project_id") or ""),
                request_id=request_id,
                code=str(info.get("reason") or "forbidden_project"),
                endpoint=path,
                http_status=404,
                audit_status=403,
                level="project_authorized",
                path=self.config.resolved_audit_path(),
            )
        raise errors.ApiError(code=errors.CODE_TASK_NOT_FOUND, http_status=404)

    def _events(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        query: dict[str, list[str]],
        *,
        ident: str,
        path: str,
        request_id: str,
    ) -> Response:
        _reject_unknown(query, ("after", "limit"))
        ident = reads.resolve_issue_id(conn, ident)
        self._deny_if_story_hidden(conn, ident, who, path, request_id)
        limit = pagination.clamp_limit(_single(query, "limit") or pagination.LIMIT_DEFAULT)
        payload = reads.story_events(conn, ident, after=_single(query, "after") or 0, limit=limit)
        return _json(200, payload)

    def _project_events(
        self,
        conn: sqlite3.Connection,
        query: dict[str, list[str]],
        *,
        project_id: str,
    ) -> Response:
        """``GET /v1/projects/{projectId}/events`` —— 项目级事件流（0.5.0 · #317 4A）。

        权限在调用方按项目读（``issue:read``）校验。只读：读连接、零写 SQL、
        不发事件、不调用 ``_expire_claims``；范围是项目全部 ``project_id`` 事件
        （member / project / issue / task / claim / run 等），按 ``domain_events.id``
        升序。``types`` 是逗号分隔的 action glob 模式（``*`` / ``?``），过滤在 SQL 里。
        """
        _reject_unknown(query, ("after", "limit", "types"))
        payload = reads.project_events(
            conn,
            project_id,
            after=_single(query, "after") or 0,
            limit=_single(query, "limit"),
            types=_single(query, "types"),
        )
        return _json(200, payload)

    def _project_audit_rejections(
        self,
        query: dict[str, list[str]],
        *,
        project_id: str,
    ) -> Response:
        """``GET /v1/projects/{projectId}/audit/rejections`` —— 业务 4xx 拒绝读面（#541）。

        权限在调用方按项目 ``audit:read``（maintainer+）校验。参数全部白名单；未知
        参数 400 ``invalid_argument``。``since`` 缺省 ``now - 7d``；``since > until``
        ⇒ 400。游标 keyset ``(occurred_at_ms DESC, id DESC)``，scope 绑定项目与
        全部过滤条件（换项目 / 换过滤复用游标 ⇒ 400 ``invalid_cursor``）。
        """
        _reject_unknown(
            query,
            (
                "since",
                "until",
                "code",
                "actor_uid",
                "resource_type",
                "resource_id",
                "request_id",
                "cursor",
                "limit",
            ),
        )
        now = self._now()
        since_default = now - audit_sink.REJECTION_READ_SINCE_DAYS * 86_400_000
        since_ms = _query_int(query, "since", since_default, low=0, high=_MAX_EPOCH_MS)
        until_ms: int | None = None
        if _single(query, "until").strip():
            until_ms = _query_int(query, "until", 0, low=0, high=_MAX_EPOCH_MS)
        if until_ms is not None and since_ms > until_ms:
            raise errors.invalid_argument("since_after_until", param="since")
        payload = audit_sink.list_rejections(
            project_id=project_id,
            since_ms=since_ms,
            until_ms=until_ms,
            code=_single(query, "code").strip(),
            actor_uid=_single(query, "actor_uid").strip(),
            resource_type=_single(query, "resource_type").strip(),
            resource_id=_single(query, "resource_id").strip(),
            request_id=_single(query, "request_id").strip(),
            cursor=_single(query, "cursor"),
            limit=pagination.clamp_limit(_single(query, "limit")),
            secret=self.config.cursor_secret,
            path=self.config.resolved_audit_path(),
        )
        return _json(200, payload)

    def _project_subscriptions_route(
        self,
        conn: sqlite3.Connection,
        handler: str,
        params: dict[str, str],
        query: dict[str, list[str]],
    ) -> Response:
        """``GET /v1/projects/{projectId}/subscriptions`` 与详情（0.5.0 · #317 4B）。

        权限在调用方按项目读（``project:read``）校验。只读：只投影策略字段
        （``mode`` / ``state`` / ``epoch`` / ``event_types`` / ``filters``），
        桥的游标与通道目标不在内核库里、也不会出现在响应里。
        """
        _reject_unknown(query, ())
        project_id = params.get("projectId", "")
        if handler == "project_subscriptions":
            return _json(200, reads.list_subscriptions(conn, project_id))
        subscription = reads.get_subscription(
            conn, project_id, params.get("subscriptionId", "")
        )
        if subscription is None:
            raise errors.ApiError(
                code=errors.CODE_SUBSCRIPTION_NOT_FOUND,
                http_status=404,
                details={"reason": "subscription_not_found"},
            )
        return _json(200, subscription)

    def _issue_gate_decisions(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        query: dict[str, list[str]],
        *,
        ident: str,
        gate_key: str,
        path: str,
        request_id: str,
    ) -> Response:
        """``GET /v1/issues/{issueId}/gates/{gateKey}/decisions`` —— 门禁结论历史。

        只追加、倒序；``gateKey ∈ review | qa``（其它 ⇒ 400 invalid_argument）。
        与 Issue 不可见同口径：不可见 ⇒ 404 ``story_not_found``。
        """
        _reject_unknown(query, ("limit",))
        resolved = reads.resolve_issue_id(conn, ident)
        self._deny_if_story_hidden(conn, resolved, who, path, request_id)
        key = str(gate_key or "").strip().lower()
        if key not in ("review", "qa"):
            raise errors.invalid_argument(
                "gateKey 只能是 review / qa", gate_key=gate_key, allowed=["review", "qa"]
            )
        limit = pagination.clamp_limit(_single(query, "limit") or pagination.LIMIT_DEFAULT)
        items = reads.issue_gate_decisions(conn, resolved, key, limit=limit)
        return _json(200, {"issue_id": resolved, "gate_key": key, "items": items})

    # ── 写操作 · Issue 创建 ─────────────────────────────────────────────

    def _create_issue(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/projects/{projectId}/issues`` —— 建工作项（story / bug）。

        默认只建 Issue 本身；可选传 ``parent_issue_id`` 挂父工作项，传 ``phases``
        时在**同一事务**里建好 Phase/Task（一次建好工作项骨架）。返回里带项目级
        编号 ``issue_key``（如 ``PAY-12``）。
        """
        body = dict(request.body or {})
        result = flow_commands.create_issue(
            credential,
            project_id=request.path_params.get("projectId", ""),
            title=_require_text(body, "title"),
            content=_optional_text(body, "content") or "",
            type=_optional_text(body, "type") or "story",
            flow=_optional_text(body, "flow") or "",
            parent_issue_id=_optional_text(body, "parent_issue_id"),
            phases=body.get("phases"),
            verifier_uid=_optional_text(body, "verifier_uid") or "",
            reviewer_uid=_optional_text(body, "reviewer_uid") or "",
            qa_uid=_optional_text(body, "qa_uid") or "",
            business_line_key=_optional_text(body, "business_line_key") or "",
            roles=body.get("roles"),
            custom_fields=body.get("custom_fields"),
            source_type="api",
            source_ref=_optional_text(body, "source_ref") or "",
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(
            request,
            credential,
            result,
            (
                "issue_id",
                "issue_key",
                "story_id",
                "project_id",
                "title",
                "content",
                "type",
                "status",
                "parent_issue_id",
                "flow",
                "flow_status",
                "completion_policy",
                "primary_flow",
                # 0.4.0 · #261：完成确认人 / 门禁判定人槽位
                "verifier_uid",
                "reviewer_uid",
                "qa_uid",
                # 0.4.0 · 卡 8 / #267：业务线分类 + 绑定时刻定义摘要
                "business_line_key",
                "business_line_digest",
                # 0.6.0 · #407 M1c：Issue 创建落库的策略 key + 生效的 Issue 角色
                "workflow_policy_key",
                "roles",
                "phases",
                "tasks",
                # 0.7.1 - #260 M3 - custom field values echoed on create
                "fields",
            ),
        )

    # ── 写操作 · Issue 编辑（#43 + #47）───────────────────────────────────

    def _update_issue(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/issues/{issueId}`` —— 编辑 title / content / type / parent_issue_id（200 / 400 / 403 / 404 / 409）。

        三条传输判据（**先于业务**，顺序即判据）：

        1. body 白名单 ``_ISSUE_UPDATE_BODY_FIELDS``（``title`` / ``content`` / ``type`` /
           ``parent_issue_id`` / ``reason`` + 责任槽位 + 业务线）：其余字段 ⇒ 400
           ``invalid_argument``（``details.reason=unknown_body_field``）——
           不新增错误码，客户端按 ``details`` 分支。
        2. 白名单字段**显式 `null`** ⇒ 400（``details.reason=null_not_allowed``）。
           `null` 不表示清空：字段缺省才是「不改」。清空 content / business_line_key /
           parent_issue_id 用空串（明确定义的动作）。
        3. ``Idempotency-Key`` 与 ``If-Match`` **两个头都必填**（契约 ``required: true``）：
           编辑是「读一版、改一版」的动作，没有版本前提就只能靠覆盖。缺失 / 形状不合
           一律 400，**不**退化成「不校验版本」。

        权限：**创建者本人**（``issues.user_id == 调用者``）或项目角色 ≥ developer
        （``issue:update``）—— reporter 能改自己创建的单，改别人的仍需 developer。
        非成员 / 不存在 / 已软删 ⇒ 404 ``story_not_found``，成员但角色不足 ⇒ 403
        ``forbidden_role``。同值 ⇒ 200 ``changed=false``（不涨 revision、不写事件）；
        stale ``If-Match`` ⇒ 409 ``version_conflict``。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - set(_ISSUE_UPDATE_BODY_FIELDS))
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        for name in _ISSUE_UPDATE_BODY_FIELDS:
            if name in body and body[name] is None:
                raise errors.invalid_argument("null_not_allowed", field=name)
        if not request.idempotency_key:
            raise errors.invalid_argument("idempotency_key_required", header="Idempotency-Key")
        if not request.if_match:
            raise errors.invalid_argument("if_match_required", header="If-Match")
        if request.expected_revision is None:
            # 头在、形状不合约（如 ``rev=abc``）：不当作 rev=0 —— 那会把「没看懂」变成
            # 「你过期了」，客户端会去重读而不是改请求。
            raise errors.invalid_argument("if_match_invalid", header="If-Match")

        result = flow_commands.update_issue(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            title=_optional_text(body, "title") if "title" in body else None,
            content=_optional_text(body, "content") if "content" in body else None,
            type=_optional_text(body, "type") if "type" in body else None,
            parent_issue_id=(
                _optional_text(body, "parent_issue_id") if "parent_issue_id" in body else None
            ),
            verifier_uid=_optional_text(body, "verifier_uid") if "verifier_uid" in body else None,
            reviewer_uid=_optional_text(body, "reviewer_uid") if "reviewer_uid" in body else None,
            qa_uid=_optional_text(body, "qa_uid") if "qa_uid" in body else None,
            business_line_key=(
                _optional_text(body, "business_line_key") if "business_line_key" in body else None
            ),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            # 失败走统一映射 + 写侧拒绝审计（story_not_found / forbidden_role 都进账）
            return self._command_result(request, credential, result, ())
        data = dict(result.data)
        payload = {name: data[name] for name in _ISSUE_UPDATE_FIELDS if name in data}
        revision = int(data.get("revision") or 0)
        return _json(200, payload, headers={"ETag": f'"rev={revision}"'})

    # ── 写操作（批次 B：claims 三件）──────────────────────────────────────

    def _claim_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/claims`` —— 原子领取（201 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.claim(
            credential,
            task_id=request.path_params.get("taskId", ""),
            lease_seconds=_lease_seconds(body),
            device_label=_optional_text(body, "device_label"),
            # 不传 If-Match ⇒ 不校验版本（``None``），不能默认当 rev=0
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _CLAIM_FIELDS)

    def _release_claim(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``DELETE /v1/claims/{claimId}`` —— 释放 / 撤回（200 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.release_claim(
            credential,
            claim_id=request.path_params.get("claimId", ""),
            reason=_release_reason(body),
            # 契约的 release body 只声明了 reason/note；``fence`` 是本批加的**可选**
            # 栅栏（不传就不校验），用来让「不是本次领取」的释放拿到 409。
            fence=_optional_int(body, "fence"),
            note=_optional_text(body, "note"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _CLAIM_RELEASE_FIELDS)

    def _start_run(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/claims/{claimId}/runs`` —— 登记一次执行（201 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.start_run(
            credential,
            claim_id=request.path_params.get("claimId", ""),
            fence=_require_int(body, "fence"),
            branch=_require_text(body, "branch"),
            device_label=_optional_text(body, "device_label"),
            # 执行侧自报的工作区标识（可缺省）：平台不分配、不校验，只落账
            workspace_id=_optional_text(body, "workspace_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _RUN_FIELDS)

    # ── 写操作（批次 C：run 生命周期四件）────────────────────────────────

    def _run_heartbeat(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/runs/{runId}/heartbeat`` —— 报活 + 续租（200 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.heartbeat(
            credential,
            run_id=request.path_params.get("runId", ""),
            fence=_require_int(body, "fence"),
            # 只落审计（事件里的 client_skew_ms），不参与任何判定
            client_time_ms=_optional_int(body, "client_time_ms"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _HEARTBEAT_FIELDS)

    def _run_block(self, request: WriteRequest, credential: flow_subjects.Credential) -> Response:
        """``POST /v1/runs/{runId}/block`` —— 报告阻塞（200 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.block_run(
            credential,
            run_id=request.path_params.get("runId", ""),
            fence=_require_int(body, "fence"),
            reason=_require_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _RUN_FIELDS)

    def _run_stop_request(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/runs/{runId}/stop-request`` —— 只置位 + 通知，**不改状态**。"""
        result = flow_commands.request_stop(
            credential,
            run_id=request.path_params.get("runId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _STOP_REQUEST_FIELDS)

    def _run_stop_confirm(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/runs/{runId}/stop-confirm`` —— 执行者回报已停（200 / 409）。

        0.5.0（#314 / #315）扩展：body 可选 ``outcome`` / ``summary`` / ``error_code``
        （只有 ``fence`` 必填）。类型错在这里 400（命令层还有第二道校验——两个入口）。
        """
        body = dict(request.body or {})
        result = flow_commands.confirm_stop(
            credential,
            run_id=request.path_params.get("runId", ""),
            fence=_require_int(body, "fence"),
            outcome=_optional_text(body, "outcome"),
            summary=_optional_text(body, "summary"),
            error_code=_optional_text(body, "error_code"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _RUN_FIELDS)

    # ── 写操作（批次 D：交付 / 建验收 / 落结论）──────────────────────────

    def _submit_delivery(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/deliveries`` —— 不可变交付（201 / 404 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.submit_delivery(
            credential,
            task_id=request.path_params.get("taskId", ""),
            fence=_require_int(body, "fence"),
            artifacts=_require_artifacts(body),
            env=_optional_object(body, "env"),
            commands=_optional_objects(body, "commands"),
            note=_optional_text(body, "note"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _DELIVERY_FIELDS)

    def _create_acceptance(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/deliveries/{deliveryId}/acceptances`` —— 建 open 验收（201 / 403 / 404 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.create_acceptance(
            credential,
            delivery_id=request.path_params.get("deliveryId", ""),
            assignee_uid=_require_text(body, "assignee_uid"),
            criteria_version=_require_text(body, "criteria_version"),
            evidence=_optional_object(body, "evidence"),
            note=_optional_text(body, "note"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _ACCEPTANCE_FIELDS)

    def _record_verdict(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/acceptances/{acceptanceId}/verdict`` —— 落结论（200 / 403 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.record_verdict(
            credential,
            acceptance_id=request.path_params.get("acceptanceId", ""),
            verdict=_require_verdict(body),
            note=_optional_text(body, "note"),
            evidence=_optional_object(body, "evidence"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _VERDICT_FIELDS)

    def _record_gate_decision(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/flow-bindings/{bindingId}/gates/{gateKey}/decisions``.

        联调 Gate 结论（201 / 400 / 403 / 404 / 409）：``rework`` 必须带返工目标，
        非 Integrator ⇒ ``not_integrator``。
        """
        body = dict(request.body or {})
        result = flow_commands.record_gate_decision(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            binding_id=_path_int(request.path_params, "bindingId"),
            gate_key=request.path_params.get("gateKey", ""),
            decision=_required_decision(body),
            gate_kind=_optional_text(body, "gate_kind"),
            phase_id=_optional_text(body, "phase_id"),
            reason=_optional_text(body, "reason"),
            evidence=_optional_object(body, "evidence"),
            rework_targets=_optional_strings(body, "rework_targets"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _GATE_FIELDS)

    # ── 写操作 · Flow 绑定（固定版本；换绑 = 新行 + 旧行 superseded）────────
    def _bind_flow(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/flow-bindings`` —— 绑定主 / 子 Flow（201）。

        版本由服务端在绑定时刻固定；``supersede_binding_id`` 是同一事务内的换绑。
        """
        body = dict(request.body or {})
        result = flow_commands.bind_flow(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            flow=_require_text(body, "flow"),
            binding_role=_optional_text(body, "binding_role") or "primary",
            scope_kind=_optional_text(body, "scope_kind"),
            scope_id=_optional_text(body, "scope_id"),
            flow_version=_optional_text(body, "flow_version"),
            flow_digest=_optional_text(body, "flow_digest"),
            reason=_optional_text(body, "reason"),
            supersede_binding_id=_optional_int(body, "supersede_binding_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _BINDING_FIELDS)

    def _supersede_binding(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../flow-bindings/{bindingId}/supersede`` —— 停用绑定（200）。"""
        body = dict(request.body or {})
        result = flow_commands.supersede_binding(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            binding_id=_path_int(request.path_params, "bindingId"),
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _BINDING_FIELDS)

    # ── 写操作 · 生命周期迁移（start / resolve / confirm / reopen）──────────────────
    def _transition_issue(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/transitions/{actionKey}`` —— 按词表迁移（200）。

        未知 actionKey ⇒ 400；状态不允许 ⇒ 409 ``invalid_transition``。
        """
        body = dict(request.body or {})
        result = flow_commands.transition_issue(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            action=request.path_params.get("actionKey", ""),
            reason=_optional_text(body, "reason"),
            evidence=_optional_evidence(body, "evidence"),
            verifier_uid=_optional_text(body, "verifier_uid"),
            decision=_optional_text(body, "decision"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _TRANSITION_FIELDS)

    # ── 写操作 · 管理员状态纠错（0.7.0 · #434 M5）─────────────────────────
    def _correct_issue_status(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/status-corrections`` —— 状态纠错（200）。"""
        body = dict(request.body or {})
        expected_revision = _optional_expected_revision(request, body)
        result = flow_commands.correct_issue_status(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            target_status=_optional_text(body, "target_status"),
            reason=_optional_text(body, "reason"),
            evidence=_optional_evidence(body, "evidence"),
            expected_revision=expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _STATUS_CORRECTION_FIELDS)

    # ── 写操作 · Issue 级 Review / QA 门禁判定（054 · 0.4.0）──────────────
    def _issue_review(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/review`` —— Review 门禁判定（200）。"""
        result = self._issue_gate_result(request, credential, gate_key="review")
        return self._command_result(request, credential, result, _ISSUE_GATE_FIELDS)

    def _issue_qa(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/qa`` —— QA 门禁判定（200）。"""
        result = self._issue_gate_result(request, credential, gate_key="qa")
        return self._command_result(request, credential, result, _ISSUE_GATE_FIELDS)

    def _issue_gate_result(
        self,
        request: WriteRequest,
        credential: flow_subjects.Credential,
        *,
        gate_key: str,
    ) -> flow_commands.CommandResult:
        """Issue 级门禁判定：``decision`` ∈ ``pass`` / ``rework``（body 必填）。

        ``pass`` ⇒ ``reviewed``（review）/ ``accepted``（qa）；``rework`` 必须带
        ``reason`` ⇒ 落点 ``in_progress``。判定人 = ``issues.reviewer_uid`` /
        ``issues.qa_uid``，越权 ``not_reviewer`` / ``not_qa``，自评
        ``self_review`` / ``self_qa``（均由生命周期服务判）。
        """
        body = dict(request.body or {})
        return flow_commands.gate_decision(
            credential,
            story_id=request.path_params.get("issueId", ""),
            gate_key=gate_key,
            decision=_optional_text(body, "decision") or "pass",
            reason=_optional_text(body, "reason"),
            evidence=_optional_evidence(body, "evidence"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )

    # ── 写操作 · done Issue 事后门禁 verdict 补记（0.8.3 · #434 M1）───────────
    def _issue_gate_late_verdict(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts`` —— late verdict（200）。

        body 白名单：``decision`` / ``reason`` / ``evidence`` / ``expected_revision``；
        未知字段 ⇒ 400 ``unknown_body_field``（不静默忽略）。
        """
        body = dict(request.body or {})
        allowed = flow_commands.LATE_GATE_VERDICT_BODY_FIELDS
        unknown = sorted(str(key) for key in body if str(key) not in allowed)
        if unknown:
            raise errors.invalid_argument(
                "unknown_body_field", field=unknown[0], allowed=list(allowed)
            )
        expected_revision = _optional_expected_revision(request, body)
        result = flow_commands.record_late_gate_verdict(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            gate_key=request.path_params.get("gateKey", ""),
            decision=_optional_text(body, "decision"),
            reason=_optional_text(body, "reason"),
            evidence=_optional_evidence(body, "evidence"),
            expected_revision=expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _GATE_LATE_VERDICT_FIELDS)

    # ── 写操作 · Issue 负责人（需求 / 缺陷指派）──────────────────────────────
    def _assign_issue(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/assign`` —— 指派 / 撤销负责人（200）。

        ``assignee_uid`` 空串 = 撤销指派（明确定义的动作，不是缺字段）。
        """
        body = dict(request.body or {})
        result = flow_commands.assign_issue(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            assignee_uid=_required_text_allow_empty(body, "assignee_uid"),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _ASSIGN_FIELDS)

    # ── 写操作（批次 E：改派 —— 撤权后的继承入口）──────────────────────────
    def _reassign_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/reassign`` —— 换人 + 交出继承基点（200 / 400 / 403 / 404 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.reassign(
            credential,
            task_id=request.path_params.get("taskId", ""),
            to_uid=_required_text_allow_empty(body, "to_uid"),
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _REASSIGN_FIELDS)

    def _decline_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/decline`` —— 被派人拒绝（200 / 403 / 404 / 409）。"""
        body = dict(request.body or {})
        result = flow_commands.decline(
            credential,
            task_id=request.path_params.get("taskId", ""),
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _DECLINE_FIELDS)

    # ── 写操作 · Task 生命周期（053 · 0.4.0 · #284）─────────────────────────

    def _append_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/issues/{issueId}/tasks`` —— 给非终态 Issue 追加 Task（201 / 400 / 403 / 404 / 409）。

        body 白名单：``title``（必填）/ ``phase``（可选，缺省用 / 建默认 ``Execution``
        阶段）/ ``assignee`` / ``role_key``（0.6.0 · #407 M2：Task 角色；缺省走 Issue 主
        Flow 模板声明 / ``handler``）/ ``depends_on`` / ``idempotency_key``（请求头另有）.
        ``done`` / ``closed`` / ``archived`` ⇒ 409 ``issue_terminal``（提示新建 Issue
        并引用原 Issue）；``resolved`` / ``reviewed`` / ``accepted`` ⇒ 同事务自动
        reopen 到 ``reopen``。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - set(flow_commands.APPEND_TASK_BODY_FIELDS))
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        raw_deps = body.get("depends_on")
        if raw_deps is None or isinstance(raw_deps, str):
            deps: list[str] | str | None = raw_deps
        elif isinstance(raw_deps, list) and all(isinstance(item, str) for item in raw_deps):
            deps = raw_deps
        else:
            raise errors.invalid_argument("depends_on_must_be_string_or_array", field="depends_on")
        result = flow_commands.append_task(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            title=str(body.get("title") or ""),
            phase=str(body.get("phase") or ""),
            assignee=str(body.get("assignee") or ""),
            role_key=str(body.get("role_key") or ""),
            depends_on=deps,
            custom_fields=body.get("custom_fields"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _APPENDED_TASK_FIELDS)

    def _cancel_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/cancel`` —— 取消 Task（200 / 400 / 403 / 404 / 409）。

        需求不要了 / 范围移除；**终态**；``reason`` 必填（缺 ⇒ 400 ``reason_required``）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - set(flow_commands.TASK_STOP_BODY_FIELDS))
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.cancel_task(
            credential,
            task_id=request.path_params.get("taskId", ""),
            reason=str(body.get("reason") or ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _TASK_STOP_FIELDS)

    def _refuse_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/refuse`` —— 拒绝做这个 Task（200 / 400 / 403 / 404 / 409）。

        与架构设计冲突 / 拒绝做；**终态**；``reason`` 必填、``evidence`` 可选；**不算完成**
        （阻塞 Issue resolve，``tasks_refused``）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - set(flow_commands.TASK_STOP_BODY_FIELDS))
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.refuse_task(
            credential,
            task_id=request.path_params.get("taskId", ""),
            reason=str(body.get("reason") or ""),
            evidence=_optional_evidence(body, "evidence"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _TASK_STOP_FIELDS)

    # ── 0.6.0 · #411 · 跨 Issue 移动 Task ───────────────────────────────

    def _move_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/move`` —— 同项目跨 Issue 移动 Task。

        200 / 400 / 403 / 404 / 409。传输层判据（**先于业务**）：

        1. body 白名单 ``{issue_id, phase_id, reason, drop_dependencies}``：未知字段 ⇒ 400
           ``invalid_argument``（``details.reason=unknown_body_field``）。
        2. 白名单字段显式 ``null`` ⇒ 400 ``null_not_allowed``（``null`` 不表示「不改」）。
        3. ``Idempotency-Key`` 必填（缺 ⇒ 400 ``idempotency_key_required``）。
        4. ``If-Match`` **可选**（不传 = 按当前 revision 走；传了形状不合由通用解析报
           400 ``if_match_invalid``；stale ⇒ 409 ``version_conflict``）。

        权限 / 目标 Issue 状态 / 目标 Phase / 活跃 claim / 交付记录 / 跨 Issue 依赖的
        判据全在 :func:`shepherd.flow.commands.move_task`。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - set(flow_commands.MOVE_TASK_BODY_FIELDS))
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        for name in ("issue_id", "phase_id", "reason"):
            if name in body and body[name] is None:
                raise errors.invalid_argument("null_not_allowed", field=name)
        if not request.idempotency_key:
            raise errors.invalid_argument(
                "idempotency_key_required", header="Idempotency-Key"
            )
        if request.if_match and request.expected_revision is None:
            raise errors.invalid_argument("if_match_invalid", header="If-Match")
        reason_text = _optional_text(body, "reason")
        if len(reason_text.strip()) > flow_commands.TASK_MOVE_REASON_MAX:
            raise errors.invalid_argument(
                "reason_too_long",
                field="reason",
                max_length=flow_commands.TASK_MOVE_REASON_MAX,
            )
        result = flow_commands.move_task(
            credential,
            task_id=request.path_params.get("taskId", ""),
            issue_id=_optional_text(body, "issue_id"),
            phase_id=_optional_text(body, "phase_id"),
            reason=reason_text,
            drop_dependencies=_optional_bool(body, "drop_dependencies"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _TASK_MOVE_FIELDS)

    # ── 0.6.0 · #326 · task_key 受审计改号 ────────────────────────────────

    def _rekey_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/task-key`` —— 受审计改号（200 / 400 / 403 / 404 / 409）。

        传输层判据（**先于业务**）：

        1. body 白名单 ``{task_key, reason}``：未知字段 ⇒ 400 ``invalid_argument``
           （``unknown_body_field``）。
        2. ``task_key`` / ``reason`` 显式 ``null`` ⇒ 400 ``null_not_allowed``；
           缺 ``task_key`` ⇒ 400 ``task_key_required``；缺 ``reason`` ⇒ 400
           ``reason_required``。
        3. ``Idempotency-Key`` 必填；``If-Match`` 必填（改的是外部寻址键，乐观锁不省）。
        4. ``reason`` 超长 ⇒ 400 ``reason_too_long``。

        「新 key 格式 / 唯一性（含遗留 ``project_id=''`` 命名空间）/ 同值 no-op /
        权限（``task:reassign`` = maintainer）」全在
        :func:`shepherd.flow.commands.rekey_task`。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - set(flow_commands.REKEY_TASK_BODY_FIELDS))
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        for name in flow_commands.REKEY_TASK_BODY_FIELDS:
            if name in body and body[name] is None:
                raise errors.invalid_argument("null_not_allowed", field=name)
        if "task_key" not in body:
            raise errors.invalid_argument("task_key_required", field="task_key")
        if "reason" not in body:
            raise errors.invalid_argument("reason_required", field="reason")
        if not request.idempotency_key:
            raise errors.invalid_argument("idempotency_key_required", header="Idempotency-Key")
        if not request.if_match:
            raise errors.invalid_argument("if_match_required", header="If-Match")
        if request.expected_revision is None:
            raise errors.invalid_argument("if_match_invalid", header="If-Match")
        reason_text = _optional_text(body, "reason")
        if len(reason_text.strip()) > flow_commands.TASK_REKEY_REASON_MAX:
            raise errors.invalid_argument(
                "reason_too_long",
                field="reason",
                max_length=flow_commands.TASK_REKEY_REASON_MAX,
            )
        result = flow_commands.rekey_task(
            credential,
            task_id=request.path_params.get("taskId", ""),
            task_key=_optional_text(body, "task_key"),
            reason=reason_text,
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _TASK_REKEY_FIELDS)

    # ── 0.5.3 · #401 · Task / Phase 标题编辑 ──────────────────────────────

    def _update_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/tasks/{taskId}`` —— 改 Task 的 ``title``（200 / 400 / 403 / 404 / 409）。

        三条传输判据（**先于业务**，顺序即判据）：

        1. body 白名单 ``{title}``：未知字段 ⇒ 400 ``invalid_argument``
           （``details.reason=unknown_body_field``）—— ``status`` / ``assignee`` /
           ``task_key`` 都不在这里改。
        2. ``title`` **必须出现**且不是 ``null``：缺省 ⇒ 400 ``title_required``，
           显式 ``null`` ⇒ 400 ``null_not_allowed``（``null`` 不表示「不改」）。
        3. ``Idempotency-Key`` 必填（写操作通用口径：缺 ⇒ 400
           ``idempotency_key_required``）—— 重放同 key 拿原回执，不重复写事件。
        4. ``If-Match`` **必填**（乐观锁；与 ``PATCH /v1/issues/{issueId}`` 同契约）：
           缺 / 形状不合 ⇒ 400 ``if_match_required`` / ``if_match_invalid``。

        权限 / 版本 / 同值 no-op / 404 / 409 的判据全在
        :func:`shepherd.flow.commands.update_task_title`。
        """
        title = self._title_patch_request(request)
        result = flow_commands.update_task_title(
            credential,
            task_id=request.path_params.get("taskId", ""),
            title=title,
            expected_revision=request.expected_revision,
            source="api",
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            return self._command_result(request, credential, result, ())
        return self._title_update_response(result, _TASK_TITLE_FIELDS)

    def _update_phase(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/phases/{phaseId}`` —— 改 Phase 的 ``title``（200 / 400 / 403 / 404 / 409）。

        与 ``PATCH /v1/tasks/{taskId}`` **同一个传输口径**（白名单只认 ``title``、
        ``Idempotency-Key`` 与 ``If-Match`` 都必填）；权限是 Issue 内容编辑同域
        （``issue:update``，含创建者本人并集），判据在
        :func:`shepherd.flow.commands.update_phase_title`。
        """
        title = self._title_patch_request(request)
        result = flow_commands.update_phase_title(
            credential,
            phase_id=request.path_params.get("phaseId", ""),
            title=title,
            expected_revision=request.expected_revision,
            source="api",
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            return self._command_result(request, credential, result, ())
        return self._title_update_response(result, _PHASE_TITLE_FIELDS)

    def _title_patch_request(self, request: WriteRequest) -> str:
        """标题 PATCH 的传输层判据（Task / Phase 共用，顺序即契约）——返回待写入的 ``title``。

        1. body 白名单 ``{title}``：未知字段 ⇒ 400 ``invalid_argument``（``unknown_body_field``）。
        2. ``title`` 必须出现且非 ``null``：缺 ⇒ 400 ``title_required``；
           显式 ``null`` ⇒ 400 ``null_not_allowed``。
        3. ``Idempotency-Key`` 必填（缺 ⇒ 400 ``idempotency_key_required``）。
        4. ``If-Match`` 必填（缺 ⇒ 400 ``if_match_required``；形状不合 ⇒ 400 ``if_match_invalid``）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - set(flow_commands.TITLE_UPDATE_BODY_FIELDS))
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if "title" in body and body["title"] is None:
            raise errors.invalid_argument("null_not_allowed", field="title")
        if "title" not in body:
            raise errors.invalid_argument("title_required", field="title")
        if not request.idempotency_key:
            raise errors.invalid_argument("idempotency_key_required", header="Idempotency-Key")
        if not request.if_match:
            raise errors.invalid_argument("if_match_required", header="If-Match")
        if request.expected_revision is None:
            # 头在、形状不合约（如 ``rev=abc``）：不当作 rev=0（同 update_issue）
            raise errors.invalid_argument("if_match_invalid", header="If-Match")
        return _optional_text(body, "title")

    def _title_update_response(
        self,
        result: flow_commands.CommandResult,
        fields: tuple[str, ...],
    ) -> Response:
        """标题编辑的成功响应：投影字段 + ``ETag: "rev=N"``（与 ``_update_issue`` 同形）。

        ``result.ok`` 为假的分支由调用方（``_update_task`` / ``_update_phase``）自己走
        ``self._command_result``——记账点必须在 handler 源码里显式出现（见
        ``tests/test_api_write_denial_audit.py`` 的结构性不变量）。
        """
        data = dict(result.data)
        payload = {name: data[name] for name in fields if name in data}
        revision = int(data.get("revision") or 0)
        return _json(200, payload, headers={"ETag": f'"rev={revision}"'})

    def _complete_task(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/tasks/{taskId}/complete`` —— Task 自完成（200 / 400 / 403 / 404 / 409）。

        0.4.5 · #362：assignee 自测通过后直接标记 Task 完成（或被维护者授权）。

        - body 可选、只认 ``summary``（未知字段 400；``summary`` ≤ 200 字符）；
        - ``Idempotency-Key`` 必填；``If-Match`` 可选，给了就校验 revision
          （形状不合 ⇒ 400 ``if_match_invalid``），且**先于** ``resolved`` 幂等读回：
          Task 已 ``resolved`` 但带过期 ``If-Match`` 仍返回 409 ``version_conflict``；
        - 权限 / 状态机 / 事件与 ``record_task_resolved`` 的复用全在命令层
          （:func:`shepherd.flow.commands.complete_task`）：403 ``forbidden_role`` /
          404 ``task_not_found`` / 409 ``task_terminal`` / 409 ``version_conflict``；
        - 已 resolved 再调 ⇒ 200 ``changed=false``（不重复事件、不 bump revision）；
        - Task 无独立验收层：``complete`` 只表示执行完成，不替代 Issue 级
          Review / QA 与 ``resolved -> done`` 完成确认。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - {"summary"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if not request.idempotency_key:
            raise errors.invalid_argument("idempotency_key_required", header="Idempotency-Key")
        if request.if_match and request.expected_revision is None:
            raise errors.invalid_argument("if_match_invalid", header="If-Match")
        summary = _optional_text(body, "summary")
        if len(summary) > flow_commands.TASK_COMPLETE_SUMMARY_MAX:
            raise errors.invalid_argument(
                "summary_too_long",
                field="summary",
                max_length=flow_commands.TASK_COMPLETE_SUMMARY_MAX,
            )
        result = flow_commands.complete_task(
            credential,
            task_id=request.path_params.get("taskId", ""),
            summary=summary,
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, _COMPLETE_TASK_FIELDS)

    # ── 写操作 · 归属（#28 P2a：申请 / 确认 / 拒绝）───────────────────────────
    #
    # 数据层复用 ``identity_ownership.OwnershipStore``（唯一写入口），本层只做
    # 「认证 → 参数 → 领域调用 → 投影」。三个 handler 各自的纪律：
    #
    # - 身份一律来自 bearer 凭据（``credential``）；请求体不参与身份判定。
    # - 申请：``kind=agent`` 且路径 uid == 凭据 uid（**这两条不因关归属级而放宽**）。
    # - 确认 / 拒绝：``kind=human``；「是不是 target owner」交给领域层判，API 只映射。
    # - claim token 只在申请的 202 里出现一次；本层不打日志、不落任何存储。

    def _request_ownership(self, request: WriteRequest, who: auth.Authenticated) -> Response:
        """``POST /v1/agents/{agentUid}/ownership-requests`` —— agent 申请被某人认领。

        202 ``{request_id, expires_at, claim_token}``；同一 ``Idempotency-Key`` 重放
        ⇒ 同 request_id 且 ``claim_token=""``（库里只有哈希，重发不出来）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - _OWNERSHIP_REQUEST_BODY_FIELDS)
        if extra:
            # ``approved_by`` / ``owner_uid`` 之类客户端身份字段也走这里：出现即拒，
            # 不做「顺手也接受」—— 那等于把身份判定挪到请求体里。
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if who.kind != "agent":
            raise _forbidden("kind_not_agent")
        agent_uid = request.path_params.get("agentUid", "")
        if who.uid != agent_uid:
            raise _forbidden("agent_uid_mismatch")
        target = _require_text(body, "target_owner_uid")
        key = request.idempotency_key
        if not key:
            raise errors.ApiError(
                code=errors.CODE_IDEMPOTENCY_KEY_REQUIRED,
                http_status=400,
                details={"reason": "idempotency_key_required"},
            )
        # 目标必须是「活着的人类」：不是人类 / 查不到 / 已停用一律不进领域层
        # （领域层只判「自己认领自己」，它没有身份账本的读者视角）。
        self._require_active_human(target)
        with ownership.OwnershipStore() as store:
            request_id, token = _ownership_call(
                store.request_binding, agent_uid, target, idempotency_key=key
            )
            row = store.get_request(request_id)
        return _json(
            202,
            {
                "request_id": request_id,
                "expires_at": row.expires_at if row is not None else "",
                "claim_token": token,
            },
        )

    def _confirm_ownership(self, request: WriteRequest, who: auth.Authenticated) -> Response:
        """``POST /v1/agent-ownership/requests/{requestId}/confirm`` —— 目标 owner 本人确认。

        200 返回确认后的绑定 + 授权集合（默认 self 七项 ∪ ``initial_grants``）。
        """
        if who.kind != "human":
            raise _forbidden("kind_not_human")
        body = dict(request.body or {})
        extra = sorted(set(body) - _CONFIRM_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        grants = body.get("initial_grants")
        if grants is not None and (
            not isinstance(grants, list) or not all(isinstance(item, str) for item in grants)
        ):
            raise errors.invalid_argument("initial_grants_not_string_list", field="initial_grants")
        request_id = request.path_params.get("requestId", "")
        with ownership.OwnershipStore() as store:
            if grants:
                # 🔴 #51 P5b：``initial_grants`` 曾经是一条**绕过 owner 天花板**的路径
                # （确认时想授什么就授什么）。现在越出默认基线的部分要先过同一套检查。
                #
                # 顺序：**先**按清单归一化（未知作用域 / 永不授予 / 维度不符 ⇒ 400，
                # 与领域层同一套码），**再**判天花板（403 ``grant_exceeds_owner``）。
                # 只在「请求确实是 pending 且调用方就是目标 owner」时提前判 —— 其余
                # 情形（不存在 / 终态 / 过期 / 换个人）交给领域层，它们的判据更具体
                # （404 / 409 / 410 / 403 not_target_owner），不该被一条 403 盖住。
                _ownership_call(ownership.normalize_grants, grants)
                row = _ownership_call(store.get_request, request_id)
                if (
                    row is not None
                    and row.status == "pending"
                    and row.target_owner_uid == who.uid
                ):
                    self._require_grant_ceiling(who.uid, row.agent_uid, grants)
            binding = _ownership_call(
                store.confirm, request_id, who.uid, initial_grants=grants
            )
            rows = store.list_grants(binding.agent_uid)
        return _json(200, _binding_payload(binding, rows))

    def _reject_ownership(self, request: WriteRequest, who: auth.Authenticated) -> Response:
        """``POST /v1/agent-ownership/requests/{requestId}/reject`` —— 目标 owner 本人拒绝。

        200 返回请求现状（``status=rejected``）；重复拒绝幂等（领域层原样返回）。
        """
        if who.kind != "human":
            raise _forbidden("kind_not_human")
        body = dict(request.body or {})
        if body:
            raise errors.invalid_argument("unknown_body_field", field=sorted(body)[0])
        request_id = request.path_params.get("requestId", "")
        with ownership.OwnershipStore() as store:
            row = _ownership_call(store.reject, request_id, who.uid)
        return _json(
            200,
            _request_payload(row, display_name=ownership.display_name_of(row.agent_uid)),
        )

    # ── 读操作 · 归属（#28 P2a）─────────────────────────────────────────────

    def _authenticate_agent_ownership(
        self,
        conn: sqlite3.Connection | None,
        headers: Mapping[str, str] | None,
        *,
        check_ownership: bool = True,
        audiences: tuple[str, ...] | None = None,
    ) -> auth.Authenticated:
        """归属端点的认证：**完整体检**，唯一差别是 ``agent_not_bound`` 对外 404。

        gate 一条都不放宽（凭据 / 账号 / 归属三级全判）；变的只是「没绑定」这个结论
        的对外状态码 —— 读写一条不存在的绑定，404 比 403 准确。P1b 在**别的动作**
        上的 403 口径不受影响（那一条走 ``from_subject_code``，没动）。
        """
        try:
            return self._authenticate(
                conn,
                headers,
                check_ownership=check_ownership,
                audiences=audiences,
            )
        except errors.ApiError as exc:
            if exc.code != errors.CODE_AGENT_NOT_BOUND:
                raise
            raise _agent_not_bound() from None

    def _agent_ownership_view(self, who: auth.Authenticated, agent_uid: str) -> Response:
        """``GET /v1/agents/{agentUid}/ownership`` —— agent 本人或当前 owner 可读。

        身份资格先判、绑定后读：agent 拿别人的 uid 一律 403 ``agent_uid_mismatch``，
        不能因为「对方有没有绑定」退回 404 —— 否则路径 uid 的判据会被绑定存在性
        改写，也顺手把「这个 uid 有没有绑定」变成一条探测面。
        """
        if who.kind == "agent":
            if who.uid != agent_uid:
                raise _forbidden("agent_uid_mismatch")
        elif who.kind != "human":
            raise _forbidden("kind_not_allowed")
        with ownership.OwnershipStore() as store:
            binding = store.get_binding(agent_uid)
            grants = store.list_grants(agent_uid) if binding is not None else []
        if binding is None:
            raise _agent_not_bound()
        if who.kind == "human" and binding.owner_uid != who.uid:
            raise errors.ApiError(
                code=errors.CODE_NOT_OWNER,
                http_status=403,
                details={"reason": "not_owner"},
            )
        return _json(200, _binding_payload(binding, grants))

    def _ownership_request_view(self, who: auth.Authenticated, request_id: str) -> Response:
        """``GET /v1/agent-ownership/requests/{requestId}`` —— 发起 agent 或目标 owner 可读。

        🔴 响应里**没有** ``token_hash``：请求体只回状态与时间，凭据材料不进任何读出。
        """
        with ownership.OwnershipStore() as store:
            row = store.get_request(request_id)
        if row is None:
            raise _request_not_found()
        if who.kind == "agent":
            if who.uid != row.agent_uid:
                raise _not_target_owner()
        elif who.kind == "human":
            if who.uid != row.target_owner_uid:
                raise _not_target_owner()
        else:
            raise _forbidden("kind_not_allowed")
        return _json(
            200,
            _request_payload(row, display_name=ownership.display_name_of(row.agent_uid)),
        )

    # ── 写操作 · 撤销归属（#28 P2b）─────────────────────────────────────────

    def _revoke_ownership(self, request: WriteRequest, who: auth.Authenticated) -> Response:
        """``DELETE /v1/agents/{agentUid}/ownership`` —— 当前 owner 本人撤销绑定。

        判据顺序照契约（先身份资格、再资源是否存在、最后归属），三条各自独立：

        1. ``kind != human`` ⇒ 403 ``kind_not_human``。**HTTP 不开放 admin 撤销**：
           API 目前没有 admin 凭据种类，管理员撤销继续走 CLI
           （``shepherd ownership revoke --admin``）—— 不为一个端点凭空造一种身份。
        2. 路径 agent 没有绑定 ⇒ 404 ``agent_not_bound``（资源不存在，不是「无权」）。
        3. 绑定在、但不是本人在撤 ⇒ 403 ``not_owner``。这一步必须**先于**领域层调用：
           ``OwnershipStore.revoke`` 对 ``status=revoked`` 是「原样返回」，先调它等于
           让任何第三方 human 都能从 200 里读出别人的绑定状态。
        4. 成功 200 + ``OwnershipBinding``（``status=revoked``、``revision`` 已递增）；
           重复撤销仍 200、``revision`` 不变（领域层不写第二条 revoke 事件）。
        """
        if who.kind != "human":
            raise _forbidden("kind_not_human")
        body = dict(request.body or {})
        extra = sorted(set(body) - _REVOKE_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        reason = body.get("reason", "")
        if not isinstance(reason, str):
            # 空串合法（「不给理由」与「理由为空」是同一件事），但类型不对就是形状错。
            raise errors.invalid_argument("reason_not_string", field="reason")
        agent_uid = request.path_params.get("agentUid", "")
        with ownership.OwnershipStore() as store:
            current = _ownership_call(store.get_binding, agent_uid)
            if current is None:
                raise _agent_not_bound()
            if current.owner_uid != who.uid:
                raise errors.ApiError(
                    code=errors.CODE_NOT_OWNER,
                    http_status=403,
                    details={"reason": "not_owner"},
                )
            binding = _ownership_call(store.revoke, agent_uid, who.uid, "human", reason=reason)
            grants = store.list_grants(agent_uid)
        # #93b · 撤销回收：吊销该 uid 名下未过期的 enrollment bootstrap 凭据，
        # 避免「撤销 → 重新绑定」后旧 bootstrap 再次兑换成业务票。confirm 不回收
        # （agent 需要拿 bootstrap 去换第一把业务票）。
        self._revoke_enrollment_keys(agent_uid)
        return _json(200, _binding_payload(binding, grants))

    def _revoke_enrollment_keys(self, agent_uid: str) -> int:
        """吊销 agent 名下未过期的 enrollment bootstrap 凭据（#93b 撤销回收）。

        归属撤销是幂等的，所以这里在「已是 revoked」的重复调用上也照样执行 ——
        上一次可能在「绑定已撤销、凭据还没收」之间失败，重试必须还能收干净。
        """
        from shepherd.flow import credentials as credential_store

        conn = credential_store.connect_for_write(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            revoked = credential_store.revoke_enrollment_keys(
                conn, agent_uid, now_ms=self._now()
            )
            conn.commit()
            return revoked
        except Exception:
            conn.rollback()
            raise
        finally:
            guard.close_quietly(conn)

    # ── 写操作 · 身份开通（0.9.1 · #593）─────────────────────────────────

    def _create_agent_identity(
        self, request: WriteRequest, who: auth.Authenticated
    ) -> Response:
        """``POST /v1/identities`` —— active human 本人开通一个 agent 身份（0.9.1 · #593）。

        判据顺序：

        1. ``who.kind != "human"`` 或 ``who.audit_actor_uid != who.uid``（人类带
           ``X-Shepherd-Acting-As: agent:<uid>`` 的代理身份）⇒ 403 ``forbidden`` /
           ``details.reason=kind_not_human``。agent / app 凭据同理。
        2. 请求体严格白名单：``kind`` 必填且必须精确等于 ``"agent"``；
           ``display_name`` / ``framework`` 可选字符串（trim 后 ≤512）。
           未知字段（含 ``uid`` / ``owner_uid`` / ``grants`` …）⇒ 400
           ``unknown_body_field``。不读 ``Idempotency-Key``（重复提交建多个 agent）。
        3. 服务层 :func:`shepherd.identity_provisioning.provision_agent_identity`：
           identity.db 单事务建身份 + active 绑定（owner=调用者、``revision=1``、
           ``credential_revision=1``）+ 默认 self 七项 + 一条 ``provision`` 事件。
        4. 201 + 复用 ``GET /v1/identities/{uid}`` 的 ``IdentityProjection`` 投影
           （不手拼第二形状）；响应不含任何 key 明文。

        🔴 本层不写 SQL：身份 / 归属 / 授权的写入全在 ``identity_ownership``。
        """
        if who.kind != "human" or who.audit_actor_uid != who.uid:
            raise _forbidden("kind_not_human")
        body = dict(request.body or {})
        extra = sorted(set(body) - _CREATE_AGENT_IDENTITY_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if "kind" not in body:
            raise errors.invalid_argument("kind_required", field="kind")
        kind = body.get("kind")
        if not isinstance(kind, str):
            raise errors.invalid_argument("kind_not_string", field="kind")
        if kind != "agent":
            raise errors.invalid_argument("kind_must_be_agent", field="kind")
        display_name = body.get("display_name", "")
        if not isinstance(display_name, str):
            raise errors.invalid_argument("display_name_not_string", field="display_name")
        display_name = display_name.strip()
        if len(display_name) > _CREATE_AGENT_IDENTITY_FIELD_MAX:
            raise errors.invalid_argument("display_name_too_long", field="display_name")
        framework = body.get("framework", "")
        if not isinstance(framework, str):
            raise errors.invalid_argument("framework_not_string", field="framework")
        framework = framework.strip()
        if len(framework) > _CREATE_AGENT_IDENTITY_FIELD_MAX:
            raise errors.invalid_argument("framework_too_long", field="framework")

        from shepherd import identity_provisioning

        identity_row, _binding = _ownership_call(
            identity_provisioning.provision_agent_identity,
            who.uid,
            display_name=display_name,
            framework=framework,
        )
        projection = self._identity_projections(
            [identity_row.uid], caller_uid=who.uid, caller_kind=who.kind
        )[0]
        return _json(201, projection)

    # ── 写操作 · owner key（0.9.1 · #593 · M3）──────────────────────────────

    @staticmethod
    def _agent_key_label(request: WriteRequest) -> str:
        """两个 key 端点的请求体校验：白名单只认 ``label``（可选字符串）。

        ``label`` 缺省 ``""``；非字符串 ⇒ 400 ``label_not_string``；trim 后超 128 ⇒
        400 ``label_too_long``。**其它任何字段**（``ttl_seconds`` / ``owner_uid`` /
        ``aud`` / ``expires_at_ms`` / ``key`` / ``token`` / ``old_key`` …）⇒ 400
        ``unknown_body_field`` + ``field=<第一个未知字段>`` —— 有效期永远是「不过期」、
        受众由服务端给、owner 只来自凭据、重置端点**不需要**旧 key 材料。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - _AGENT_KEY_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        label = body.get("label", "")
        if not isinstance(label, str):
            raise errors.invalid_argument("label_not_string", field="label")
        label = label.strip()
        if len(label) > _AGENT_KEY_LABEL_MAX:
            raise errors.invalid_argument("label_too_long", field="label")
        return label

    def _require_key_owner_agent(self, agent_uid: str, who: auth.Authenticated) -> str:
        """两个 key 端点的**共同判据**（每步独立报错，不泄漏他人身份存在性）。

        顺序（与 ``PUT .../ownership/grants`` 同款，调用方已经做完 human 本人与
        请求体两步）：

        1. 路径 agent 没有 active 绑定 ⇒ 404 ``agent_not_bound``（不存在 / 已撤销 /
           形状不合格 / 非 agent 一律同一个 404，不区分）；
        2. 绑定在、但不是本人在操作 ⇒ 403 ``not_owner`` —— 必须**早于**任何 mint /
           撤销，否则第三方能从 201 / 错误差异里探测别人的 agent；
        3. 目标主体必须是 **active agent**：disabled ⇒ 403 ``account_disabled``；
           非 agent / 账本里没有 ⇒ 404 ``agent_not_bound``（正常路径不会出现）。

        Returns: 归一化后的 agent uid（服务层与身份账本都用同一串）。
        """
        with ownership.OwnershipStore() as store:
            try:
                current = _ownership_call(store.get_binding, agent_uid)
            except errors.ApiError as exc:
                if str(exc.details.get("reason") or "") != ownership.CODE_INVALID_UID:
                    raise
                current = None
        if current is None or current.status != "active":
            raise _agent_not_bound()
        if current.owner_uid != who.uid:
            raise errors.ApiError(
                code=errors.CODE_NOT_OWNER,
                http_status=403,
                details={"reason": "not_owner"},
            )
        ident = self._identity_row(current.agent_uid)
        if ident is None or str(ident.kind or "").strip().lower() != "agent":
            raise _agent_not_bound()
        if str(ident.status or "").strip().lower() != "active":
            raise errors.ApiError(
                code=errors.CODE_ACCOUNT_DISABLED,
                http_status=403,
                details={"reason": f"identity_{ident.status}"},
            )
        return current.agent_uid

    @staticmethod
    def _identity_row(uid: str) -> Any:
        """只读取一行身份（**绝不建库**；账本 / 表不存在 ⇒ ``None``）。"""
        from shepherd import identity_store as id_store

        conn = id_store.open_ledger_readonly()
        try:
            return id_store.read_identities(conn, [uid]).get(uid)
        finally:
            if conn is not None:
                guard.close_quietly(conn)

    def _create_agent_key(self, request: WriteRequest, who: auth.Authenticated) -> Response:
        """``POST /v1/agents/{agentUid}/keys`` —— owner 为自有 agent 铸造长期 kernel key。

        判据顺序（两个 key 端点共用，每步独立报错）：

        1. human 本人（``kind == "human"`` 且 ``audit_actor_uid == uid``，否则 403
           ``forbidden`` / ``kind_not_human``；agent / app / 人类带 ``agent:<uid>``
           代理身份同理）；
        2. 请求体形状（白名单只认 ``label``）⇒ 400；
        3. active 绑定（无 / 非 active ⇒ 404 ``agent_not_bound``）；
        4. owner 匹配（⇒ 403 ``not_owner``）；
        5. 目标 active agent（disabled ⇒ 403 ``account_disabled``）；
        6. 服务层 :func:`shepherd.identity_provisioning.mint_agent_key`：flow.db
           ``BEGIN IMMEDIATE`` 里 ``mint_key(... ttl_seconds=None)`` + commit。

        语义 = **追加一把**：不撤销该 agent 已有的 key（要多把并行、或想作废旧的全部
        走 ``POST .../keys/rotate``）。201 ``{"key": "...", "expires_at_ms": null}``，
        明文只出现在本次响应（``Cache-Control: no-store``；不写日志 / 事件 / 审计）。
        """
        if who.kind != "human" or who.audit_actor_uid != who.uid:
            raise _forbidden("kind_not_human")
        label = self._agent_key_label(request)
        agent_uid = self._require_key_owner_agent(request.path_params.get("agentUid", ""), who)

        from shepherd import identity_provisioning

        token = self._call_key_service(
            identity_provisioning.mint_agent_key,
            agent_uid,
            owner_uid=who.uid,
            label=label,
        )
        return _json(201, _agent_key_payload(token))

    def _rotate_agent_key(self, request: WriteRequest, who: auth.Authenticated) -> Response:
        """``POST /v1/agents/{agentUid}/keys/rotate`` —— owner 重置（lost-key reset）。

        不需要旧 key / 旧 secret / token（请求体带 ``key`` / ``token`` / ``old_key`` ⇒
        400 ``unknown_body_field``）。判据顺序与 :meth:`_create_agent_key` 逐条相同。

        效果：该 agent 名下**全部** active 凭据（含 enrollment bootstrap、换票短票
        与其它长期 key）作废，再铸一把新的长期 kernel key；uid / owner / grants /
        ``revision`` 不变，``credential_revision += 1``。没有 active key 时也成功
        （撤销 0 行，仍铸新 key）—— 丢了 key 的 owner 反复重试也能恢复。200 +
        ``{"key": "...", "expires_at_ms": null}``（no-store）。
        """
        if who.kind != "human" or who.audit_actor_uid != who.uid:
            raise _forbidden("kind_not_human")
        label = self._agent_key_label(request)
        agent_uid = self._require_key_owner_agent(request.path_params.get("agentUid", ""), who)

        from shepherd import identity_provisioning

        token = self._call_key_service(
            identity_provisioning.rotate_agent_key,
            agent_uid,
            owner_uid=who.uid,
            label=label,
        )
        return _json(200, _agent_key_payload(token))

    def _call_key_service(self, fn: Callable[..., str], agent_uid: str, **kwargs: Any) -> str:
        """调 key 服务层：受众取本服务配置、flow.db 取本服务路径，并统一翻译失败。

        - ``OwnershipRequired`` / ``OwnershipError`` ⇒ 走 :func:`_ownership_call`
          的既有映射（``agent_not_bound`` 404 / ``not_owner`` 403 / ``revision_conflict`` 409）；
        - :class:`~shepherd.identity_provisioning.FlowDbUnavailable` ⇒ 500
          ``flow_db_unavailable``（与 ``POST /v1/auth/agent-exchange`` 同一映射）；
        - 明文不写任何日志 / 审计（返回值直接进响应体）。
        """
        from shepherd import identity_provisioning

        try:
            return _ownership_call(
                fn,
                agent_uid,
                flow_db_path=self.config.resolved_db_path(),
                aud=self.config.resolved_audience(),
                **kwargs,
            )
        except identity_provisioning.FlowDbUnavailable as exc:
            raise errors.internal_error("flow_db_unavailable") from exc

    # ── 写操作 · owner 自管授权（#51 P5b）──────────────────────────────────

    def _set_ownership_grants(self, request: WriteRequest, who: auth.Authenticated) -> Response:
        """``PUT /v1/agents/{agentUid}/ownership/grants`` —— 当前 owner 本人替换授权集合。

        判据顺序（每一步都是**独立**的下一步，不合并成一个「无权」）：

        1. ``kind != human`` ⇒ 403 ``forbidden`` / ``details.reason=kind_not_human``。
           **本端点不开放管理员改授权**：凭据种类里没有 admin，管理员通道仍只有 CLI。
        2. 请求体形状：白名单只认 ``grants`` / ``expected_revision`` / ``reason``；
           ``grants`` 必填且是字符串数组（空数组合法 = 清空）；
           ``expected_revision`` 必填且是整数，缺 / 错 ⇒ 400 ``expected_revision_required``。
        3. 路径 agent 没有 active 绑定 ⇒ 404 ``agent_not_bound``（资源不存在）。
        4. 绑定在、但不是本人在改 ⇒ 403 ``not_owner``。必须**先于**领域层调用：
           ``set_grants`` 的幂等分支会原样返回现状，先调它等于让任何第三方从 200
           里读出别人的授权集合。
        5. ``expected_revision`` 与现状不符 ⇒ 409 ``revision_conflict``（丢失更新防护）。
        6. 清单不成立（未知作用域 / 永不授予 / 维度不符）⇒ 400（领域码，``invalid_argument``）。
        7. 某个作用域超出 owner 自己的项目角色 ⇒ 403 ``grant_exceeds_owner``（``details.scope``）。
        8. 成功 200 + ``OwnershipBinding``（含新 ``grants`` 与 ``revision``）。

        幂等：与现状逐条相同 ⇒ 200、``revision`` 不变、不写 ``grant`` 事件（PUT 语义）。
        改动 ⇒ ``revision += 1`` + 一条 ``grant`` 事件，旧 revision 的凭据在下一次业务
        请求即 ``authz_stale``（不需要逐一吊销 key）。
        """
        if who.kind != "human":
            raise _forbidden("kind_not_human")
        body = dict(request.body or {})
        extra = sorted(set(body) - _GRANTS_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if "grants" not in body:
            raise errors.invalid_argument("grants_required", field="grants")
        grants = body.get("grants")
        if not isinstance(grants, list) or not all(isinstance(item, str) for item in grants):
            raise errors.invalid_argument("grants_not_string_list", field="grants")
        expected = body.get("expected_revision")
        if isinstance(expected, bool) or not isinstance(expected, int):
            # 缺失与「不是整数」同一码：客户端要做的都是「补上/改对版本号再发」。
            raise errors.expected_revision_required()
        reason = body.get("reason", "")
        if not isinstance(reason, str):
            raise errors.invalid_argument("reason_not_string", field="reason")
        agent_uid = request.path_params.get("agentUid", "")
        with ownership.OwnershipStore() as store:
            current = _ownership_call(store.get_binding, agent_uid)
            if current is None or current.status != "active":
                raise _agent_not_bound()
            if current.owner_uid != who.uid:
                raise errors.ApiError(
                    code=errors.CODE_NOT_OWNER,
                    http_status=403,
                    details={"reason": "not_owner"},
                )
            if int(current.revision) != expected:
                raise errors.ApiError(
                    code=errors.CODE_REVISION_CONFLICT,
                    http_status=409,
                    details={"reason": errors.CODE_REVISION_CONFLICT},
                )
            # 形状先于天花板：未知作用域 / 永不授予是 400（改清单），不冒充 403（改角色）。
            normalized = _ownership_call(ownership.normalize_grants, grants)
            self._require_grant_ceiling(
                current.owner_uid, agent_uid, [scope for scope, _acting in normalized]
            )
            # 领域层再做一次 CAS（``expected_revision`` + 事务内读到的 revision）：
            # 上面几次读是「为了给出准确的状态码」，真正的原子性在这一次调用里。
            binding = _ownership_call(
                store.set_grants,
                agent_uid,
                who.uid,
                grants,
                actor_kind="human",
                expected_revision=expected,
                reason=reason,
            )
            rows = store.list_grants(agent_uid)
        return _json(200, _binding_payload(binding, rows))

    def _set_default_authorization(
        self, request: WriteRequest, who: auth.Authenticated
    ) -> Response:
        """``PUT /v1/agents/{agentUid}/ownership/default-authorization`` —— 默认授权开关（#395）。

        人类 owner 一次性打开「默认授权」：打开 = 给该 agent 加一行 ``(owner:delegate,
        owner)``，关闭 = **只**删这一行（其余授权、默认 self 七项原样保留）。之后智能体
        在 ``acting_as=owner`` 的请求上不必再逐项持有 ``:owner`` 授权 —— 但**仍然**要带
        ``X-Shepherd-Acting-As: owner``：header 是身份声明，这个开关只决定「授权够不够」。

        判据顺序（与 ``PUT grants`` 同一套，每一步都独立报错）：

        1. ``kind != human`` ⇒ 403 ``kind_not_human``（人类凭据专属：凭据种类里没有 admin）；
        2. 请求体形状：白名单只认 ``enabled``（必填、必须是布尔；缺 / 错类型 ⇒ 400
           ``invalid_argument``，``details.reason`` 分别是 ``enabled_required`` /
           ``enabled_not_bool``）；
        3. 路径 agent 没有 active 绑定 ⇒ 404 ``agent_not_bound``；
        4. 绑定在、但不是本人在开关 ⇒ 403 ``not_owner``（必须先于领域层：开关是幂等的，
           先调它等于让任意第三方从 200 里读出别人的开关状态与授权集合）；
        5. owner 天花板：``owner:delegate`` 也要过 ``_require_grant_ceiling``（没有共享
           项目时与其余非基线作用域同档 —— 403 ``grant_exceeds_owner`` + ``details.scope``）；
        6. 领域层 ``set_default_authorization``：状态真的变了才 ``revision += 1`` + 一条
           ``grant`` 事件（actor = 本次 owner，``reason`` 带 ``default_authorization=…``）。

        幂等：开关已经是 ``enabled`` 描述的状态 ⇒ 200、``revision`` 不变、不写事件。
        成功 200 + ``OwnershipBinding``（投影里 ``default_authorization_enabled`` 即开关的
        当前状态 —— 与 ``GET /v1/agents/{agentUid}/ownership`` 同一份投影，不另造形状）。
        """
        if who.kind != "human":
            raise _forbidden("kind_not_human")
        body = dict(request.body or {})
        extra = sorted(set(body) - _DEFAULT_AUTH_BODY_FIELDS)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if "enabled" not in body:
            raise errors.invalid_argument("enabled_required", field="enabled")
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            # bool 是 int 的子类，但反过来不成立：``1`` / ``0`` 一律拒（形状只认 JSON 布尔）。
            raise errors.invalid_argument("enabled_not_bool", field="enabled")
        agent_uid = request.path_params.get("agentUid", "")
        with ownership.OwnershipStore() as store:
            current = _ownership_call(store.get_binding, agent_uid)
            if current is None or current.status != "active":
                raise _agent_not_bound()
            if current.owner_uid != who.uid:
                raise errors.ApiError(
                    code=errors.CODE_NOT_OWNER,
                    http_status=403,
                    details={"reason": "not_owner"},
                )
            # 开关只改一行 grant，但它就是一条 grant 变更 ⇒ 与 ``PUT grants`` 同一条天花板。
            self._require_grant_ceiling(
                current.owner_uid, agent_uid, [ownership.OWNER_DELEGATE_SCOPE]
            )
            binding = _ownership_call(
                store.set_default_authorization,
                agent_uid,
                who.uid,
                enabled=enabled,
                actor_kind="human",
            )
            rows = store.list_grants(agent_uid)
        return _json(200, _binding_payload(binding, rows))

    def _require_grant_ceiling(
        self, owner_uid: str, agent_uid: str, scopes: list[str]
    ) -> None:
        """owner 天花板：任一作用域超出 owner 自己的项目角色 ⇒ 403 ``grant_exceeds_owner``。

        共享项目在 ``project_members``（**flow.db**），绑定在 ``identity.db`` —— 两个库
        本来就分开（设计 §二），所以这里开一条**只读**的 flow 连接（``mode=ro``，绝不
        建库）。表不存在 / 读不到 ⇒ 没有共享项目 ⇒ 只允许 ``DEFAULT_SELF_GRANTS``。

        🔴 这是**设置期**粗筛：真正的硬边界是运行时按 action 逐条判（``flow/subjects``
        的第四级 + owner 角色）。这里放行的东西，运行时照样可能按目标项目拒掉。
        """
        conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
        try:
            offending = grant_ceiling.first_scope_above_owner(
                owner_uid, agent_uid, scopes, conn=conn
            )
        finally:
            db_access.close_quietly(conn)
        if offending:
            raise errors.grant_exceeds_owner(offending)

    # ── 读操作 · owner 反查（#28 P2b）──────────────────────────────────────

    def _owner_agents_view(
        self,
        who: auth.Authenticated,
        owner_uid: str,
        query: dict[str, list[str]],
    ) -> Response:
        """``GET /v1/owners/{ownerUid}/agents`` —— 某个人名下的智能体清单。

        可见性只有**路径上的那个人本人**：``ownerUid`` 必须与凭据 uid 逐字相等
        （``agent_uid_mismatch`` 的同款判据，这里叫 ``owner_uid_mismatch``）；
        agent / app 凭据一律 ``kind_not_human`` —— 智能体没有「名下的智能体」。

        空结果返回 200 + 空数组（不是 404）：这个人存在、只是名下暂时没有绑定。
        排序沿用领域层的 ``created_at, agent_uid``；每项**复用** ``OwnershipBinding``
        投影 —— 不带 claim token / request 材料，也不回显 ``token_hash``。
        """
        if who.kind != "human":
            raise _forbidden("kind_not_human")
        if who.uid != owner_uid:
            raise _forbidden(errors.REASON_OWNER_UID_MISMATCH)
        _reject_unknown(query, ("include_revoked",))
        include_revoked = _include_revoked(query)
        with ownership.OwnershipStore() as store:
            rows = store.list_agents_of(owner_uid, include_revoked=include_revoked)
            agents = [_binding_payload(row, store.list_grants(row.agent_uid)) for row in rows]
        return _json(200, {"owner_uid": owner_uid, "agents": agents})

    def _owner_ownership_requests_view(
        self,
        who: auth.Authenticated,
        owner_uid: str,
        query: dict[str, list[str]],
    ) -> Response:
        """``GET /v1/owners/{ownerUid}/ownership-requests`` —— 目标 owner 的请求列表（#321）。

        可见性判据逐字复用 :meth:`_owner_agents_view`（「你是不是路径上这个人」）：
        非 human ⇒ 403 ``kind_not_human``；路径 uid ≠ 凭据 uid ⇒ 403
        ``owner_uid_mismatch``。**只读自己的请求**，读别人的不做（越权，不是空结果）。

        查询：只认 ``status=pending|expired|decided|all``（缺省 ``pending``；非法值
        400 ``invalid_status``；未知参数 / 重复参数也 400）。``pending`` / ``expired``
        按 #320 同源 :meth:`OwnershipRequest.effective_status` 派生，``decided`` =
        confirmed / rejected。排序 ``created_at DESC, request_id DESC``。

        只读：不写库、不落 ``expire`` 事件、不创建账本；空列表是 200 + ``[]``。
        每项复用 :func:`_request_payload`（含 ``display_name``，不含 ``token_hash`` /
        claim token）。
        """
        if who.kind != "human":
            raise _forbidden("kind_not_human")
        if who.uid != owner_uid:
            raise _forbidden(errors.REASON_OWNER_UID_MISMATCH)
        _reject_unknown(query, ("status",))
        if "status" in query:
            status_filter = _single(query, "status")
            if status_filter not in ownership.REQUEST_STATUS_FILTERS:
                raise errors.invalid_argument("invalid_status", param="status")
        else:
            status_filter = "pending"
        rows = ownership.requests_of(owner_uid, status=status_filter)
        display_names = ownership.display_names_of(row.agent_uid for row in rows)
        requests = [
            _request_payload(row, display_name=display_names.get(row.agent_uid, ""))
            for row in rows
        ]
        return _json(200, {"owner_uid": owner_uid, "requests": requests})

    def _require_active_human(self, uid: str) -> None:
        """目标 owner 必须是**活着的人类**（查不到 ⇒ 404；非 human / 停用 ⇒ 400）。"""
        conn, _ = db_access.connect_readonly(self.config.resolved_db_path())
        try:
            kind, status = ownership.subject_facts(uid, conn=conn)
        finally:
            db_access.close_quietly(conn)
        if not kind:
            raise errors.ApiError(
                code=errors.CODE_INVALID_TARGET_OWNER,
                http_status=404,
                details={"reason": "target_owner_not_found"},
            )
        if kind != "human":
            raise errors.ApiError(
                code=errors.CODE_INVALID_TARGET_OWNER,
                http_status=400,
                details={"reason": "target_owner_not_human"},
            )
        if status != "active":
            raise errors.ApiError(
                code=errors.CODE_INVALID_TARGET_OWNER,
                http_status=400,
                details={"reason": "target_owner_inactive"},
            )

    # ── 写操作 · 项目运行模式（PATCH /v1/projects/{projectId}）──────────────

    def _update_project(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/projects/{projectId}`` —— 改项目运行模式 + 门禁开关（200 / 400 / 403 / 404）。

        body 白名单三字段 + 可选 ``reason``：

        * ``operating_mode``（``solo`` / ``team``）；
        * ``review_required`` / ``qa_required``（布尔，默认 false = 关；0.4.0 · 卡 7）；
        * ``reason``（进 ``project.gate_policy_changed`` payload）。

        至少给一个设置字段；白名单之外的字段一律 400 ``unknown_body_field``。
        权限是 ``project:update``（maintainer，见 #110）。
        """
        body = dict(request.body or {})
        allowed = {"operating_mode", "review_required", "qa_required", "reason"}
        extra = sorted(set(body) - allowed)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if not any(key in body for key in ("operating_mode", "review_required", "qa_required")):
            raise errors.invalid_argument("no_project_update_fields")
        operating_mode = _require_text(body, "operating_mode") if "operating_mode" in body else None
        for name in ("review_required", "qa_required"):
            if name in body and not isinstance(body[name], bool):
                raise errors.invalid_argument("invalid_gate_switch", field=name)
        result = flow_commands.update_project(
            credential,
            project_id=request.path_params.get("projectId", ""),
            operating_mode=operating_mode,
            review_required=body["review_required"] if "review_required" in body else None,
            qa_required=body["qa_required"] if "qa_required" in body else None,
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            # 失败走统一映射 + 写侧拒绝审计（project_hidden / forbidden_role 都进账）
            return self._command_result(request, credential, result, ())
        data = dict(result.data)
        return _json(
            200,
            {
                "id": str(data.get("id") or ""),
                "name": str(data.get("name") or ""),
                # 042：显示名与 GET /v1/projects、rename 同一投影
                "display_name": str(data.get("display_name") or ""),
                "project_key": str(data.get("project_key") or ""),
                "role": str(data.get("role") or ""),
                "operating_mode": str(data.get("operating_mode") or "solo"),
                # 0.4.0 · 卡 7：项目级 Review / QA 门禁开关（读面同一投影）
                "review_required": bool(data.get("review_required")),
                "qa_required": bool(data.get("qa_required")),
                # 与 GET /v1/projects 同一口径：库里的本地时间文本 ⇒ UTC epoch 毫秒
                "created_at_ms": db_access.local_ms(str(data.get("created_at") or "")),
            },
        )

    # ── 写操作 · Issue 级门禁策略覆盖（PATCH /v1/issues/{issueId}/gate-policy）──

    def _update_issue_gate_policy(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/issues/{issueId}/gate-policy`` —— 改 Issue 门禁覆盖（0.4.0 · 卡 7）。

        body 白名单：``review_policy`` / ``qa_policy``（``inherit`` / ``require`` /
        ``skip``）与必填 ``reason``。仅项目管理员（maintainer / owner）；普通经办人
        403 ``forbidden_role``。写 ``issue.gate_policy_changed``，并对此刻已不生效的
        待判门禁补记 ``skipped``。
        """
        body = dict(request.body or {})
        extra = sorted(
            set(body) - set(flow_commands.ISSUE_GATE_POLICY_FIELDS)
        )
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        for name in ("review_policy", "qa_policy"):
            if name in body and not isinstance(body[name], str):
                raise errors.invalid_argument("invalid_gate_policy", field=name)
        result = flow_commands.update_issue_gate_policy(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            review_policy=body["review_policy"] if "review_policy" in body else None,
            qa_policy=body["qa_policy"] if "qa_policy" in body else None,
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            return self._command_result(request, credential, result, ())
        data = dict(result.data)
        revision = int(data.get("revision") or 0)
        return _json(
            200,
            {
                "issue_id": str(data.get("issue_id") or ""),
                "issue_key": str(data.get("issue_key") or ""),
                "status": str(data.get("status") or ""),
                "review_policy": str(data.get("review_policy") or "inherit"),
                "qa_policy": str(data.get("qa_policy") or "inherit"),
                "gate_policy": dict(data.get("gate_policy") or {}),
                "changed": bool(data.get("changed")),
                "revision": revision,
            },
            headers={"ETag": f'"rev={revision}"'},
        )

    # ── 写操作 · 项目 Task 设置（PATCH /v1/projects/{projectId}/task-settings）──

    def _update_task_settings(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/projects/{projectId}/task-settings`` —— 改项目级 Task 设置（0.4.0）。

        body 白名单七个字段：``task_key_mode``（``auto`` / ``off``）、
        ``task_key_prefix``（1–8 位大写字母/数字）、``task_key_padding``（批次段开启
        1–6 / 关闭 0–6）、``task_key_batch_segment``（bool，默认 true；057 · #359）、
        ``task_required``（bool）、``auto_resolve_on_last_task``（bool）、
        ``claim_identity``（``agent`` 默认 / ``owner`` 代领；0.5.1 · #378）、
        ``claim_lease_expiry``（``off`` 默认 / ``lazy`` 懒清理；0.6.0 · #408）。
        至少一个；未知字段 400 ``unknown_body_field``。权限 ``project:update`` = maintainer。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - set(flow_commands.TASK_SETTINGS_FIELDS))
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.update_task_settings(
            credential,
            project_id=request.path_params.get("projectId", ""),
            task_key_mode=(
                body["task_key_mode"] if "task_key_mode" in body else None
            ),
            task_key_prefix=(
                body["task_key_prefix"] if "task_key_prefix" in body else None
            ),
            task_key_padding=(
                body["task_key_padding"] if "task_key_padding" in body else None
            ),
            task_key_batch_segment=(
                body["task_key_batch_segment"]
                if "task_key_batch_segment" in body
                else None
            ),
            task_required=(
                body["task_required"] if "task_required" in body else None
            ),
            auto_resolve_on_last_task=(
                body["auto_resolve_on_last_task"]
                if "auto_resolve_on_last_task" in body
                else None
            ),
            claim_identity=(
                body["claim_identity"] if "claim_identity" in body else None
            ),
            claim_lease_expiry=(
                body["claim_lease_expiry"] if "claim_lease_expiry" in body else None
            ),
            # 0.7.2 · 迁移 070 · 项目 Sprint 开关（§8.3：off 默认 / on 显式 opt-in）
            sprint_mode=body["sprint_mode"] if "sprint_mode" in body else None,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            return self._command_result(request, credential, result, ())
        data = dict(result.data)
        return _json(
            200,
            {
                "id": str(data.get("id") or ""),
                "name": str(data.get("name") or ""),
                "display_name": str(data.get("display_name") or ""),
                "project_key": str(data.get("project_key") or ""),
                "role": str(data.get("role") or ""),
                "task_key_mode": str(data.get("task_key_mode") or "auto"),
                "task_key_prefix": str(data.get("task_key_prefix") or "T"),
                "task_key_padding": (
                    int(data["task_key_padding"])
                    if data.get("task_key_padding") is not None
                    else 3
                ),
                "task_key_batch_segment": bool(
                    data.get("task_key_batch_segment", True)
                ),
                "task_required": bool(data.get("task_required")),
                "auto_resolve_on_last_task": bool(data.get("auto_resolve_on_last_task")),
                "claim_identity": str(data.get("claim_identity") or "agent"),
                "claim_lease_expiry": str(data.get("claim_lease_expiry") or "off"),
                # 0.7.2 · 迁移 070 · 项目 Sprint 开关（off 默认）——读侧兜底，缺列/脏值 = off
                "sprint_mode": str(data.get("sprint_mode") or "off"),
                "changed": bool(data.get("changed")),
                "created_at_ms": db_access.local_ms(str(data.get("created_at") or "")),
            },
        )

    # ── 写操作 · 项目显示名（POST /v1/projects/{projectId}/rename）───────────

    def _set_project_display_name(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/projects/{projectId}/rename`` —— 改显示名（200 / 400 / 403 / 404 / 422）。

        body **只收** ``display_name``（必填，**可为空串 = 清除**）与可选 ``reason``：

        - 出现 ``name`` ⇒ **422** ``invalid_argument`` + ``details.reason=name_immutable``
          + ``details.use=display_name`` —— ``name`` 是稳定引用键（Story 按名引用、
            编号以外的一切历史锚点都靠它），本服务**没有**改它的入口。回 400
            ``unknown_body_field`` 会把「我知道你想改名，但那个键不能改」说成
            「你写错了字段」，客户端下一步就错了。
        - 其他未知字段 ⇒ 400 ``unknown_body_field``（与 PATCH 同一白名单纪律）。
        - ``display_name`` 缺失 ⇒ 400 ``display_name_required``（空串是合法动作，
          缺失不是）；非字符串 ⇒ 400 ``display_name_not_string``。

        权限 ``project:update`` = maintainer（#110）；非成员 / 项目不存在 ⇒ 404（不区分）；
        成员但角色不足 ⇒ 403 ``forbidden_role``。
        """
        body = dict(request.body or {})
        if "name" in body:
            raise errors.project_name_immutable()
        extra = sorted(set(body) - {"display_name", "reason"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.set_project_display_name(
            credential,
            project_id=request.path_params.get("projectId", ""),
            display_name=_required_text_allow_empty(body, "display_name"),
            reason=_optional_text(body, "reason"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            # 失败走统一映射 + 写侧拒绝审计（project_hidden / forbidden_role 都进账）
            return self._command_result(request, credential, result, ())
        data = dict(result.data)
        return _json(
            200,
            {
                "id": str(data.get("id") or ""),
                "name": str(data.get("name") or ""),
                "display_name": str(data.get("display_name") or ""),
                "project_key": str(data.get("project_key") or ""),
                "role": str(data.get("role") or ""),
                "operating_mode": str(data.get("operating_mode") or "solo"),
                "changed": bool(data.get("changed")),
            },
        )

    # ── #110b · owner-tier 项目动作审批请求 ──────────────────────────────

    def _approval_requests_view(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        handler: str,
        params: dict[str, str],
        query: dict[str, list[str]],
        *,
        path: str,
        request_id: str,
    ) -> Response:
        """``GET /v1/projects/{projectId}/approval-requests[/{approvalId}]``。

        可见性：非成员 ⇒ 404（``_ensure_project_visible``，记拒绝审计）；owner 看
        全部请求；其他项目成员只看到自己发起的请求；详情仅 owner 或 requester 可见。
        """
        project_id = params.get("projectId", "")
        self._ensure_project_visible(conn, project_id, who, path, request_id)
        role = reads.role_in_project(conn, who.uid, project_id)
        if handler == "project_approval_request_detail":
            _reject_unknown(query, ())
            view = approval_actions.get_request(
                conn,
                project_id=project_id,
                approval_id=params.get("approvalId", ""),
                now_ms=self._now(),
            )
            if view is None:
                raise errors.ApiError(
                    code=errors.CODE_APPROVAL_NOT_FOUND,
                    http_status=404,
                    details={"reason": "approval_not_found"},
                )
            if role != "owner" and who.uid != str(view.get("requester") or ""):
                raise errors.forbidden_role(
                    level="project_authorized", project_id=project_id
                )
            return _json(200, view)
        _reject_unknown(query, ("status",))
        status_filter = _single(query, "status")
        if status_filter and status_filter not in approval_actions.VALID_STATUSES:
            raise errors.invalid_argument("invalid_status", param="status")
        items = approval_actions.list_requests(
            conn,
            project_id=project_id,
            viewer_uid=who.uid,
            is_owner=(role == "owner"),
            status=status_filter,
            now_ms=self._now(),
        )
        return _json(200, {"items": items})

    def _maybe_owner_action_approval(
        self,
        request: WriteRequest,
        credential: flow_subjects.Credential,
        result: flow_commands.CommandResult,
        *,
        action: str,
        project_id: str,
        payload: dict[str, Any],
    ) -> Response | None:
        """owner-tier 写接口上的审批发起拦截（#110b）。

        - 只有「成员但角色不足」的 ``forbidden_role`` 才考虑 202；非成员 / 项目不存在
          仍走原 404 路径（response body 不泄露存在性）。
        - 角色 < maintainer ⇒ 原 403 ``forbidden_role``；owner ⇒ 原路径成功。
        - 调用者是 maintainer（或更高）但低于该 owner 动作时：不产生业务变更，
          创建 pending 审批请求，返回 202；若项目没有 active human owner，返回稳定
          错误 ``approval_decider_unavailable``。
        """
        if result.ok or str(result.code or "") not in (
            errors.CODE_FORBIDDEN_ROLE,
            errors.CODE_PENDING_HUMAN_APPROVAL,
        ):
            return None
        if not approval_actions.requires_owner_approval(action):
            return None
        uid = credential.normalized_uid
        conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            role = approval_actions.requester_status(
                conn, project_id=project_id, uid=uid
            )
            if not role:
                return None
            if not approval_actions.has_active_human_owner(conn, project_id):
                raise errors.ApiError(
                    code=errors.CODE_APPROVAL_DECIDER_UNAVAILABLE,
                    http_status=403,
                    details={
                        "reason": "no_active_human_owner",
                        "project_id": project_id,
                    },
                )
            target, diff = approval_actions.build_snapshot(
                conn, action=action, project_id=project_id, payload=payload
            )
            requester_name = approval_actions.account_name(conn, uid)
        finally:
            db_access.close_quietly(conn)
        try:
            view = approval_actions.create_request(
                db_path=str(self.config.resolved_db_path() or ""),
                project_id=project_id,
                action=action,
                requester_uid=uid,
                requester_name=requester_name,
                payload=payload,
                target=target,
                diff=diff,
                now_ms=self._now(),
                idempotency_key=str(request.idempotency_key or ""),
            )
        except approval_actions.ApprovalError as exc:
            raise errors.ApiError(
                code=exc.code,
                http_status=exc.http_status,
                details=dict(exc.details),
            ) from exc
        return _json(202, view)

    def _decide_project_action_approval(
        self, request: WriteRequest, who: auth.Authenticated
    ) -> Response:
        """``POST /v1/projects/{projectId}/approval-requests/{approvalId}/decision``。

        判定顺序：非项目成员 ⇒ 404；审批不存在 ⇒ 404；requester 自批 ⇒ 403
        ``self_approval``；无 active human owner ⇒ 403 ``approval_decider_unavailable``；
        非 human owner ⇒ 403 ``forbidden_role``；批准执行原动作恰好一次 / 拒绝不执行。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - {"decision", "reason"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        decision = body.get("decision")
        if decision not in approval_actions.VALID_DECISIONS:
            raise errors.invalid_argument("decision_invalid", field="decision")
        reason = body.get("reason", "")
        if reason is None:
            reason = ""
        if not isinstance(reason, str):
            raise errors.invalid_argument("reason_not_string", field="reason")
        project_id = request.path_params.get("projectId", "")
        approval_id = request.path_params.get("approvalId", "")
        now = self._now()
        conn, _readonly = db_access.connect_readonly(self.config.resolved_db_path())
        if conn is None:
            raise errors.internal_error("flow_db_unavailable")
        try:
            role = reads.role_in_project(conn, who.uid, project_id)
            view = approval_actions.get_request(
                conn, project_id=project_id, approval_id=approval_id, now_ms=now
            )
            if not role:
                # 非当前成员：仅允许审批的参与方（requester / 已决定人）回放同一
                # 决策——典型是 project:delete 批准后项目成员关系随项目一起消失，
                # 重复 approve 仍须幂等 200（而不是 404）。其他主体一律 404，
                # 不泄露审批 / 项目是否存在。
                replay_ok = view is not None and who.uid in {
                    str(view.get("decided_by") or ""),
                    str(view.get("requester") or ""),
                }
                if not replay_ok:
                    error = errors.project_hidden(
                        "forbidden_project",
                        level="project_authorized",
                        project_id=project_id,
                    )
                    _record_write_denial(
                        error,
                        request,
                        actor_uid=_audit_actor_uid(who),
                        audit_path=self.config.resolved_audit_path(),
                    )
                    raise error
            if view is None:
                raise errors.ApiError(
                    code=errors.CODE_APPROVAL_NOT_FOUND,
                    http_status=404,
                    details={"reason": "approval_not_found"},
                )
            check: dict[str, Any] | None
            if not role:
                if flow_subjects.same_human(who.uid, str(view.get("requester") or "")):
                    check = {"verdict": "self_approval", "reason": "self_approval"}
                else:
                    # 已决定人的回放：成员关系可能已随项目删除消失；只允许
                    # 对既有终态做幂等/冲突判定（decide_request 内部会拦 pending）。
                    check = None
            else:
                check = approval_actions.decider_check(
                    conn,
                    project_id=project_id,
                    actor_uid=who.uid,
                    requester_uid=str(view.get("requester") or ""),
                )
        finally:
            db_access.close_quietly(conn)
        verdict = str((check or {}).get("verdict") or "")
        if check is None:
            # 破坏性项目动作批准后成员关系消失，已决定人回放：交给 decide_request
            # 对终态做幂等/冲突判定。
            verdict = "replay"
        if verdict == "self_approval":
            raise errors.ApiError(
                code=errors.CODE_SELF_APPROVAL,
                http_status=403,
                details={"reason": "self_approval", "approval_id": approval_id},
            )
        if verdict == "approval_decider_unavailable":
            raise errors.ApiError(
                code=errors.CODE_APPROVAL_DECIDER_UNAVAILABLE,
                http_status=403,
                details={
                    "reason": str(check.get("reason") or "no_active_human_owner"),
                    "approval_id": approval_id,
                },
            )
        if verdict == "forbidden_role":
            error = errors.forbidden_role(
                "forbidden_role",
                level="project_authorized",
                project_id=project_id,
                details={
                    "reason": str(check.get("reason") or "not_project_owner"),
                    "failed_level": "project_authorized",
                },
            )
            _record_write_denial(
                error,
                request,
                actor_uid=_audit_actor_uid(who),
                audit_path=self.config.resolved_audit_path(),
            )
            raise error
        if verdict not in ("ok", "replay"):
            raise errors.internal_error(f"unexpected_decider_verdict:{verdict or 'empty'}")
        actor_name = str((check or {}).get("name") or who.uid)
        credential = _credential_of(who)
        try:
            result_view = approval_actions.decide_request(
                credential,
                db_path=str(self.config.resolved_db_path() or ""),
                project_id=project_id,
                approval_id=approval_id,
                decision=str(decision),
                reason=reason,
                actor_uid=who.uid,
                actor_name=actor_name,
                request_id=request.request_id,
                now_ms=now,
            )
        except approval_actions.ApprovalError as exc:
            raise errors.ApiError(
                code=exc.code,
                http_status=exc.http_status,
                details=dict(exc.details),
            ) from exc
        return _json(200, result_view)

    # ── #128 项目成员查询 ───────────────────────────────────────────────

    def _project_members_route(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        handler: str,
        params: dict[str, str],
        query: dict[str, list[str]],
        *,
        path: str,
        request_id: str,
    ) -> Response:
        del path, request_id
        project_id = params.get("projectId", "")
        if handler == "project_members":
            limit, cursor = _paging_params(query)
            payload = reads.list_members(
                conn,
                project_id,
                viewer_uid=who.uid,
                cursor=cursor,
                limit=limit,
                secret=self.config.cursor_secret,
            )
            return _json(200, payload)
        if handler == "project_member_detail":
            _reject_unknown(query, ())
            member = reads.get_member(conn, project_id, params.get("subjectUid", ""))
            if member is None:
                raise errors.ApiError(
                    code=errors.CODE_MEMBER_NOT_FOUND,
                    http_status=404,
                    details={"reason": "member_not_found"},
                )
            etag = '"rev=' + str(member["revision"]) + '"'
            return _json(200, member, headers={"ETag": etag})
        _reject_unknown(query, ("after", "limit"))
        limit = pagination.clamp_limit(_single(query, "limit") or pagination.LIMIT_DEFAULT)
        payload = reads.member_events(
            conn,
            project_id,
            after=_single(query, "after") or 0,
            limit=limit,
        )
        return _json(200, payload)

    # ── 0.7.2 · #425 项目范围身份枚举 ───────────────────────────────────

    def _project_identities(
        self,
        conn: sqlite3.Connection,
        who: auth.Authenticated,
        project_id: str,
        query: dict[str, list[str]],
    ) -> Response:
        """``GET /v1/projects/{projectId}/identities`` —— 项目有效成员的身份目录（只读）。

        权限复用 ``project:read``（与 ``/members`` 同口径）：非成员 / 项目不存在
        ⇒ 404 ``project_not_found``（调用方已在分派处过 ``_authenticate_project``）。

        查询参数闭集 ``limit`` / ``cursor`` / ``kind`` / ``status``（未知参数 400
        ``unknown_parameter``；``offset`` 照旧 400 ``offset_not_supported``）：

        - ``kind`` ∈ ``human`` / ``agent``（可选；``app`` 等其余取值 400 ``invalid_kind``）
        - ``status`` ∈ identity 账本的合法状态（``identity_store.STATUSES``：``active`` /
          ``disabled``；其余 400 ``invalid_status``）
        - 空值等同不过滤。

        每条 ``items[i]`` = 与 ``GET /v1/identities/{uid}`` 同形状的投影（含 #442 M6 的
        可见 ``attributes`` 与 0.7.3 起的恒定键 ``last_seen_at_ms`` —— 共享 active 项目
        的读者拿得到值，可见性见 §6.4.4）+ ``project_role``（当前有效
        成员角色）。分页以 ``project_members`` 的既有 keyset 为主游标（排除已撤销成员），
        整窗一次批量投影（查询次数不随条目数增长）；扫描上限
        ``reads.IDENTITY_ENUM_SCAN_MAX`` 行 / 请求，过滤命中率低时页可能不足 ``limit``
        并带 ``next_cursor``。
        """
        limit, cursor = _paging_params(query, extra=("kind", "status"))
        kind = _single(query, "kind").strip().lower()
        if kind and kind not in PROJECT_IDENTITY_KINDS:
            raise errors.invalid_argument(
                "invalid_kind", param="kind", allowed=list(PROJECT_IDENTITY_KINDS)
            )
        from shepherd import identity_store as id_store

        status = _single(query, "status").strip().lower()
        if status and status not in id_store.STATUSES:
            raise errors.invalid_argument(
                "invalid_status", param="status", allowed=list(id_store.STATUSES)
            )
        payload = reads.list_project_identities(
            conn,
            project_id,
            viewer_uid=who.uid,
            kind=kind,
            status=status,
            limit=limit,
            cursor=cursor,
            secret=self.config.cursor_secret,
            projector=lambda uids: self._identity_projections(
                uids, caller_uid=who.uid, caller_kind=who.kind
            ),
        )
        return _json(200, payload)

    # ── #128 项目成员写操作（PUT / DELETE）─────────────────────────────

    def _member_expected_revision(
        self, request: WriteRequest, body: dict[str, Any]
    ) -> int:
        """解析条件版本：If-Match 或 body expected_revision（至少一个）。"""
        if request.if_match and request.expected_revision is None:
            raise errors.invalid_argument("if_match_invalid", header="If-Match")
        header_rev = request.expected_revision if request.if_match else None
        if header_rev is not None and header_rev < 0:
            raise errors.invalid_argument("if_match_invalid", header="If-Match")
        body_rev = (
            _optional_int(body, "expected_revision")
            if "expected_revision" in body
            else None
        )
        if body_rev is not None and body_rev < 0:
            raise errors.invalid_argument(
                "expected_revision_invalid", field="expected_revision"
            )
        if body_rev is not None and header_rev is not None and body_rev != header_rev:
            raise errors.invalid_argument(
                "expected_revision_mismatch", field="expected_revision"
            )
        expected = body_rev if body_rev is not None else header_rev
        if expected is None:
            raise errors.invalid_argument("expected_revision_required")
        return expected

    def _put_project_member(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """PUT /v1/projects/{projectId}/members/{subjectUid}。"""
        body = dict(request.body or {})
        extra = sorted(set(body) - {"role", "reason", "expected_revision"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        for name in ("role", "reason", "expected_revision"):
            if name in body and body[name] is None:
                raise errors.invalid_argument("null_not_allowed", field=name)
        if not request.idempotency_key:
            raise errors.ApiError(
                code=errors.CODE_IDEMPOTENCY_KEY_REQUIRED,
                http_status=400,
                details={"reason": "idempotency_key_required"},
            )
        role_text = _require_text(body, "role").lower()
        reason_text = _optional_text(body, "reason")
        expected = self._member_expected_revision(request, body)
        project_id = request.path_params.get("projectId", "")
        subject_uid = request.path_params.get("subjectUid", "")
        result = flow_commands.put_project_member(
            credential,
            project_id=project_id,
            subject_uid=subject_uid,
            role=role_text,
            reason=reason_text,
            expected_revision=expected,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            approval_response = self._maybe_owner_action_approval(
                request,
                credential,
                result,
                action="project:member_manage",
                project_id=project_id,
                payload={
                    "operation": "put",
                    "subject_uid": subject_uid,
                    "role": role_text,
                    "reason": reason_text,
                    "expected_revision": expected,
                },
            )
            if approval_response is not None:
                return approval_response
            return self._command_result(request, credential, result, ())
        data = dict(result.data)
        payload = {name: data[name] for name in _MEMBER_FIELDS if name in data}
        headers = {}
        if data.get("revision") is not None:
            headers["ETag"] = '"rev=' + str(data["revision"]) + '"'
        return _json(int(result.http_status or 200), payload, headers=headers)

    def _delete_project_member(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """DELETE /v1/projects/{projectId}/members/{subjectUid}。"""
        body = dict(request.body or {})
        extra = sorted(set(body) - {"reason", "expected_revision"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        for name in ("reason", "expected_revision"):
            if name in body and body[name] is None:
                raise errors.invalid_argument("null_not_allowed", field=name)
        if not request.idempotency_key:
            raise errors.ApiError(
                code=errors.CODE_IDEMPOTENCY_KEY_REQUIRED,
                http_status=400,
                details={"reason": "idempotency_key_required"},
            )
        reason_text = _require_text(body, "reason")
        expected = self._member_expected_revision(request, body)
        project_id = request.path_params.get("projectId", "")
        subject_uid = request.path_params.get("subjectUid", "")
        result = flow_commands.delete_project_member(
            credential,
            project_id=project_id,
            subject_uid=subject_uid,
            reason=reason_text,
            expected_revision=expected,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            approval_response = self._maybe_owner_action_approval(
                request,
                credential,
                result,
                action="project:member_manage",
                project_id=project_id,
                payload={
                    "operation": "delete",
                    "subject_uid": subject_uid,
                    "reason": reason_text,
                    "expected_revision": expected,
                },
            )
            if approval_response is not None:
                return approval_response
            return self._command_result(request, credential, result, ())
        data = dict(result.data)
        payload = {name: data[name] for name in _MEMBER_REVOKE_FIELDS if name in data}
        return _json(int(result.http_status or 200), payload)

    # ── 0.5.0 · #317 4B · 内核事件订阅写操作（只存策略）──────────────────

    def _create_subscription(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/projects/{projectId}/subscriptions``（201）。

        body：``subscriber_uid``（必填）、``event_types``（必填数组）、``filters``
        （可选对象）、``mode``（可选，缺省 ``notify``）。校验 / 权限 / 落库 / 事件全在
        命令层（:func:`shepherd.flow.commands.create_subscription`）：形状与值 ⇒ 400
        （``invalid_event_types`` / ``invalid_filters`` / ``invalid_argument``）；
        订户不是项目成员 ⇒ 403 ``subscription_access_denied``；wake 的人类订户 ⇒ 400
        ``wake_requires_agent``；wake 的非 owner 操作者 ⇒ 403 ``wake_owner_required``。
        """
        body = dict(request.body or {})
        extra = sorted(
            set(body) - {"subscriber_uid", "event_types", "filters", "mode"}
        )
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        for name in ("subscriber_uid", "mode"):
            if name in body and body[name] is None:
                raise errors.invalid_argument("null_not_allowed", field=name)
        if not request.idempotency_key:
            raise errors.invalid_argument(
                "idempotency_key_required", header="Idempotency-Key"
            )
        subscriber_uid = _require_text(body, "subscriber_uid")
        optional: dict[str, Any] = {}
        if "filters" in body:
            optional["filters"] = body["filters"]
        result = flow_commands.create_subscription(
            credential,
            project_id=request.path_params.get("projectId", ""),
            subscriber_uid=subscriber_uid,
            event_types=body.get("event_types"),
            mode=body.get("mode"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            **optional,
        )
        return self._command_result(
            request, credential, result, flow_subscriptions.SUBSCRIPTION_FIELDS
        )

    def _update_subscription(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/projects/{projectId}/subscriptions/{subscriptionId}``（200）。

        只允许改 ``event_types`` / ``filters``（至少一项）；``mode`` /
        ``subscriber_uid`` / ``project_id`` 在本体里显式出现 ⇒ 400
        ``subscription_mode_immutable``（要换就删了重建，避免未经 owner 重授权就
        把一条 notify 改成 wake）。
        """
        body = dict(request.body or {})
        immutable = [
            name for name in ("mode", "subscriber_uid", "project_id") if name in body
        ]
        if immutable:
            raise errors.ApiError(
                code=errors.CODE_SUBSCRIPTION_MODE_IMMUTABLE,
                http_status=400,
                details={"reason": "immutable_field", "field": immutable[0]},
            )
        extra = sorted(set(body) - {"event_types", "filters"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        if not request.idempotency_key:
            raise errors.invalid_argument(
                "idempotency_key_required", header="Idempotency-Key"
            )
        optional: dict[str, Any] = {}
        if "event_types" in body:
            optional["event_types"] = body["event_types"]
        if "filters" in body:
            optional["filters"] = body["filters"]
        result = flow_commands.update_subscription(
            credential,
            project_id=request.path_params.get("projectId", ""),
            subscription_id=request.path_params.get("subscriptionId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
            **optional,
        )
        return self._command_result(
            request, credential, result, flow_subscriptions.SUBSCRIPTION_FIELDS
        )

    def _subscription_lifecycle(
        self,
        request: WriteRequest,
        credential: flow_subjects.Credential,
        command_name: str,
    ) -> flow_commands.CommandResult:
        """pause / resume / reset-cursor 三条无 body 的订阅动作的命令结果。

        三者都不收请求体字段（空对象或缺省）。命令层判权限（含 wake 的 owner
        判定）并写对应事件；``reset-cursor`` 由命令层做 ``epoch += 1`` 并带
        ``after_event_id``。这里只做校验与命令调用，**不**翻译成响应 ——
        记账点 ``_command_result`` 必须由各写 handler 自己走（见
        ``test_every_registered_write_handler_goes_through_the_audited_path``）。
        """
        body = dict(request.body or {})
        if body:
            raise errors.invalid_argument("unknown_body_field", field=sorted(body)[0])
        if not request.idempotency_key:
            raise errors.invalid_argument(
                "idempotency_key_required", header="Idempotency-Key"
            )
        command = getattr(flow_commands, command_name)
        return command(
            credential,
            project_id=request.path_params.get("projectId", ""),
            subscription_id=request.path_params.get("subscriptionId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )

    def _pause_subscription(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        result = self._subscription_lifecycle(
            request, credential, "pause_subscription"
        )
        return self._command_result(
            request, credential, result, flow_subscriptions.SUBSCRIPTION_FIELDS
        )

    def _resume_subscription(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        result = self._subscription_lifecycle(
            request, credential, "resume_subscription"
        )
        return self._command_result(
            request, credential, result, flow_subscriptions.SUBSCRIPTION_FIELDS
        )

    def _reset_subscription_cursor(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        result = self._subscription_lifecycle(
            request, credential, "reset_subscription_cursor"
        )
        return self._command_result(
            request, credential, result, flow_subscriptions.SUBSCRIPTION_FIELDS
        )

    def _delete_subscription(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``DELETE /v1/projects/{projectId}/subscriptions/{subscriptionId}``。

        物理删订阅行（事件账本保留）；回执只给 ``id`` / ``project_id`` /
        ``deleted``。删后再读 / 再操作 ⇒ 404 ``subscription_not_found``。
        """
        body = dict(request.body or {})
        if body:
            raise errors.invalid_argument("unknown_body_field", field=sorted(body)[0])
        if not request.idempotency_key:
            raise errors.invalid_argument(
                "idempotency_key_required", header="Idempotency-Key"
            )
        result = flow_commands.delete_subscription(
            credential,
            project_id=request.path_params.get("projectId", ""),
            subscription_id=request.path_params.get("subscriptionId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(
            request, credential, result, ("id", "project_id", "deleted")
        )

    # ── 写操作（删除项目）──────────────────────────────────────────────

    def _delete_project(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``DELETE /v1/projects/{projectId}`` —— 删除空项目（owner）。

        前置条件由命令层判定：项目内不能有未删除 Issue（软删的不算，但会在删项目时
        一并物理清理）。body 只有 ``reason``，避免把这条路由变成通用项目更新口。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - {"reason"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        reason_text = _require_text(body, "reason")
        result = flow_commands.delete_project(
            credential,
            project_id=request.path_params.get("projectId", ""),
            reason=reason_text,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            approval_response = self._maybe_owner_action_approval(
                request,
                credential,
                result,
                action="project:delete",
                project_id=request.path_params.get("projectId", ""),
                payload={"reason": reason_text},
            )
            if approval_response is not None:
                return approval_response
        return self._command_result(
            request,
            credential,
            result,
            (
                "project_id",
                "deleted",
                "deleted_issue_count",
                "deleted_version_count",
                "deleted_member_count",
                "remaining_issue_count",
            ),
        )

    # ── 写操作（批量删除项目内 Issue）──────────────────────────────────

    def _batch_delete_issues(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/projects/{projectId}/issues/batch-delete`` —— 清理项目 Issue。

        两种互斥模式：显式 ``issue_ids``（最多 200 条）或 ``all=true``（必须带
        ``expected_count`` 做快照校验）。响应同时给出删除数与本项目剩余未删数，
        让前端能直接判断「项目是否已经可以删」。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - {"issue_ids", "all", "expected_count", "reason"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        raw_ids = body.get("issue_ids", [])
        if raw_ids is None:
            raw_ids = []
        if not isinstance(raw_ids, list):
            raise errors.invalid_argument("issue_ids_not_array", field="issue_ids")
        issue_ids: list[str] = []
        for item in raw_ids:
            if not isinstance(item, str):
                raise errors.invalid_argument("issue_ids_not_string", field="issue_ids")
            issue_ids.append(item)
        all_issues = _optional_bool(body, "all")
        expected_count = _optional_int(body, "expected_count")
        reason_text = _require_text(body, "reason")
        result = flow_commands.batch_delete_issues(
            credential,
            project_id=request.path_params.get("projectId", ""),
            issue_ids=issue_ids,
            all_issues=all_issues,
            expected_count=expected_count,
            reason=reason_text,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        if not result.ok:
            approval_response = self._maybe_owner_action_approval(
                request,
                credential,
                result,
                action="issue:delete",
                project_id=request.path_params.get("projectId", ""),
                payload={
                    "issue_ids": issue_ids,
                    "all": bool(all_issues),
                    "expected_count": expected_count,
                    "reason": reason_text,
                },
            )
            if approval_response is not None:
                return approval_response
        return self._command_result(
            request,
            credential,
            result,
            (
                "project_id",
                "deleted",
                "deleted_count",
                "skipped",
                "remaining_count",
            ),
        )

    # ── 写操作（项目版本 target version）────────────────────────────────

    def _create_version(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/projects/{projectId}/versions`` —— 建项目版本（201）。"""
        body = dict(request.body or {})
        extra = sorted(
            set(body)
            - {
                "name",
                "semantic_version",
                "description",
                "owner_uid",
                "starts_at_ms",
                "ends_at_ms",
            }
        )
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.create_version(
            credential,
            project_id=request.path_params.get("projectId", ""),
            name=_require_text(body, "name"),
            semantic_version=_optional_text(body, "semantic_version"),
            description=_optional_text(body, "description"),
            owner_uid=_optional_text(body, "owner_uid"),
            starts_at_ms=_optional_int(body, "starts_at_ms"),
            ends_at_ms=_optional_int(body, "ends_at_ms"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("version", "changed"))

    def _update_version(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/projects/{projectId}/versions/{versionId}``。"""
        body = dict(request.body or {})
        allowed = {
            "name",
            "semantic_version",
            "description",
            "owner_uid",
            "starts_at_ms",
            "ends_at_ms",
        }
        if "released_at_ms" in body:
            # 发布信息不再是 PATCH 可写字段：必须走 POST .../release（有守卫 + 留痕）
            raise errors.invalid_argument(
                "released_at_field_forbidden",
                field="released_at_ms",
                action="POST /v1/projects/{projectId}/versions/{versionId}/release",
            )
        extra = sorted(set(body) - allowed)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.update_version(
            credential,
            project_id=request.path_params.get("projectId", ""),
            version_id=request.path_params.get("versionId", ""),
            name=_require_text(body, "name") if "name" in body else None,
            semantic_version=(
                _optional_text(body, "semantic_version")
                if "semantic_version" in body
                else None
            ),
            description=_optional_text(body, "description") if "description" in body else None,
            owner_uid=_optional_text(body, "owner_uid") if "owner_uid" in body else None,
            starts_at_ms=_optional_int(body, "starts_at_ms"),
            ends_at_ms=_optional_int(body, "ends_at_ms"),
            clear_starts_at_ms=(
                "starts_at_ms" in body and body.get("starts_at_ms") is None
            ),
            clear_ends_at_ms="ends_at_ms" in body and body.get("ends_at_ms") is None,
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("version", "changed"))

    def _release_version(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../versions/{versionId}/release`` —— 受守卫的发布动作。"""
        body = dict(request.body or {})
        extra = sorted(set(body) - {"force", "reason"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.release_version(
            credential,
            project_id=request.path_params.get("projectId", ""),
            version_id=request.path_params.get("versionId", ""),
            force=_optional_bool(body, "force"),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("version", "changed"))

    def _start_version(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../versions/{versionId}/start`` —— planned → current。"""
        result = flow_commands.start_version(
            credential,
            project_id=request.path_params.get("projectId", ""),
            version_id=request.path_params.get("versionId", ""),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("version", "changed"))

    def _archive_version(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../versions/{versionId}/archive`` —— 归档；有未完成 Issue 需 force。"""
        body = dict(request.body or {})
        extra = sorted(set(body) - {"force", "reason"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.archive_version(
            credential,
            project_id=request.path_params.get("projectId", ""),
            version_id=request.path_params.get("versionId", ""),
            force=_optional_bool(body, "force"),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("version", "changed"))

    def _set_target_version(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PUT /v1/issues/{issueId}/target-version``。"""
        body = dict(request.body or {})
        extra = sorted(set(body) - {"version_id"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.set_target_version(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            version_id=_require_text(body, "version_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(
            request, credential, result, ("issue_id", "target_version", "changed")
        )

    def _clear_target_version(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``DELETE /v1/issues/{issueId}/target-version``。"""
        result = flow_commands.clear_target_version(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(
            request, credential, result, ("issue_id", "target_version", "changed")
        )

    # ── 写操作（项目 Sprint · 0.7.2 · 迁移 070 · §8.4 / §8.5）────────────

    def _require_sprint_if_match(self, request: WriteRequest) -> None:
        """PATCH / start / close 的 ``If-Match`` 必填（乐观锁，§8.5）。

        缺头 ⇒ 400 ``if_match_required``；头在、形状不合约 ⇒ 400 ``if_match_invalid``
        （不当作 rev=0 —— 那会把「没看懂」变成「按旧版本覆盖」）。
        """
        if not request.if_match:
            raise errors.invalid_argument("if_match_required", header="If-Match")
        if request.expected_revision is None:
            raise errors.invalid_argument("if_match_invalid", header="If-Match")

    def _create_sprint(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/projects/{projectId}/sprints`` —— 建 Sprint（201，一律 planned）。

        body 闭集 ``{name, goal, starts_at_ms, ends_at_ms}``；未知字段 ⇒ 400
        ``unknown_body_field``。权限 ``sprint:manage`` / 重名 / 时间窗 / 项目开关全在
        命令层（:func:`shepherd.flow.commands.create_sprint`）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - {"name", "goal", "starts_at_ms", "ends_at_ms"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.create_sprint(
            credential,
            project_id=request.path_params.get("projectId", ""),
            name=_require_text(body, "name"),
            goal=_optional_text(body, "goal"),
            starts_at_ms=_optional_int(body, "starts_at_ms"),
            ends_at_ms=_optional_int(body, "ends_at_ms"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("sprint", "changed"))

    def _update_sprint(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PATCH /v1/projects/{projectId}/sprints/{sprintId}`` —— 改计划字段。

        只认 ``name`` / ``goal`` / ``starts_at_ms`` / ``ends_at_ms`` /
        ``clear_starts_at_ms`` / ``clear_ends_at_ms``；``state`` / ``closed_at_ms`` /
        ``closed_by`` / ``close_reason`` 等未知字段 ⇒ 400 ``unknown_body_field``。
        ``If-Match`` 必填（乐观锁，不符当前 ``revision`` ⇒ 409 ``sprint_conflict``）；
        ``closed`` 的 Sprint 只读 ⇒ 409 ``sprint_closed``。
        """
        body = dict(request.body or {})
        allowed = {
            "name",
            "goal",
            "starts_at_ms",
            "ends_at_ms",
            "clear_starts_at_ms",
            "clear_ends_at_ms",
        }
        extra = sorted(set(body) - allowed)
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        self._require_sprint_if_match(request)
        result = flow_commands.update_sprint(
            credential,
            project_id=request.path_params.get("projectId", ""),
            sprint_id=request.path_params.get("sprintId", ""),
            name=_require_text(body, "name") if "name" in body else None,
            goal=_optional_text(body, "goal") if "goal" in body else None,
            starts_at_ms=_optional_int(body, "starts_at_ms"),
            ends_at_ms=_optional_int(body, "ends_at_ms"),
            clear_starts_at_ms=_optional_bool(body, "clear_starts_at_ms"),
            clear_ends_at_ms=_optional_bool(body, "clear_ends_at_ms"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("sprint", "changed"))

    def _start_sprint(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../sprints/{sprintId}/start`` —— ``planned -> active``（唯一 active）。

        ``If-Match`` 必填（乐观锁）；已 active ⇒ 200 ``changed=false``；
        同项目已有别的 active ⇒ 409 ``sprint_state_conflict``（``details.current_sprint_id``）。
        """
        self._require_sprint_if_match(request)
        result = flow_commands.start_sprint(
            credential,
            project_id=request.path_params.get("projectId", ""),
            sprint_id=request.path_params.get("sprintId", ""),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("sprint", "changed"))

    def _close_sprint(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST .../sprints/{sprintId}/close`` —— 关闭（时间窗收口，不是发布 / 归档）。

        body 可选闭集 ``{force, reason}``；有未完成成员且未 ``force`` ⇒ 409
        ``sprint_has_open_issues``；``force=true`` 必须带非空 ``reason``（否则 400
        ``close_reason_required``）。``If-Match`` 必填（乐观锁）；已 closed ⇒ 200
        ``changed=false``（保留首次关闭事实）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - {"force", "reason"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        self._require_sprint_if_match(request)
        result = flow_commands.close_sprint(
            credential,
            project_id=request.path_params.get("projectId", ""),
            sprint_id=request.path_params.get("sprintId", ""),
            force=_optional_bool(body, "force"),
            reason=_optional_text(body, "reason"),
            expected_revision=request.expected_revision,
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(request, credential, result, ("sprint", "changed"))

    def _set_sprint(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``PUT /v1/issues/{issueId}/sprint`` —— 把 Issue 归到某个 Sprint（§8.4）。

        body 闭集 ``{sprint_id}``；按 **Issue 所属项目**查 Sprint（跨项目 / 不存在 ⇒
        404 ``sprint_not_found``，不泄露别的项目是否有这个 Sprint）。
        """
        body = dict(request.body or {})
        extra = sorted(set(body) - {"sprint_id"})
        if extra:
            raise errors.invalid_argument("unknown_body_field", field=extra[0])
        result = flow_commands.set_issue_sprint(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            sprint_id=_require_text(body, "sprint_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(
            request, credential, result, ("issue_id", "sprint", "changed")
        )

    def _clear_sprint(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``DELETE /v1/issues/{issueId}/sprint`` —— 清空 Issue 的 Sprint 归属。

        没有有效成员 ⇒ 200 ``changed=false``；否则写 ``removed_at_ms`` / ``removed_by``
        并写 ``issue.sprint_changed``（``to`` 为空串）。已关闭 Sprint 的成员关系仍可清空。
        """
        result = flow_commands.clear_issue_sprint(
            credential,
            issue_id=request.path_params.get("issueId", ""),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            path=self.config.resolved_db_path(),
        )
        return self._command_result(
            request, credential, result, ("issue_id", "sprint", "changed")
        )

    # ── 拒绝与审计 ──────────────────────────────────────────────────────

    # ── 0.3.0 · S2f · Story 解绑 / 归档切换守卫 ───────────────────────────

    def _story_switch_request(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/stories/{storyId}/switch-request`` —— 切换守卫入口。"""
        body = dict(request.body or {})
        allowed = ("session_id", "reason", "actor_run_id", "branch_id")
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_body_field", field=unknown[0])
        result = flow_commands.request_story_switch(
            credential,
            story_id=request.path_params.get("storyId", ""),
            session_id=_require_text(body, "session_id"),
            reason=_optional_text(body, "reason"),
            actor_run_id=_optional_text(body, "actor_run_id"),
            branch_id=_optional_text(body, "branch_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            runtime_path=self.config.resolved_runtime_db_path(),
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _STORY_SWITCH_REQUEST_FIELDS
        )

    def _story_switch_decision(
        self, request: WriteRequest, credential: flow_subjects.Credential
    ) -> Response:
        """``POST /v1/stories/{storyId}/switch-decision`` —— Solo 切换决策。"""
        body = dict(request.body or {})
        allowed = (
            "session_id",
            "choice",
            "reason",
            "confirm_archive",
            "actor_run_id",
            "branch_id",
        )
        unknown = sorted(set(body) - set(allowed))
        if unknown:
            raise errors.invalid_argument("unknown_body_field", field=unknown[0])
        result = flow_commands.decide_story_switch(
            credential,
            story_id=request.path_params.get("storyId", ""),
            session_id=_require_text(body, "session_id"),
            choice=_require_text(body, "choice"),
            reason=_optional_text(body, "reason"),
            confirm_archive=_optional_bool(body, "confirm_archive"),
            actor_run_id=_optional_text(body, "actor_run_id"),
            branch_id=_optional_text(body, "branch_id"),
            request_id=request.request_id,
            idempotency_key=request.idempotency_key,
            runtime_path=self.config.resolved_runtime_db_path(),
            path=self.config.resolved_db_path(),
            now_ms=self._now(),
        )
        return self._command_result(
            request, credential, result, _STORY_SWITCH_DECISION_FIELDS
        )

    def _command_result(
        self,
        request: WriteRequest,
        credential: flow_subjects.Credential,
        result: flow_commands.CommandResult,
        fields: tuple[str, ...],
    ) -> Response:
        """命令结果 ⇒ 响应；失败时**写侧的项目级拒绝**在这里落一条审计。

        🔴 写侧原来只有映射（``_command_error``）没有账本：非成员 claim / delivery /
        verdict / reassign … 对外统一 404，``api_audit.db`` 零行 ⇒ 运维分不清
        「打错 id」与「在探别人的项目」（设计 §4.3「每次拒绝都要说明是哪一级失败」
        在写侧不成立）。读侧的记账点在 `_authenticate_project` /
        `_ensure_project_visible` / `_deny_story`，写侧不经过它们 ——
        所以这里是**唯一**一条写侧记账路，不会与读侧重复记两次。

        只记「项目级拒绝」这一族（404 ``project_hidden`` / ``story_hidden`` 与
        403 ``forbidden_role``，都带 ``audit_details.reason``）；其余 403/409 是
        业务冲突（不是项目身份/角色问题），不进拒绝账本。
        """
        if result.ok:
            return _command_response(result, fields)
        error = _command_error(result)
        _record_write_denial(
            error,
            request,
            actor_uid=_credential_actor_uid(credential),
            audit_path=self.config.resolved_audit_path(),
        )
        raise error

    def _ensure_project_visible(
        self,
        conn: sqlite3.Connection,
        project_id: str,
        who: auth.Authenticated,
        path: str,
        request_id: str,
    ) -> None:
        """项目不可见 ⇒ 404（响应体与「不存在」逐字相同）+ 审计 403。

        ⚠️ 读侧的动作都是 reporter 级（``ACTION_STORY_READ``），任何成员都过，
        所以下面的 ``forbidden_role`` 这一格**今天到不了**。将来若出现门槛更高的
        读接口，这里要跟写侧一样拆成 403 ``forbidden_role``（见
        :func:`errors.forbidden_role`）—— 成员角色不足**不是**「项目不可见」。
        """
        role = reads.role_in_project(conn, who.uid, project_id)
        allowed = set(reads.roles_at_least(reads.ACTION_ISSUE_READ))
        if role and role in allowed:
            return
        exists = conn.execute("SELECT 1 FROM projects WHERE id = ?", (project_id,)).fetchone()
        reason = "forbidden_role" if role else ("forbidden_project" if exists else "project_not_found")
        if exists:
            audit_sink.record_denial(
                action="read.denied",
                resource_type="project",
                resource_id=project_id,
                actor_uid=_audit_actor_uid(who),
                project_id=project_id,
                request_id=request_id,
                code=reason,
                endpoint=path,
                http_status=404,
                audit_status=403,
                level="project_authorized",
                path=self.config.resolved_audit_path(),
            )
        raise errors.project_hidden(reason)

    def _deny_if_story_hidden(
        self,
        conn: sqlite3.Connection,
        story_id: str,
        who: auth.Authenticated,
        path: str,
        request_id: str,
    ) -> None:
        if reads.get_issue(conn, story_id, who.uid) is None:
            self._deny_story(conn, story_id, who, path, request_id)

    def _deny_story(
        self,
        conn: sqlite3.Connection,
        story_id: str,
        who: auth.Authenticated,
        path: str,
        request_id: str,
    ) -> None:
        """Story 不可见 ⇒ 404；真实原因（无权 / 无项目 / 不存在）只进审计。

        不存在 ⇒ **不写审计**（没有拒绝发生，只是没有东西）；其余三种都记一条 403。
        """
        project_id = reads.project_of_story(conn, story_id)
        if not reads.issue_exists(conn, story_id):
            reason = "story_not_found"
        elif not project_id:
            reason = "story_unbound_to_project"
        else:
            role = reads.role_in_project(conn, who.uid, project_id)
            if role:
                reason = "forbidden_role"
            else:
                reason = "forbidden_project"
        if reason != "story_not_found":
            audit_sink.record_denial(
                action="read.denied",
                resource_type="issue",
                resource_id=story_id,
                actor_uid=_audit_actor_uid(who),
                project_id=project_id,
                request_id=request_id,
                code=reason,
                endpoint=path,
                http_status=404,
                audit_status=403,
                level="project_authorized",
                path=self.config.resolved_audit_path(),
            )
        raise errors.story_hidden(reason)


# ── 参数策略 ─────────────────────────────────────────────────────────────

def _normalize_path(path: str) -> str:
    cleaned = str(path or "/")
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip("/")
    return cleaned or "/"


def _single(query: dict[str, list[str]], name: str) -> str:
    values = query.get(name) or []
    if not values:
        return ""
    if len(values) > 1:
        raise errors.invalid_argument("repeated_parameter", param=name)
    return str(values[0] or "")


def _reject_unknown(
    query: dict[str, list[str]],
    allowed: tuple[str, ...],
    *,
    prefixes: tuple[str, ...] = (),
) -> None:
    """白名单之外的参数一律 400（含 ``offset``）—— 静默忽略等于偷偷支持。

    ``prefixes``：**前缀规则**（0.7.1 · #260 M5 · §4.2）。``field.`` 前缀的参数不按
    「未知参数」拒，交给字段过滤器校验（未知后缀 / 非法 key / 未知字段在那里出稳定
    400）；非 ``field.`` 的未知参数照旧拒。
    """
    try:
        pagination.reject_offset(query)
    except pagination.PageError as exc:
        raise errors.offset_not_supported() from exc
    for name in query:
        if name in allowed:
            continue
        if prefixes and isinstance(name, str) and name.startswith(prefixes):
            continue
        if name in FORBIDDEN_PARAMS:
            raise errors.invalid_argument("client_supplied_identity", param=name)
        raise errors.invalid_argument("unknown_parameter", param=name)


def _include_revoked(query: dict[str, list[str]]) -> bool:
    """``?include_revoked=`` 只认 ``true`` / ``false``（大小写不敏感），缺省 ``False``。

    🔴 其他值（含空串）一律 400 ``invalid_include_revoked``：把它当默认值静默放过，
    客户端会以为过滤生效了 —— 读出来的是**全部**，不是他要的那一半。
    """
    if not query.get("include_revoked"):
        return False
    raw = _single(query, "include_revoked").strip().lower()
    if raw in ("true", "false"):
        return raw == "true"
    raise errors.invalid_argument(errors.REASON_INVALID_INCLUDE_REVOKED, param="include_revoked")


def _paging_params(
    query: dict[str, list[str]],
    *,
    extra: tuple[str, ...] = (),
    prefixes: tuple[str, ...] = (),
) -> tuple[str, str]:
    """列表接口的公共参数：**只有** ``limit`` / ``cursor``（没有 offset、没有身份参数）。

    🔴 这里只放「所有列表共享且契约里真的声明了」的参数。业务过滤参数（``status`` /
    ``type`` / ``target_version_id`` / ``business_line_key`` …）一律由**端点自己**在
    ``extra`` 里声明 —— 放进公共层就是两头错：端点漏声明自己的过滤参数（带过滤就 400），
    同时别的列表会静默吞下与它无关的键（静默忽略等于偷偷支持）。
    ``extra``：该列表自己的附加参数（如 0.7.1 · #260 M3 Issue 列表的 ``include=fields``、
    M5 的 ``sort``）—— 白名单仍是单张表，调用点只追加自己认识的键。
    ``prefixes``：前缀规则白名单（M5：``field.`` 交给字段过滤器校验，不按未知参数拒）。
    """
    _reject_unknown(query, ("limit", "cursor", *extra), prefixes=prefixes)
    limit = _single(query, "limit") or pagination.LIMIT_DEFAULT
    cursor = _single(query, "cursor")
    return limit, cursor


def _request_id(headers: Mapping[str, str] | None) -> str:
    """沿用客户端的 ``X-Request-Id``（可读、限制长度与字符集），否则生成一个。"""
    raw = _header(headers, "x-request-id")
    if raw and len(raw) <= 128 and re.fullmatch(r"[A-Za-z0-9_.:\-]+", raw):
        return raw
    return uuid.uuid4().hex


def _query_bool(query: dict[str, list[str]], name: str, default: bool) -> bool:
    """读侧布尔参数：缺省取 ``default``；只认 ``true`` / ``false`` / ``1`` / ``0``。"""
    values = query.get(name)
    if not values:
        return default
    raw = _single(query, name).strip().lower()
    if raw in ("true", "1"):
        return True
    if raw in ("false", "0"):
        return False
    raise errors.invalid_argument(f"invalid_{name}", param=name)


def _query_int(
    query: dict[str, list[str]], name: str, default: int, *, low: int, high: int
) -> int:
    """读侧整型参数：缺省取 ``default``；非整数 / 越界一律 400（不静默夹紧）。"""
    raw = _single(query, name).strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise errors.invalid_argument(f"invalid_{name}", param=name) from exc
    if value < low or value > high:
        raise errors.invalid_argument(f"{name}_out_of_range", param=name)
    return value


def _agent_run_wait(
    conn: sqlite3.Connection,
    who: auth.Authenticated,
    run_id: str,
    timeout_ms: int,
    poll_ms: int,
) -> Response:
    """``GET /v1/agent-runs/{runId}/wait`` —— 长轮询等待 run 到终态 / 可操作 waiting。

    每 ``poll_ms`` 重新读一次 run；到终态（``succeeded`` / ``failed`` / ``cancelled``）
    或可操作 waiting（``needs_input`` / ``approval`` / ``budget_exhausted``）立即返回，
    否则到 ``timeout_ms`` 返回 ``timed_out=true``。owner 隔离：不可见 ⇒ 404。
    """
    started = time.monotonic()
    deadline = started + (timeout_ms / 1000.0)
    while True:
        payload = reads.get_agent_run(conn, run_id, who.uid)
        if payload is None:
            raise errors.ApiError(code=errors.CODE_AGENT_RUN_NOT_FOUND, http_status=404)
        run = payload.get("run") or {}
        status = str(run.get("status") or "")
        reason = str(run.get("waiting_reason") or "")
        terminal = status in branch_store.RUN_TERMINAL_STATUSES
        actionable = wake_inbox.is_wake_state(status, reason)
        now = time.monotonic()
        if terminal or actionable:
            timed_out = False
            return _json(
                200,
                {
                    "run": run,
                    "status": status,
                    "waiting_reason": reason,
                    "terminal": terminal,
                    "actionable": actionable,
                    "timed_out": timed_out,
                    "waited_ms": int((now - started) * 1000),
                    "wake_pending_count": branch_store.count_pending_wake(conn, run_id),
                },
            )
        if now >= deadline:
            return _json(
                200,
                {
                    "run": run,
                    "status": status,
                    "waiting_reason": reason,
                    "terminal": False,
                    "actionable": False,
                    "timed_out": True,
                    "waited_ms": int((now - started) * 1000),
                    "wake_pending_count": branch_store.count_pending_wake(conn, run_id),
                },
            )
        time.sleep(min(poll_ms / 1000.0, max(0.0, deadline - now)))


# ── 写侧骨架：路由匹配 / 传输解析 / 契约覆盖 ────────────────────────────

def _match(
    routes: tuple[RouteSpec, ...], method: str, path: str
) -> tuple[RouteSpec, dict[str, str]] | None:
    """按「方法 + 模板」找路由，返回 (spec, 路径参数)。"""
    for spec in routes:
        if spec.method != method:
            continue
        found = spec.pattern.match(path)
        if found is not None:
            names = spec.param_names
            return spec, {name: found.group(index) for index, name in enumerate(names, start=1)}
    return None


def _match_any_method(routes: tuple[RouteSpec, ...], path: str) -> RouteSpec | None:
    for spec in routes:
        if spec.pattern.match(path) is not None:
            return spec
    return None


def _unrouted(method: str, path: str) -> errors.ApiError:
    """路由不成立：路径在表里 ⇒ 405（方法不对），全不认识 ⇒ 404（不泄露存在性）。"""
    conflict = _match_any_method(_ROUTES, path)
    if conflict is not None:
        return errors.method_not_allowed(method, read_only=conflict in _READ_ROUTES)
    return errors.ApiError(
        code=errors.CODE_INVALID_ARGUMENT,
        http_status=404,
        details={"reason": "unknown_route"},
    )


def _header(headers: Mapping[str, str] | None, name: str) -> str:
    """大小写不敏感地取一个头（HTTP 头名不区分大小写，不能靠 dict 键）。"""
    target = name.lower()
    for key, value in (headers or {}).items():
        if str(key).lower() == target:
            return str(value or "").strip()
    return ""


def _is_json_content_type(value: str) -> bool:
    """``application/json`` 以及带参数的形态（``…; charset=utf-8``）都算。"""
    return value.split(";")[0].strip().lower() == "application/json"


def _require_json_object(body: bytes) -> dict[str, Any]:
    """请求体必须是**一个 JSON 对象**：语法坏 ⇒ 400，形状不对（数组/标量）⇒ 400。"""
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise errors.invalid_argument("malformed_json_body") from exc
    if not isinstance(parsed, dict):
        raise errors.invalid_argument("json_body_not_object")
    return parsed


def _enrollment_rejected(exc: Exception) -> errors.ApiError:
    """``identity_store.EnrollmentRejected`` ⇒ API 信封（稳定 code，不搬运领域文案）。"""
    code = str(getattr(exc, "code", "") or "")
    mapping: dict[str, tuple[str, int]] = {
        "mapping_revoked": (errors.CODE_ENROLLMENT_MAPPING_REVOKED, 403),
        "not_agent": (errors.CODE_ENROLLMENT_NOT_AGENT, 403),
        "disabled": (errors.CODE_IDENTITY_DISABLED, 403),
        "handle_conflict": (errors.CODE_ENROLLMENT_HANDLE_CONFLICT, 409),
        "binding_dangling": (errors.CODE_IDENTITY_BINDING_DANGLING, 409),
    }
    entry = mapping.get(code)
    if entry is None:
        return errors.internal_error(f"unmapped_enrollment_code:{code or 'empty'}")
    envelope_code, status = entry
    return errors.ApiError(
        code=envelope_code, http_status=status, details={"reason": code}
    )


def _expected_revision(if_match: str) -> int | None:
    """``If-Match: "rev=7"`` ⇒ ``7``。解析不出就给 ``None`` ⇒ **不做版本校验**。

    「形状不合约」的 ``If-Match`` 不退化成「当作 rev=0」：那会把「没看懂」变成
    「你过期了」，客户端会去重读而不是改请求。``None`` 在这里的语义是「客户端
    没有表达版本意图」。
    """
    found = _IF_MATCH_REV.match((if_match or "").strip())
    return int(found.group("rev")) if found else None


def build_write_request(
    method: str,
    path: str,
    headers: Mapping[str, str] | None,
    body: bytes | None = None,
    *,
    request_id: str = "",
) -> WriteRequest:
    """把一次写请求的**传输层形状**解析成入参对象。

    三条判据：

    - 请求体存在 ⇒ ``Content-Type: application/json``，否则 **415**；
    - 请求体必须是 JSON 对象，语法/形状不对 ⇒ **400**；
    - 契约声明 ``requestBody.required`` 而请求体为空 ⇒ **400** ``missing_body``。

    ``Idempotency-Key`` / ``If-Match`` 照收（后者转成 ``expected_revision``）；
    幂等与版本**语义**由命令服务落实，这里只负责把值原样搬过去。
    """
    matched = _match(_WRITE_ROUTES + _PENDING_READ_ROUTES, method, path)
    if matched is None:
        raise _unrouted(method, path)
    spec, params = matched

    raw = body or b""
    payload: dict[str, Any] | None = None
    if raw:
        content_type = _header(headers, "content-type")
        if not _is_json_content_type(content_type):
            raise errors.unsupported_media_type("content_type")
        payload = _require_json_object(raw)
    elif spec.body_required:
        raise errors.invalid_argument("missing_body")

    if_match = _header(headers, "if-match")
    return WriteRequest(
        operation=spec.handler,
        route=spec.key,
        method=spec.method,
        path=path,
        path_params=params,
        body=payload,
        idempotency_key=_header(headers, "idempotency-key"),
        if_match=if_match,
        expected_revision=_expected_revision(if_match),
        request_id=request_id,
    )


# ── 写操作：入参校验 / 响应投影 / 命令结果翻译 ──────────────────────────

#: #128 成员投影的响应字段（GET / PUT 共用同一形状）
_MEMBER_FIELDS: tuple[str, ...] = (
    "project_id",
    "uid",
    "role",
    "status",
    "revision",
    "granted_by",
    "granted_at_ms",
    "permitted_actions",
    "required_scopes",
    "missing_scopes",
    "permission_hint",
)
_MEMBER_REVOKE_FIELDS: tuple[str, ...] = (
    "project_id",
    "uid",
    "role",
    "status",
    "deleted",
    "revision",
    "revoked_by",
    "reason",
)

#: ``PATCH /v1/issues/{issueId}`` 的 200 schema（``IssueUpdateResult``）：编辑后的四格事实
#: + 版本 + 是否真变了。``changed=false`` 是同值 no-op（revision 不涨、不写事件）。
_ISSUE_UPDATE_FIELDS: tuple[str, ...] = (
    "issue_id",
    "issue_key",
    "title",
    "content",
    "type",
    # 0.7.3 · #268：父工作项回显
    "parent_issue_id",
    # 0.4.0 · #261：Issue 级责任槽位（完成确认人 / Review 判定人 / QA 判定人）
    "verifier_uid",
    "reviewer_uid",
    "qa_uid",
    # 0.4.0 · 卡 8 / #267：业务线分类回显
    "business_line_key",
    "business_line_digest",
    "revision",
    "changed",
)

#: ``PATCH /v1/issues/{issueId}`` 的 **body 白名单**（契约 ``IssueUpdateInput`` 同一张表）。
#: 缺省 = 不改；显式 ``null`` 一律 400（``null_not_allowed``）—— 清空用**空串**（0.4.0 的
#: 责任槽位 / 业务线与 0.7.3 的 ``parent_issue_id`` 都是这个约定）。
_ISSUE_UPDATE_BODY_FIELDS: tuple[str, ...] = (
    "title",
    "content",
    "type",
    # 0.7.3 · #268：父工作项重挂 / 清空
    "parent_issue_id",
    "reason",
    # 0.4.0 · #261：Issue 级责任槽位（维护者档）
    "verifier_uid",
    "reviewer_uid",
    "qa_uid",
    # 0.4.0 · 卡 8 / #267：业务线分类
    "business_line_key",
)

#: 契约 ``components.schemas.Claim`` 的字段。响应**只投影这些** —— 多一个字段就是
#: 一份「实现自己的形状」，按 schema 解析的客户端迟早对不上。
_CLAIM_FIELDS: tuple[str, ...] = (
    "claim_id",
    "task_id",
    # 052（0.4.0 · #246/#283）：任务的可读编号（空串 = 未发号 / 存量行）
    "task_key",
    "fence",
    "lease_expires_at_ms",
    "state",
    "run_token",
    # 0.5.1 · #378：owner 代领时的责任 owner 快照（agent 模式为空串）
    "on_behalf_uid",
)
#: ``DELETE /v1/claims/{claimId}`` 的回执（契约只写了 ``200: ok``，没有 schema）。
_CLAIM_RELEASE_FIELDS: tuple[str, ...] = ("claim_id", "task_id", "reason", "state")
#: 契约 ``components.schemas.Run`` 的字段。
_RUN_FIELDS: tuple[str, ...] = (
    "run_id",
    "task_id",
    "claim_id",
    "fence",
    "branch",
    "workspace_id",
    "state",
    "started_at_ms",
    "heartbeat_at_ms",
    "stop_confirmed_at_ms",
    # 0.5.0（#314 / #315，迁移 058）：可选终态结果字段（旧响应必需字段一字不变）
    "outcome",
    "result_summary",
    "error_code",
)
#: ``POST /v1/runs/{runId}/heartbeat`` 的回执（契约这一小节自己写了 schema，**不是** Run）。
_HEARTBEAT_FIELDS: tuple[str, ...] = (
    "server_time_ms",
    "lease_expires_at_ms",
    "state",
)
#: ``POST /v1/runs/{runId}/stop-request`` 的回执（契约只写 ``200: ok``，没有 schema）。
#: 只回置位事实，**不**带 state 之外的东西：这一小节不改状态机。
_STOP_REQUEST_FIELDS: tuple[str, ...] = (
    "run_id",
    "state",
    "stop_requested_at_ms",
)
#: 契约 ``components.schemas.AgentRun`` 的字段（0.3.0 S1a）。
_AGENT_RUN_FIELDS: tuple[str, ...] = (
    "run_id",
    "kind",
    "trigger_kind",
    "mode",
    "parent_run_id",
    "root_run_id",
    "depth",
    "spawn_key",
    "owner_profile",
    "owner_uid",
    "project_id",
    "source_job_id",
    "source_task_id",
    "source_run_id",
    "status",
    "version",
    "active_attempt_id",
    "current_checkpoint_id",
    "definition_digest",
    "budget",
    "used",
    "acceptance_state",
    "acceptance_ref",
    "escalation_state",
    "escalation_issue_id",
    "cancel_requested_at_ms",
    "paused_at_ms",
    "waiting_reason",
    "last_heartbeat_at_ms",
    "error_code",
    "error_summary",
    "created_at_ms",
    "started_at_ms",
    "ended_at_ms",
    "created_by_uid",
    "request_id",
    "branch_id",
    "role",
    "review_of_branch_id",
    "route_id",
    "route_kind",
    "route_snapshot",
    "overrides",
    "llm_provider",
    "llm_model",
    "context_mode",
    "context_manifest",
)
#: 0.3.0 · S2b2 · ``AgentBranch``（分支创建响应 —— 与 ``branch_to_dict`` 同形）。
_AGENT_BRANCH_FIELDS: tuple[str, ...] = (
    "branch_id",
    "name",
    "project_id",
    "base_branch_id",
    "base_commit",
    "base_snapshot_commit",
    "base_checkpoint_id",
    "base_context_digest",
    "base_preset_id",
    "preset_generation",
    "profile_id",
    "file_scope",
    "workspace_ref",
    "state",
    "current_run_id",
    "head_commit",
    "acceptance_state",
    "accepted_head_commit",
    "accepted_patch_digest",
    "merged_head_commit",
    "merge_target_ref",
    "coordination_mode",
    "issue_id",
    "task_id",
    "env_recipe_ref",
    "env_state",
    "env_fingerprint",
    "env_verified_at_ms",
    "created_by_uid",
    "created_by_run_id",
    "created_at_ms",
    "updated_at_ms",
    "version",
)
#: 0.3.0 · S2b3 · env:verify 响应投影（只给脱敏摘要；不含 argv / 环境 / 原始输出）。
_AGENT_BRANCH_ENV_VERIFY_FIELDS: tuple[str, ...] = (
    "branch_id",
    "env_state",
    "env_verified_at_ms",
    "env_recipe_ref",
    "fingerprint_digest",
    "fingerprint_matches",
    "steps",
    "summary",
)
#: 0.3.0 · S2b3 · env:cleanup 响应投影。
_AGENT_BRANCH_ENV_CLEANUP_FIELDS: tuple[str, ...] = (
    "branch_id",
    "env_state",
    "env_verified_at_ms",
    "env_recipe_ref",
    "cleanup_status",
    "steps",
    "summary",
)
#: 0.3.0 · F1 · env:rebaseline 响应投影（脱敏摘要 + 推进后的 head）。
_AGENT_BRANCH_ENV_REBASELINE_FIELDS: tuple[str, ...] = (
    "branch_id",
    "env_state",
    "env_verified_at_ms",
    "env_recipe_ref",
    "fingerprint_digest",
    "fingerprint_matches",
    "steps",
    "summary",
    "head_commit",
    "previous_env_state",
    "rebaselined",
)
#: 0.3.0 · S2a · route 解析预览允许的请求体字段（白名单）。
_AGENT_RUN_PREVIEW_BODY_FIELDS: frozenset[str] = frozenset(
    {"parent_run_id", "owner_profile", "route_id", "overrides"}
)
#: ``AgentRunRoutePreview``（preview 响应投影 —— 与 ``RouteResolution.to_preview`` 同形）。
_AGENT_RUN_PREVIEW_FIELDS: tuple[str, ...] = (
    "route_id",
    "route_kind",
    "route_snapshot",
    "overrides",
    "llm_provider",
    "llm_model",
)
#: 0.3.0 · S2b1 · context manifest preview 允许的请求体字段（白名单）。
_AGENT_CONTEXT_PREVIEW_BODY_FIELDS: frozenset[str] = frozenset({"parent_run_id", "context"})
#: attach 允许的请求体字段（白名单；只收 ``context``）。
_AGENT_CONTEXT_ATTACH_BODY_FIELDS: frozenset[str] = frozenset({"context"})
#: ``AgentContextManifestPreview``（与 ``ContextResolution.to_preview`` 同形）。
_AGENT_CONTEXT_PREVIEW_FIELDS: tuple[str, ...] = ("context_mode", "context_manifest")
#: ``AgentRunClaim``（claim / finish 回执：run + attempt）。
_AGENT_RUN_CLAIM_FIELDS: tuple[str, ...] = ("run", "attempt")
#: ``AgentRunHeartbeat``（报活回执）。
_AGENT_RUN_HEARTBEAT_FIELDS: tuple[str, ...] = (
    "run_id",
    "attempt_id",
    "server_time_ms",
    "lease_expires_at_ms",
    "status",
)
#: ``AgentRunCancelResult``（取消回执）。
_AGENT_RUN_CANCEL_FIELDS: tuple[str, ...] = (
    "run_id",
    "status",
    "cancelled_run_ids",
    "unchanged_run_ids",
)
#: 0.3.0 · S1b · checkpoint / effect / pause / resume 回执投影。
_AGENT_CHECKPOINT_CREATE_FIELDS: tuple[str, ...] = (
    "checkpoint",
    "run",
    "created",
    "paused",
    "messages",
)
_AGENT_CHECKPOINT_VERIFY_FIELDS: tuple[str, ...] = ("checkpoint", "run", "verified")
_AGENT_CHECKPOINT_INVALIDATE_FIELDS: tuple[str, ...] = ("checkpoint", "run")
_AGENT_EFFECT_INTENT_FIELDS: tuple[str, ...] = (
    "effect",
    "created",
    "retryable",
    "requires_reconcile",
)
_AGENT_EFFECT_RESOLVE_FIELDS: tuple[str, ...] = ("effect", "previous_status")
_AGENT_EFFECT_RECONCILE_FIELDS: tuple[str, ...] = ("effect", "previous_status")
_AGENT_RUN_PAUSE_FIELDS: tuple[str, ...] = ("run", "newly_paused")
_AGENT_RUN_RESUME_FIELDS: tuple[str, ...] = ("run", "attempt", "checkpoint", "messages")
#: 0.3.0 · S2c1 · progress 回执（事件 + 截断后的摘要事实）。
_AGENT_RUN_PROGRESS_FIELDS: tuple[str, ...] = (
    "event",
    "run_id",
    "step",
    "percent",
    "summary",
    "truncated",
)
#: 0.3.0 · S2c1 · wake inbox ack 回执（逐 id 结果 + 剩余待 ack 数）。
_AGENT_WAKE_ACK_FIELDS: tuple[str, ...] = (
    "run_id",
    "acked_wake_ids",
    "already_acked_wake_ids",
    "missing_wake_ids",
    "pending_count",
)
#: 0.3.0 · S2c2 · run 指令消息入队 / ack 回执投影（契约 AgentRunMessage*Result）。
_AGENT_MESSAGE_CREATE_FIELDS: tuple[str, ...] = ("message", "message_id", "status", "created")
_AGENT_MESSAGES_ACK_FIELDS: tuple[str, ...] = (
    "run_id",
    "acked_message_ids",
    "already_acked_message_ids",
    "missing_message_ids",
    "counts",
    "pending_count",
)
#: 0.3.0 · S2d1 · 结构化 handoff 提交回执投影（契约 AgentRunHandoffSubmitResult）。
_AGENT_RUN_HANDOFF_FIELDS: tuple[str, ...] = (
    "run_id",
    "handoff",
    "manifest_digest",
    "created",
    "branch_state",
    "acceptance_state",
)
#: 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工回执投影。
_AGENT_BRANCH_ACCEPTANCE_CREATE_FIELDS: tuple[str, ...] = (
    "branch_id",
    "acceptance",
    "branch_state",
    "acceptance_state",
)
_AGENT_BRANCH_REVIEW_FIELDS: tuple[str, ...] = (
    "branch_id",
    "acceptance_id",
    "acceptance",
    "verdict",
    "deduplicated",
    "branch_state",
    "acceptance_state",
    "accepted_head_commit",
    "accepted_patch_digest",
    "candidate_delta",
)
_AGENT_BRANCH_REWORK_FIELDS: tuple[str, ...] = (
    "branch_id",
    "run_id",
    "run",
    "created",
    "parent_run_id",
    "branch_state",
    "env_state",
    "env_rebaselined",
)
#: 0.3.0 · S2e1 · rebase 合回回执投影（契约 AgentBranchMergeResult）。
_AGENT_BRANCH_MERGE_FIELDS: tuple[str, ...] = (
    "branch_id",
    "merge_id",
    "status",
    "merge",
    "deduplicated",
    "branch_state",
    "target_ref",
    "target_old_commit",
    "target_new_commit",
    "rebased_head",
    "post_rebase_verify_ref",
)
#: 0.3.0 · S2f · 切换守卫（request）响应字段。
_STORY_SWITCH_REQUEST_FIELDS: tuple[str, ...] = (
    "story_id",
    "session_id",
    "coordination_mode",
    "resolved",
    "blockers",
    "options",
    "default_option",
    "changed",
    "unbound",
    "deduplicated",
    "binding_active",
    "unbound_at",
    "reason",
    "actor_uid",
    "actor_kind",
)
#: 0.3.0 · S2f · Solo 决策（decision）响应字段。
_STORY_SWITCH_DECISION_FIELDS: tuple[str, ...] = (
    "story_id",
    "session_id",
    "coordination_mode",
    "choice",
    "resolved",
    "blockers",
    "options",
    "changed",
    "unbound",
    "archived",
    "deduplicated",
    "binding_active",
    "unbound_at",
    "reason",
    "actor_uid",
    "actor_kind",
    "human_authorized",
    "story_status",
    "status",
    "archived_from_status",
    "archive_reason",
    "archived_by",
    "legacy_archived",
    "auto",
    "completion_ready",
    "revision",
)
#: 0.3.0 · S2e2 · 分支放弃回执投影（契约 AgentBranchDiscardResult）。
_AGENT_BRANCH_DISCARD_FIELDS: tuple[str, ...] = (
    "branch_id",
    "branch",
    "branch_state",
    "discarded",
    "deduplicated",
    "discard",
    "event_id",
    "reason",
    "worktree",
    "worktree_status",
    "worktree_removed",
    "env_cleanup",
    "integration_cleanup",
    "cancelled_run_ids",
    "unchanged_run_ids",
)
#: 0.3.0 · S2c2 · 分支干预回执投影（pause / resume / cancel / messages）。
_AGENT_BRANCH_PAUSE_FIELDS: tuple[str, ...] = (
    "branch_id",
    "run",
    "newly_paused",
    "affected_run_ids",
)
_AGENT_BRANCH_RESUME_FIELDS: tuple[str, ...] = (
    "branch_id",
    "run",
    "attempt",
    "checkpoint",
    "messages",
)
_AGENT_BRANCH_CANCEL_FIELDS: tuple[str, ...] = (
    "branch_id",
    "run",
    "run_id",
    "status",
    "cancelled_run_ids",
    "unchanged_run_ids",
)
_AGENT_BRANCH_MESSAGE_FIELDS: tuple[str, ...] = (
    "branch_id",
    "run_id",
    "message",
    "message_id",
    "status",
    "created",
)
#: 契约 ``components.schemas.Delivery`` 的字段（批次 D）。命令层多给的
#: ``fence`` / ``evidence_level`` / ``revision`` 是内部事实，**不进**响应 ——
#: 按 schema 解析的客户端不该见到「实现自己的形状」。
_DELIVERY_FIELDS: tuple[str, ...] = (
    "delivery_id",
    "task_id",
    "run_id",
    "manifest_digest",
    "state",
    "submitted_at_ms",
)
#: 契约 ``components.schemas.Acceptance`` 的字段（批次 D）。``verdict`` 允许 ``null``
#: （两步形态的第一段就是「建了验收、还没有结论」）。
_ACCEPTANCE_FIELDS: tuple[str, ...] = (
    "acceptance_id",
    "delivery_id",
    "criteria_version",
    "assignee_uid",
    "state",
    "verdict",
    "self_review",
)
#: ``POST /v1/acceptances/{acceptanceId}/verdict`` 的回执（契约只写 ``200: ok``）。
#: 落结论**同时**推进交付与任务，所以回执带这三样结果，客户端不必再查一次。
_VERDICT_FIELDS: tuple[str, ...] = (
    "acceptance_id",
    "delivery_id",
    "task_id",
    "verdict",
    "state",
    "task_status",
    "verified_delivery_id",
    # 053（0.4.0 · #284）：Task 收口后是否由系统自动把 Issue 推到 resolved
    # （false + auto_resolve_skipped=<码> 说明被 gate / 开关 / 状态挡住）
    "auto_resolved",
    "auto_resolve_skipped",
    "revision",
)
#: 契约 ``verdict.enum``（命令层还有一道同样的枚举校验）。
VERDICTS: tuple[str, ...] = ("pass", "reject", "undecidable")

#: ``POST .../gates/{gateKey}/decisions`` 的回执（契约 ``GateDecision`` 的字段）。
#: 返工落地结果（``reopened_tasks`` / ``rework_edges``）一并给出，客户端不必再查阶段图。
_GATE_FIELDS: tuple[str, ...] = (
    "gate_result_id",
    "issue_id",
    "binding_id",
    "gate_key",
    "gate_kind",
    "decision",
    "decided_by",
    "rework_targets",
    "reopened_tasks",
    "issue_status",
)

#: 联调 Gate 的判定枚举（命令层还有一道同样的校验）。
GATE_DECISIONS: tuple[str, ...] = ("pass", "rework")

#: 054（0.4.0）· Issue 级门禁判定的回执（**不是** Flow 层 ``_GATE_FIELDS``：
#: 这里是整个 Issue 交付的判定，带状态迁移与快照）。
_ISSUE_GATE_FIELDS: tuple[str, ...] = (
    "issue_id",
    "story_id",
    "status",
    "previous_status",
    "changed",
    "gate_key",
    "decision",
    "decided_by",
    # 0.5.4 · #406：maintainer bypass 记 issue:gate_decide；责任身份记 issue:*_own
    "authz_action",
    "snapshot_ref",
    "gate_result_id",
    "reason",
    "reopen_count",
    "revision",
    # 0.8.3 · #510：判定人来源 / 策略模式 / 是否同一责任主体（审计三字段）
    "decider_source",
    "decider_mode",
    "self_decided",
)

#: 0.8.3 · #434 M1 · late verdict（``POST /v1/issues/{issueId}/gates/{gateKey}/late-verdicts``）
#: 的 200 schema —— ``IssueGateLateVerdict``（契约同名）：既有门禁回执 + ``late`` /
#: ``previous_decision`` / ``verdict_origin``（状态仍是 done，没有 to_status）。
_GATE_LATE_VERDICT_FIELDS: tuple[str, ...] = (
    "issue_id",
    "story_id",
    "status",
    "previous_status",
    "changed",
    "gate_key",
    "decision",
    "decided_by",
    "authz_action",
    "snapshot_ref",
    "gate_result_id",
    "reason",
    "late",
    "previous_decision",
    "verdict_origin",
    "reopen_count",
    "revision",
    "decider_source",
    "decider_mode",
    "self_decided",
)

#: ``POST /v1/tasks/{taskId}/reassign`` 的 200 schema（批次 E）：三样事实，
#: 一个不多一个不少 —— ``assignee`` / ``revision`` 是命令层给接口层自用的，
#: 契约这一小节没声明，就不许外泄。``previous_workspace_id`` 是接管事实：
#: 上一条 run 申报的工作区标识（空串 = 没申报），让新执行者判断要不要换目录。
_REASSIGN_FIELDS: tuple[str, ...] = (
    "inherited",
    "base_ref",
    "handoff_commit",
    "previous_workspace_id",
)

#: ``POST /v1/tasks/{taskId}/decline`` 的 200 schema（新增契约操作）：三样事实。
#: 不把 ``from_uid`` 外泄 —— 契约这一小节只声明这三个字段（`assignee` 恒为空串）。
_DECLINE_FIELDS: tuple[str, ...] = ("task_id", "assignee", "revision")

#: ``POST /v1/issues/{issueId}/tasks`` 的 201 schema（053 · 0.4.0 #284）。
#: 追加后的 Task 事实 + Issue 是否被自动重开（``reopened``）/ 重开后的 Issue 状态。
_APPENDED_TASK_FIELDS: tuple[str, ...] = (
    "issue_id",
    "task_id",
    "task_key",
    "phase_id",
    "title",
    "sequence",
    "status",
    "assignee",
    # 0.6.0 · #407 M2：Task 角色（缺省 handler；预设带入时 assignee 一并生效）
    "role_key",
    "depends_on",
    # 0.7.1 - #260 M3 - custom field values echoed on append_task
    "fields",
    "issue_status",
    "reopened",
    "revision",
)

#: ``POST /v1/tasks/{taskId}/complete`` 的 200 schema（0.4.5 · #362）。
#: 与 progress 收口同语义的事实 + ``changed``（已 resolved 再调 ⇒ ``false``，
#: 不 bump revision、不重复事件）。
_COMPLETE_TASK_FIELDS: tuple[str, ...] = (
    "task_id",
    "issue_id",
    "status",
    "previous_status",
    "changed",
    "revision",
    "auto_resolved",
    "auto_resolve_skipped",
)

#: ``POST /v1/tasks/{taskId}/cancel`` / ``/refuse`` 的 200 schema（053 · 0.4.0 #284）。
_TASK_STOP_FIELDS: tuple[str, ...] = (
    "task_id",
    "issue_id",
    "status",
    "previous_status",
    "reason",
    "revoked_claims",
    "revision",
)

#: 0.6.0 · #411 · ``POST /v1/tasks/{taskId}/move`` 的 200 schema（契约
#: ``components.schemas.TaskMoved``，逐字段对应）。
_TASK_MOVE_FIELDS: tuple[str, ...] = (
    "task_id",
    "issue_id",
    "phase_id",
    "sequence",
    "previous_issue_id",
    "previous_phase_id",
    "previous_sequence",
    "changed",
    "revision",
)

#: 0.6.0 · #326 · ``POST /v1/tasks/{taskId}/task-key`` 的 200 schema（契约
#: ``components.schemas.TaskKeyRekeyResult``，逐字段对应）。
_TASK_REKEY_FIELDS: tuple[str, ...] = (
    "task_id",
    "task_key",
    "previous_task_key",
    "changed",
    "revision",
)

#: 0.5.3 · #401 · ``PATCH /v1/tasks/{taskId}`` 的响应投影（契约
#: ``components.schemas.TaskTitleUpdateResult`` 的字段，逐字段对应）。
_TASK_TITLE_FIELDS: tuple[str, ...] = (
    "task_id",
    "issue_id",
    "title",
    "revision",
    "changed",
    "authz_action",
)

#: 0.5.3 · #401 · ``PATCH /v1/phases/{phaseId}`` 的响应投影
#: （契约 ``components.schemas.PhaseTitleUpdateResult`` 的字段）。
_PHASE_TITLE_FIELDS: tuple[str, ...] = (
    "phase_id",
    "issue_id",
    "title",
    "revision",
    "changed",
)

# ── #28 P2a · 归属（申请 / 确认 / 拒绝）────────────────────────────────────

#: 申请端点的请求体白名单：**只有** ``target_owner_uid``。
#: ``approved_by`` / ``owner_uid`` / ``actor_uid`` 之类客户端身份字段出现即 400 ——
#: 身份只从凭据来，请求体能改身份就是一条旁路。
_OWNERSHIP_REQUEST_BODY_FIELDS: frozenset[str] = frozenset({"target_owner_uid"})
#: 确认端点的请求体白名单：只有 ``initial_grants``（可选）。
_CONFIRM_BODY_FIELDS: frozenset[str] = frozenset({"initial_grants"})

# ── #28 P2b · 撤销 + owner 反查 ────────────────────────────────────────────

#: 撤销端点的请求体白名单：只有 ``reason``（可选；**空串合法**，类型必须是字符串）。
#: ``actor_uid`` / ``admin`` 之类「谁能撤」的字段出现即 400 —— 撤销权只来自凭据。
_REVOKE_BODY_FIELDS: frozenset[str] = frozenset({"reason"})

# ── 0.9.1 · #593 · 身份开通（``POST /v1/identities``）────────────────────────

#: 身份开通端点的请求体白名单：``kind``（必填 "agent"）/ ``display_name`` /
#: ``framework``（后两者可选，trim 后 ≤ ``_CREATE_AGENT_IDENTITY_FIELD_MAX``）。
#: 🔴 ``uid`` / ``owner_uid`` / ``authz_revision`` / ``status`` / ``grants`` /
#: ``handle`` / ``nickname`` 出现即 400 ``unknown_body_field`` —— 身份、owner 与
#: 授权都只由服务端决定（owner = 调用者凭据本人）。
_CREATE_AGENT_IDENTITY_BODY_FIELDS: frozenset[str] = frozenset(
    {"kind", "display_name", "framework"}
)
#: 与 ``identity_store._FIELD_MAX`` 同值（身份账本字段上限；那边未公开导出）。
_CREATE_AGENT_IDENTITY_FIELD_MAX = 512

# ── 0.9.1 · #593 · M3 · owner key 端点 ──────────────────────────────────────

#: 两个 key 端点（``POST /v1/agents/{agentUid}/keys`` 与 ``.../keys/rotate``）的
#: 请求体白名单：**只有** ``label``（可选字符串，默认 ``""``，trim 后 ≤128）。
#: 🔴 ``ttl_seconds`` / ``owner_uid`` / ``aud`` / ``expires_at_ms`` / ``key`` /
#: ``token`` / ``old_key`` 出现即 400 ``unknown_body_field`` —— 有效期恒为「不过期」、
#: 受众由服务端给、owner 只来自凭据，重置端点**不需要**任何旧 key 材料。
_AGENT_KEY_BODY_FIELDS: frozenset[str] = frozenset({"label"})
#: ``label`` 是机器标识（仅落 ``agent_keys.label``），与凭据标签的既有上限一致。
_AGENT_KEY_LABEL_MAX = 128

# ── #51 P5b · owner 自管授权（``PUT /v1/agents/{agentUid}/ownership/grants``）──────

#: 授权替换端点的请求体白名单：``grants`` / ``expected_revision`` / ``reason``。
#: 🔴 ``actor_uid`` / ``owner_uid`` / ``admin`` / ``actor_kind`` 出现即 400：本端点
#: **不开放管理员改授权**（管理员通道仍只有 CLI），谁能改只由凭据决定。
_GRANTS_BODY_FIELDS: frozenset[str] = frozenset(
    {"grants", "expected_revision", "reason"}
)

# ── #395 · 默认授权开关（``PUT /v1/agents/{agentUid}/ownership/default-authorization``）──

#: 默认授权开关端点的请求体白名单：**只有** ``enabled``（必填布尔）。「谁在开关」
#: 只由凭据决定（``actor_uid`` / ``owner_uid`` / ``admin`` 出现即 400）。
_DEFAULT_AUTH_BODY_FIELDS: frozenset[str] = frozenset({"enabled"})


def _forbidden(reason: str) -> errors.ApiError:
    """已认证但身份资格不对 ⇒ 403 ``forbidden``（``details.reason`` 说明是哪一种）。"""
    return errors.ApiError(
        code=errors.CODE_FORBIDDEN, http_status=403, details={"reason": reason}
    )


def _identity_directory_allowed(ledger: sqlite3.Connection | None, who: auth.Authenticated) -> bool:
    """全局身份目录的唯一授权判据（0.7.3 · #425，§6.3.1）。

    三个条件全满足才放行：① 有效 bearer 凭据（``who`` 已由 ``_authenticate`` 证明）；
    ② 该 uid 是身份账本里 ``kind='app'`` 且 ``status='active'`` 的身份；
    ③ ``app_profiles.scopes`` **精确**含 ``identity:directory:read``（缺行 / 缺表 /
    坏数据 ⇒ 空集 ⇒ fail closed）。scope 按 **effective uid** 判 ——
    ``X-Shepherd-Acting-As: agent:<uid>`` 的 effective 是 agent（``kind != app``）⇒ 不满足。
    账本不可读 / 身份缺行 ⇒ 同一 ``False``（调用方一律 403 同码，不区分原因）。
    """
    from shepherd import identity_store as id_store
    from shepherd.flow import identity_attributes as identity_attrs

    uid = str(who.uid or "").strip()
    if ledger is None or not uid:
        return False
    ident = id_store.read_identities(ledger, [uid]).get(uid)
    if ident is None:
        return False
    if str(ident.kind or "").strip().lower() != "app":
        return False
    if str(ident.status or "").strip().lower() != "active":
        return False
    return (
        identity_attrs.SCOPE_DIRECTORY
        in identity_attrs.app_scopes(ledger, ident.uid)
    )


def _agent_not_bound() -> errors.ApiError:
    """归属端点上的「没有绑定」⇒ **404**（资源不存在），code 仍是 ``agent_not_bound``。

    与 P1b gate 的 403 口径不冲突：那一条针对「你在某个业务动作上被归属拦住」，
    这一条针对「你请求的这条绑定根本不存在」。
    """
    return errors.ApiError(
        code=errors.CODE_AGENT_NOT_BOUND,
        http_status=404,
        details={"reason": errors.CODE_AGENT_NOT_BOUND},
    )


def _request_not_found() -> errors.ApiError:
    return errors.ApiError(
        code=errors.CODE_REQUEST_NOT_FOUND, http_status=404, details={"reason": "request_not_found"}
    )


def _not_target_owner() -> errors.ApiError:
    return errors.ApiError(
        code=errors.CODE_NOT_TARGET_OWNER, http_status=403, details={"reason": "not_target_owner"}
    )


def _ownership_call(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """调领域写方法并把 ``OwnershipError`` 翻成信封（**唯一**翻译点）。"""
    try:
        return fn(*args, **kwargs)
    except ownership.OwnershipError as exc:
        raise errors.from_ownership_store_error(exc) from exc


def _grant_payload(grants: list[Any]) -> list[dict[str, str]]:
    """授权集合投影：``[{scope, acting_as}]``（作用域自带身份维度，不另造字段）。"""
    return [
        {"scope": str(grant.scope), "acting_as": str(grant.acting_as)} for grant in grants
    ]


def _agent_key_payload(token: str) -> dict[str, Any]:
    """owner key 端点的一次性响应体：``{"key": "<明文>", "expires_at_ms": null}``。

    ``expires_at_ms`` 恒为 ``null``：两个端点的 ``ttl_seconds`` 一律 ``None``
    （不过期），键恒定存在（与 ``POST /v1/auth/agent-exchange`` 的
    ``expires_at_ms`` 同形）—— 客户端不必区分「键缺失」与「不过期」。
    """
    return {"key": str(token), "expires_at_ms": None}


def _binding_payload(binding: Any, grants: list[Any]) -> dict[str, Any]:
    """绑定投影 —— 字段**逐字**照契约 ``OwnershipBinding``（多一个就是自造形状）。

    ``default_authorization_enabled``（#395）不另存一列：它就是授权表里
    ``(owner:delegate, owner)`` 这一行在不在（:func:`identity_ownership.default_authorization_enabled`
    是唯一判据）—— 开关与授权集合永远是同一份事实的两个视角。
    """
    return {
        "agent_uid": str(binding.agent_uid),
        "owner_uid": str(binding.owner_uid),
        "status": str(binding.status),
        "revision": int(binding.revision),
        "created_at": str(binding.created_at),
        "confirmed_at": str(binding.confirmed_at),
        "grants": _grant_payload(grants),
        "default_authorization_enabled": ownership.default_authorization_enabled(grants),
    }


def _request_payload(row: Any, *, display_name: str = "") -> dict[str, Any]:
    """请求投影 —— **没有** ``token_hash``：凭据材料不进任何读出口。

    #320：过期**在读面派生**。``expires_at`` 已过且行仍是 ``pending`` 时如实报
    ``expired`` —— 与 confirm / reject 的 ``request_expired`` 是同一条判据
    （``OwnershipRequest.expired()``）。这一步**只读**：不改库、不写 expire 事件、
    ``decided_at`` 保持原样（落账仍只发生在写路径）。

    #321：补 ``display_name`` —— agent 身份账本里的 ``identities.display_name``
    （由调用方查好传入；查不到 / 账本不可读就是空串，**不伪造**）。
    """
    return {
        "request_id": str(row.request_id),
        "agent_uid": str(row.agent_uid),
        "display_name": str(display_name or ""),
        "target_owner_uid": str(row.target_owner_uid),
        "status": str(row.effective_status()),
        "revision": int(row.revision),
        "created_at": str(row.created_at),
        "expires_at": str(row.expires_at),
        "decided_at": str(row.decided_at),
        "decided_by": str(row.decided_by),
    }

#: ``POST /v1/issues/{issueId}/assign`` 的 200 schema：指派前后 + 版本 + 是否真变了。
_ASSIGN_FIELDS: tuple[str, ...] = (
    "issue_id",
    "assignee",
    "previous_assignee",
    "revision",
    "changed",
)

#: Flow 绑定回执（bind 201 / supersede 200）：绑定行的全部事实，含版本快照。
_BINDING_FIELDS: tuple[str, ...] = (
    "binding_id",
    "issue_id",
    "flow",
    "binding_role",
    "scope_kind",
    "scope_id",
    "state",
    "origin",
    "flow_version",
    "flow_digest",
    "bound_by",
    "reason",
    "source",
    "superseded_at_ms",
    "superseded_binding_id",
)

#: 生命周期迁移回执（200）：动作 + 落点状态 + 生效策略/证据（按命令实际给出的键）。
#: ``POST /v1/workflow/statuses`` / ``PATCH /v1/workflow/statuses/{key}`` 的 200 schema。
_WORKFLOW_STATUS_RESULT_FIELDS: tuple[str, ...] = ("status", "revision", "changed")
#: ``DELETE /v1/workflow/statuses/{key}`` 的 200 schema（迁了多少 Issue / 摘了哪些策略）。
_WORKFLOW_STATUS_DELETE_FIELDS: tuple[str, ...] = (
    "deleted",
    "migrate_to",
    "migrated_issues",
    "affected_policies",
    "revision",
    "changed",
)
#: 角色目录写操作的 200 schema。
_WORKFLOW_ROLE_RESULT_FIELDS: tuple[str, ...] = ("role", "revision", "changed")
#: 角色删除（unassign / migrate）的 200 schema。
_WORKFLOW_ROLE_DELETE_FIELDS: tuple[str, ...] = (
    "deleted",
    "mode",
    "migrate_to_role",
    "migrated_issues",
    "removed_presets",
    "affected_policies",
    # 0.6.0 · #419：退役角色时清理了多少个项目的角色启用选择（及受影响的 project_id）
    "removed_role_selections",
    "affected_projects",
    "revision",
    "changed",
)
#: 策略写操作的 200 schema（含整张迁移表）。
_WORKFLOW_POLICY_RESULT_FIELDS: tuple[str, ...] = ("policy", "revision", "changed")
#: 0.8.2 · #511 M1 · 策略克隆 body 闭集（``transitions`` / ``initial_status`` 不接受）。
_WORKFLOW_POLICY_CLONE_BODY_FIELDS: frozenset[str] = frozenset(
    {"policy_key", "name", "reason"}
)
#: 0.8.2 · #511 M1 · 策略克隆 201 schema（多 cloned_from / cloned_from_revision）。
_WORKFLOW_POLICY_CLONE_RESULT_FIELDS: tuple[str, ...] = (
    "policy",
    "revision",
    "changed",
    "cloned_from",
    "cloned_from_revision",
)
#: 0.8.2 · #511 M2 · 存量 Issue 重绑 body 闭集（选择器 + 可选过滤 + reason/dry_run）。
_WORKFLOW_ISSUE_REBIND_BODY_FIELDS: frozenset[str] = frozenset(
    {
        "issue_ids",
        "project_id",
        "from_policy_key",
        "status",
        "issue_type",
        "business_line_key",
        "reason",
        "dry_run",
    }
)
#: 0.8.2 · #511 M2 · 存量 Issue 重绑 200 schema（matched / planned / applied / skipped / items）。
_WORKFLOW_ISSUE_REBIND_RESULT_FIELDS: tuple[str, ...] = (
    "policy_key",
    "policy_revision",
    "dry_run",
    "matched",
    "planned",
    "applied",
    "changed",
    "skipped_counts",
    "skipped",
    "items",
)
#: 角色预设 upsert 的 200 schema。
_WORKFLOW_ROLE_PRESET_RESULT_FIELDS: tuple[str, ...] = (
    "role_preset",
    "revision",
    "changed",
)
#: 项目角色启用选择（0.6.0 · #419）写操作的 200 schema。
_PROJECT_ROLE_SELECTION_RESULT_FIELDS: tuple[str, ...] = (
    "selection",
    "revision",
    "changed",
)
#: 项目策略绑定 upsert 的 200 schema。
_WORKFLOW_BINDING_RESULT_FIELDS: tuple[str, ...] = (
    "binding",
    "revision",
    "changed",
    "existing_issues",
)
#: 0.7.1 · #260 M2 · 自定义字段定义写操作（创建 / 修改）的 200 schema。
_CUSTOM_FIELD_RESULT_FIELDS: tuple[str, ...] = ("field", "revision", "changed")
#: 0.7.1 · #260 M2 · 自定义字段归档的 200 schema（多带被清理的项目选择 revision）。
_CUSTOM_FIELD_ARCHIVE_RESULT_FIELDS: tuple[str, ...] = (
    "field",
    "affected_projects",
    "revision",
    "changed",
)
#: 0.7.1 · #260 M2 · 项目字段选择写操作的 200 schema（``impact`` 给 mode=all 的影响面）。
_PROJECT_FIELD_SELECTION_RESULT_FIELDS: tuple[str, ...] = (
    "selection",
    "revision",
    "changed",
    "impact",
)
#: 0.7.1 - #260 M3 - custom field value write (PATCH / DELETE) 200 schema.
_CUSTOM_FIELD_VALUES_RESULT_FIELDS: tuple[str, ...] = ("fields", "changed")
# 0.7.1 · #442 M6 · identity 属性写响应（只回显请求 key 集）
_IDENTITY_ATTRIBUTES_RESULT_FIELDS: tuple[str, ...] = ("attributes", "changed")
#: 0.7.0 · #432 M1 · 自动化规则写操作（创建 / 修改 / 启停）的 200 schema。
_AUTOMATION_RULE_RESULT_FIELDS: tuple[str, ...] = ("rule", "revision", "changed")
#: 0.7.0 · #432 M1 · 自动化规则软删的 200 schema（规则本体已不可见，回 id + 删除时刻）。
_AUTOMATION_RULE_DELETE_FIELDS: tuple[str, ...] = (
    "rule_id",
    "deleted_at_ms",
    "revision",
    "changed",
)

_TRANSITION_FIELDS: tuple[str, ...] = (
    "action",
    "issue_id",
    "story_id",
    "status",
    "previous_status",
    "changed",
    "policy",
    "verifier_uid",
    "reason",
    "reopen_count",
    "decision",
    "note",
    "gate_mode",
    # 0.6.0 · #407 M1c：自定义迁移（effect=normal）按稳定 transition_key 执行时的回执字段
    "transition_key",
    # 0.5.4 · #406：本次授权走的是哪条动作（责任身份分支可审计）
    "authz_action",
    "revision",
)

#: 0.7.0 · #434 M5 · 状态纠错（``POST /v1/issues/{issueId}/status-corrections``）
#: 的 200 schema —— ``IssueStatusCorrection``（契约同名）。
_STATUS_CORRECTION_FIELDS: tuple[str, ...] = (
    "issue_id",
    "story_id",
    "status",
    "previous_status",
    "changed",
    "reason",
    "evidence_ref",
    "corrected_by",
    "authz_action",
    "reopen_count",
    "snapshot_ref",
    "revision",
)

#: 契约 ``lease_seconds`` 的边界（命令层还有一道，两道都要）。
LEASE_SECONDS_MIN = 60
LEASE_SECONDS_MAX = 3600
#: 契约 ``Release.reason`` 的枚举（命令层还有一道）。
RELEASE_REASONS: tuple[str, ...] = ("released", "revoked", "expired", "reassigned")

_MISSING = object()


def _require_int(body: Mapping[str, Any], name: str) -> int:
    """必填整数（``bool`` 不算整数：``true`` 不是 1）。缺失/类型错 ⇒ 400。"""
    value = body.get(name, _MISSING)
    if value is _MISSING:
        raise errors.invalid_argument(f"{name}_required", field=name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise errors.invalid_argument(f"{name}_not_integer", field=name)
    return value


def _optional_int(body: Mapping[str, Any], name: str) -> int | None:
    value = body.get(name, None)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise errors.invalid_argument(f"{name}_not_integer", field=name)
    return value


def _optional_bool(body: Mapping[str, Any], name: str) -> bool:
    value = body.get(name, False)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise errors.invalid_argument(f"{name}_not_boolean", field=name)
    return value


def _optional_text(body: Mapping[str, Any], name: str) -> str:
    value = body.get(name, "")
    if value is None:
        return ""
    if not isinstance(value, str):
        raise errors.invalid_argument(f"{name}_not_string", field=name)
    return value


def _optional_expected_revision(request: WriteRequest, body: Mapping[str, Any]) -> int | None:
    """可选条件版本：``If-Match`` 或 body ``expected_revision``。

    两者都可缺省（缺省 ⇒ ``None``，不做 CAS）；都在 ⇒ 必须一致。
    格式坏 / 负数 / 不一致分别 400 ``if_match_invalid`` /
    ``expected_revision_invalid`` / ``expected_revision_mismatch``。
    """
    body_rev = _optional_int(body, "expected_revision") if "expected_revision" in body else None
    if body_rev is not None and body_rev < 0:
        raise errors.invalid_argument("expected_revision_invalid", field="expected_revision")
    if request.if_match and request.expected_revision is None:
        raise errors.invalid_argument("if_match_invalid", header="If-Match")
    header_rev = request.expected_revision if request.if_match else None
    if body_rev is not None and header_rev is not None and body_rev != header_rev:
        raise errors.invalid_argument("expected_revision_mismatch", field="expected_revision")
    return body_rev if body_rev is not None else header_rev


def _require_valid_run_context(run: Mapping[str, Any]) -> None:
    """读侧：返回 run 详情前校验冻结 manifest（被篡改 / digest 不匹配 ⇒ 409）。"""
    try:
        agent_run_context.verify_run_manifest(run)
    except agent_run_context.ContextError as exc:
        raise errors.ApiError(
            code=exc.code,
            message=exc.message,
            http_status=409,
            details=dict(exc.details or {}),
        )


def _require_text(body: Mapping[str, Any], name: str) -> str:
    value = _optional_text(body, name).strip()
    if not value:
        raise errors.invalid_argument(f"{name}_required", field=name)
    return value


def _required_text_allow_empty(body: Mapping[str, Any], name: str) -> str:
    """必填字符串，但**允许空串**（空串是有语义的动作，不是「没填」）。

    用在 ``reassign.to_uid``：契约 ``required: [to_uid]`` + ``minLength: 0``，
    缺字段 ⇒ 400 ``{name}_required``；给了空串 ⇒ 撤回成无主。
    """
    value = body.get(name, _MISSING)
    if value is _MISSING:
        raise errors.invalid_argument(f"{name}_required", field=name)
    if not isinstance(value, str):
        raise errors.invalid_argument(f"{name}_not_string", field=name)
    return value.strip()


def _lease_seconds(body: Mapping[str, Any]) -> int:
    """``lease_seconds`` 缺失或越界 ⇒ 400（契约 ``minimum: 60 / maximum: 3600``）。"""
    lease = _require_int(body, "lease_seconds")
    if not LEASE_SECONDS_MIN <= lease <= LEASE_SECONDS_MAX:
        raise errors.invalid_argument(
            "lease_seconds_out_of_range",
            minimum=LEASE_SECONDS_MIN,
            maximum=LEASE_SECONDS_MAX,
        )
    return lease


def _require_artifacts(body: Mapping[str, Any]) -> list[dict[str, Any]]:
    """``artifacts`` 必须是**非空的对象数组**（结构合法性由命令层继续判）。

    HTTP 层只判「传输形状」：是不是数组、元素是不是对象 —— 缺 ``kind`` / 缺哈希这些
    **业务判据**留给 :func:`shepherd.flow.commands.submit_delivery`（一处口径）。
    """
    value = body.get("artifacts", _MISSING)
    if value is _MISSING or value is None:
        raise errors.invalid_argument("artifacts_required", field="artifacts")
    if not isinstance(value, list):
        raise errors.invalid_argument("artifacts_not_array", field="artifacts")
    if not value:
        raise errors.invalid_argument("artifacts_empty", field="artifacts")
    if any(not isinstance(item, dict) for item in value):
        raise errors.invalid_argument("artifacts_item_not_object", field="artifacts")
    return [dict(item) for item in value]


def _optional_strings(body: Mapping[str, Any], name: str) -> list[str]:
    """可选的字符串数组（缺失 ⇒ 空列表；给了但不是字符串数组 ⇒ 400）。"""
    value = body.get(name, None)
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise errors.invalid_argument(f"{name}_not_string_array", field=name)
    return [item.strip() for item in value if item.strip()]


def _required_decision(body: Mapping[str, Any]) -> str:
    """``decision`` 必填且必须是 ``pass`` / ``rework``（契约枚举）。"""
    value = _optional_text(body, "decision").strip().lower()
    if not value:
        raise errors.invalid_argument("decision_required", field="decision")
    if value not in GATE_DECISIONS:
        raise errors.invalid_argument("decision_invalid", field="decision")
    return value


def _path_int(params: Mapping[str, str], name: str) -> int:
    """路径参数转整数（缺 / 非整数 ⇒ 400，不做「猜一个默认值」）。"""
    raw = str(params.get(name, "") or "").strip()
    try:
        return int(raw)
    except (TypeError, ValueError):
        raise errors.invalid_argument(f"{name}_not_integer", field=name) from None


def _optional_object(body: Mapping[str, Any], name: str) -> dict[str, Any]:
    """可选的对象字段（缺失 ⇒ 空 dict；给了但不是对象 ⇒ 400）。"""
    value = body.get(name, None)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise errors.invalid_argument(f"{name}_not_object", field=name)
    return dict(value)


def _optional_objects(body: Mapping[str, Any], name: str) -> list[dict[str, Any]]:
    """可选的对象数组字段（缺失 ⇒ 空列表；给了但不是对象数组 ⇒ 400）。"""
    value = body.get(name, None)
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise errors.invalid_argument(f"{name}_not_object_array", field=name)
    return [dict(item) for item in value]


def _optional_evidence(body: Mapping[str, Any], name: str) -> Any:
    """可选证据引用：对象或字符串（其它类型 ⇒ 400），原样交给生命周期服务。"""
    value = body.get(name, None)
    if value is None or isinstance(value, (dict, str)):
        return value
    raise errors.invalid_argument(f"{name}_not_evidence", field=name)


def _require_verdict(body: Mapping[str, Any]) -> str:
    """``verdict`` 必填且必须是契约枚举之一（``pass`` / ``reject`` / ``undecidable``）。"""
    verdict = _optional_text(body, "verdict").strip().lower()
    if not verdict:
        raise errors.invalid_argument("verdict_required", field="verdict")
    if verdict not in VERDICTS:
        raise errors.invalid_argument("verdict_not_allowed", allowed=list(VERDICTS))
    return verdict


def _release_reason(body: Mapping[str, Any]) -> str:
    reason = body.get("reason", _MISSING)
    if reason is _MISSING:
        raise errors.invalid_argument("reason_required", field="reason")
    if not isinstance(reason, str) or reason not in RELEASE_REASONS:
        raise errors.invalid_argument("reason_not_allowed", allowed=list(RELEASE_REASONS))
    return reason


#: 命令层冲突码 → 信封（客户端按 code 分支；状态码取命令给的那个）。
_CONFLICT_CODES: frozenset[str] = frozenset(
    {
        errors.CODE_ALREADY_CLAIMED,
        errors.CODE_NO_ACTIVE_CLAIM,
        errors.CODE_STALE_FENCE,
        errors.CODE_LEASE_EXPIRED,
        errors.CODE_DEPENDENCY_UNMET,
        errors.CODE_VERSION_CONFLICT,
        errors.CODE_VERSION_ARCHIVED,
        errors.CODE_VERSION_STATE_CONFLICT,
        errors.CODE_VERSION_HAS_OPEN_ISSUES,
        errors.CODE_VERSION_RELEASE_BLOCKED,
        errors.CODE_ISSUE_BATCH_COUNT_MISMATCH,
        errors.CODE_TASK_HAS_DELIVERY,
        errors.CODE_PROJECT_NOT_EMPTY,
        errors.CODE_IDEMPOTENCY_MISMATCH,
        errors.CODE_IDEMPOTENCY_IN_PROGRESS,
        errors.CODE_REVISION_CONFLICT,
        # 0.7.1 · #442 M6 · identity 属性 source 优先级冲突（409）
        errors.CODE_ATTRIBUTE_SOURCE_CONFLICT,
        errors.CODE_TAKEOVER_UNCONFIRMED,
        # 验收还开着、但它挂着的交付已被新版本取代 ⇒ 409（不是 403：人没问题，
        # 这张验收的前提没了；客户端要换最新交付而不是换人）
        errors.CODE_DELIVERY_SUPERSEDED,
        errors.CODE_DELIVERY_FROZEN,
        errors.CODE_NO_CHANGE_SINCE_REJECTION,
        # 036 绑定主次模型：主 Flow 唯一 / 历史行不可再写（客户端按 code 分支）
        errors.CODE_PRIMARY_FLOW_REQUIRED,
        errors.CODE_PRIMARY_FLOW_CONFLICT,
        errors.CODE_SUB_FLOW_CONFLICT,
        errors.CODE_FLOW_BINDING_SUPERSEDED,
    }
)

#: 绑定模型的「作用域不合法」族 ⇒ 400（请求本身语义错，不是并发/状态冲突）。
_BINDING_SCOPE_CODES: frozenset[str] = frozenset(
    {
        errors.CODE_PRIMARY_FLOW_SCOPE_INVALID,
        errors.CODE_SUB_FLOW_SCOPE_INVALID,
    }
)

#: 生命周期迁移与绑定写入的拒绝码：状态码统一取 ``commands._HTTP_STATUS`` 的那一份。
#: 这里只列「命令层会发、且走同一张表」的码，避免调用点各写一遍数字。
_LIFECYCLE_CODES: frozenset[str] = frozenset(
    {
        flow_lifecycle.CODE_VERIFIER_REQUIRED,
        flow_lifecycle.CODE_NOT_VERIFIER,
        flow_lifecycle.CODE_SELF_ACCEPTANCE,
        flow_lifecycle.CODE_HUMAN_CONFIRMATION_REQUIRED,
        flow_lifecycle.CODE_HUMAN_OWNER_REQUIRED,
        flow_lifecycle.CODE_REASON_REQUIRED,
        flow_lifecycle.CODE_ALREADY_TERMINAL,
        flow_lifecycle.CODE_INVALID_TRANSITION,
        # 0.7.0 · #434 M5 · 状态纠错的目标状态不在当前有效状态目录（400 invalid_status）
        flow_lifecycle.CODE_INVALID_STATUS,
        flow_lifecycle.CODE_HUMAN_AUTHORIZATION_REQUIRED,
        flow_commands.CODE_FLOW_TEMPLATE_NOT_FOUND,
        flow_commands.CODE_FLOW_VERSION_MISMATCH,
        # 0.4.0 · #284：Task 生命周期（终态 Task / 终态 Issue 追加）+ 守卫三码
        flow_commands.CODE_TASK_TERMINAL,
        flow_commands.CODE_ISSUE_TERMINAL,
        # 0.6.0 · #411：跨 Issue 移动 Task 的三个 409
        flow_commands.CODE_CROSS_PROJECT_MOVE_UNSUPPORTED,
        flow_commands.CODE_TASK_HAS_ACTIVE_CLAIM,
        flow_commands.CODE_TASK_HAS_DEPENDENCIES,
        flow_commands.CODE_TASK_KEY_INVALID,
        flow_commands.CODE_TASK_KEY_CONFLICT,
        flow_gate_results.CODE_TASKS_NOT_RESOLVED,
        flow_gate_results.CODE_TASKS_REFUSED,
        flow_gate_results.CODE_TASKS_ALL_CANCELLED,
        # 0.4.1 · #298：绑定时的 Gate 声明判不出来（真源 flow.gate_results）⇒ 409
        flow_gate_results.CODE_GATE_UNRESOLVED,
        # 0.4.0 · 054 · Issue 级 Review / QA 门禁
        flow_lifecycle.CODE_REVIEWER_UID_REQUIRED,
        flow_lifecycle.CODE_QA_UID_REQUIRED,
        flow_lifecycle.CODE_NOT_REVIEWER,
        flow_lifecycle.CODE_NOT_QA,
        flow_lifecycle.CODE_REVIEW_NOT_PASSED,
        flow_lifecycle.CODE_SELF_REVIEW,
        flow_lifecycle.CODE_SELF_QA,
        # 0.6.0 · #419：项目角色启用选择的两个 409（状态码取 commands._HTTP_STATUS）
        flow_commands.CODE_ROLE_IN_USE,
        flow_commands.CODE_ROLE_NOT_SELECTED_IN_PROJECT,
    }
)
#: 0.5.0 · #317 4B · 内核事件订阅拒绝码（状态码取 ``commands._HTTP_STATUS``）：
#: 404 不存在 / 400 校验与不可变 / 403 权限边界。
_SUBSCRIPTION_CODES: frozenset[str] = frozenset(
    {
        flow_commands.CODE_SUBSCRIPTION_NOT_FOUND,
        flow_commands.CODE_SUBSCRIPTION_MODE_IMMUTABLE,
        flow_commands.CODE_SUBSCRIPTION_ACCESS_DENIED,
        flow_commands.CODE_WAKE_OWNER_REQUIRED,
        flow_commands.CODE_WAKE_REQUIRES_AGENT,
        flow_commands.CODE_INVALID_EVENT_TYPES,
        flow_commands.CODE_INVALID_FILTERS,
    }
)

#: 0.7.2 · 迁移 070 · 项目 Sprint 的命令码（§8.5）：
#: 404 ``sprint_not_found`` / 403 ``sprint_disabled`` / 409 ``sprint_closed`` /
#: ``sprint_state_conflict`` / ``sprint_has_open_issues`` / ``sprint_conflict``。
_SPRINT_CODES: frozenset[str] = frozenset(
    {
        flow_commands.CODE_SPRINT_NOT_FOUND,
        flow_commands.CODE_SPRINT_DISABLED,
        flow_commands.CODE_SPRINT_CLOSED,
        flow_commands.CODE_SPRINT_STATE_CONFLICT,
        flow_commands.CODE_SPRINT_HAS_OPEN_ISSUES,
        flow_commands.CODE_SPRINT_CONFLICT,
    }
)

#: 0.7.1 · #260 M2 · 自定义字段拒绝码（状态码取 ``commands._HTTP_STATUS``）：
#: 400 校验失败（定义体 / 选择体 / 枚举形状）；404 / 400 ``unknown_field``；
#: 409 冲突族（label 冲突 / 选项在用 / 值在用 / 类型锁定 / key 不可变 /
#: 实体在用 / 移除保护 / mode=all 影响需 ack）。
_CUSTOM_FIELD_CODES: frozenset[str] = frozenset(
    {
        flow_commands.CODE_INVALID_CUSTOM_FIELD_CONFIG,
        flow_commands.CODE_INVALID_FIELD_DEFINITION,
        flow_commands.CODE_UNKNOWN_FIELD,
        flow_commands.CODE_FIELD_NOT_PROJECT_SELECTABLE,
        flow_commands.CODE_FIELD_LABEL_CONFLICT,
        flow_commands.CODE_FIELD_OPTION_IN_USE,
        flow_commands.CODE_FIELD_VALUE_IN_USE,
        flow_commands.CODE_ALL_PROJECTS_IMPACT_REQUIRES_ACK,
        flow_commands.CODE_FIELD_KEY_IMMUTABLE,
        flow_commands.CODE_FIELD_TYPE_LOCKED,
        flow_commands.CODE_FIELD_ENTITIES_IN_USE,
        flow_commands.CODE_FIELD_IN_USE,
        # 0.7.1 - #260 M3 - value surface codes
        flow_commands.CODE_FIELD_NOT_SELECTED_IN_PROJECT,
        flow_commands.CODE_FIELD_REQUIRED,
        flow_commands.CODE_FIELD_READONLY,
        flow_commands.CODE_FIELD_TYPE_MISMATCH,
        flow_commands.CODE_FIELD_VALUE_NOT_ALLOWED,
    }
)

#: 0.7.0 · #432 M1 · 事件自动化规则配置拒绝码（状态码取 ``commands._HTTP_STATUS``）：
#: 400 校验失败（``details.reason`` / ``details.field``）/ 404 规则不存在或已软删。
#: 0.7.0 · #432 M3 追加：409 ``automation_reference_conflict``（删被规则引用的状态 / 角色，
#: ``details.rule_ids`` 列出命中的未软删规则）。
_AUTOMATION_RULE_CODES: frozenset[str] = frozenset(
    {
        flow_commands.CODE_AUTOMATION_RULE_INVALID,
        flow_commands.CODE_AUTOMATION_RULE_NOT_FOUND,
        flow_commands.CODE_AUTOMATION_REFERENCE_CONFLICT,
    }
)

#: 0.3.0 · S1a · agent run 生命周期拒绝码（404 不存在/不可见；409 stale_attempt；
#: 400 provider_unsupported）—— 状态码同样取 ``commands._HTTP_STATUS`` 的单表。
_AGENT_RUN_CODES: frozenset[str] = frozenset(
    {
        errors.CODE_AGENT_RUN_NOT_FOUND,
        errors.CODE_STALE_ATTEMPT,
        errors.CODE_PROVIDER_UNSUPPORTED,
        errors.CODE_CHECKPOINT_NOT_FOUND,
        errors.CODE_CHECKPOINT_NOT_VERIFIED,
        errors.CODE_NO_VERIFIED_CHECKPOINT,
        errors.CODE_EFFECT_NOT_FOUND,
        errors.CODE_EFFECT_ALREADY_CONFIRMED,
        errors.CODE_EFFECT_UNKNOWN_REQUIRES_RECONCILE,
        errors.CODE_UNKNOWN_EFFECT,
        errors.CODE_ROUTE_NOT_FOUND,
        errors.CODE_ROUTE_NOT_AUTHORIZED,
        errors.CODE_ROUTE_UNAVAILABLE,
        errors.CODE_MODEL_NOT_ALLOWED,
        errors.CODE_PERMISSION_ESCALATION,
        errors.CODE_CONTEXT_FORK_REQUIRES_PARENT,
        errors.CODE_CONTEXT_CUT_INDEX_OUT_OF_RANGE,
        errors.CODE_CONTEXT_CUT_INDEX_MISMATCH,
        errors.CODE_CONTEXT_SECRET_DETECTED,
        errors.CODE_CONTEXT_PATH_TRAVERSAL,
        errors.CODE_CONTEXT_MANIFEST_TAMPERED,
        errors.CODE_CONTEXT_MANIFEST_IMMUTABLE,
        # 0.3.0 · S2b3 · 分支环境配方 / 指纹
        errors.CODE_ENV_RECIPE_NOT_FOUND,
        errors.CODE_ENV_RECIPE_INVALID,
        errors.CODE_ENV_NOT_VERIFIED,
        errors.CODE_ENV_FAILED,
        errors.CODE_ENV_DRIFT,
        errors.CODE_ENV_FINGERPRINT_FAILED,
        # 0.3.0 · F1 · env re-baseline（#208）
        errors.CODE_ENV_REBASELINE_NOT_ALLOWED,
        errors.CODE_ENV_REBASELINE_NOT_APPLICABLE,
        # 0.3.0 · S2c1 · progress 摘要命中的密钥模式
        errors.CODE_PROGRESS_SECRET_DETECTED,
        # 0.3.0 · S2c2 · run 指令消息 + 分支干预
        errors.CODE_RUN_NOT_ACTIVE,
        errors.CODE_MESSAGE_SECRET_DETECTED,
        errors.CODE_MESSAGE_NOT_DELIVERED,
        # 0.3.0 · S2d1 · 结构化 handoff manifest
        errors.CODE_HANDOFF_MANIFEST_INVALID,
        errors.CODE_HANDOFF_SECRET_DETECTED,
        errors.CODE_HANDOFF_RUN_NOT_SUCCEEDED,
        errors.CODE_HANDOFF_NOT_CURRENT_RUN,
        errors.CODE_HANDOFF_COMMIT_MISMATCH,
        errors.CODE_HANDOFF_HEAD_COMMIT_MISMATCH,
        errors.CODE_HANDOFF_PATCH_DIGEST_MISMATCH,
        # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工
        errors.CODE_ACCEPTANCE_ALREADY_OPEN,
        errors.CODE_ACCEPTANCE_STALE,
        errors.CODE_SELF_ACCEPTANCE_FORBIDDEN,
        errors.CODE_NOT_ACCEPTANCE_ASSIGNEE,
        errors.CODE_HANDOFF_MISSING,
        errors.CODE_REWORK_NOT_ALLOWED,
        # 0.3.0 · S2e1 · rebase 合回
        errors.CODE_ACCEPTANCE_REQUIRED,
        errors.CODE_MERGE_NOT_ALLOWED,
        errors.CODE_MERGE_CONFLICT,
        errors.CODE_MERGE_FAILED,
        errors.CODE_REVALIDATION_REQUIRED,
        errors.CODE_BRANCH_NOT_ACTIVE,
        errors.CODE_BRANCH_NO_ACTIVE_RUN,
        # 0.3.0 · S2e2 · 分支放弃
        errors.CODE_BRANCH_ALREADY_MERGED,
        errors.CODE_DISCARD_NOT_ALLOWED,
        errors.CODE_WORKTREE_CLEANUP_FAILED,
        # 0.3.0 · S2b2 · branch + worktree + file_scope
        errors.CODE_FILE_SCOPE_INVALID,
        errors.CODE_FILE_SCOPE_ABSOLUTE_PATH,
        errors.CODE_FILE_SCOPE_TRAVERSAL,
        errors.CODE_FILE_SCOPE_SYMLINK_ESCAPE,
        errors.CODE_FILE_SCOPE_CONFLICT,
        errors.CODE_GIT_WORKTREE_UNSUPPORTED,
        errors.CODE_WORKSPACE_MODE_NOT_ENGINEERING,
        errors.CODE_AGENT_BRANCH_NOT_GIT_REPOSITORY,
        errors.CODE_AGENT_BRANCH_BASE_COMMIT_INVALID,
        errors.CODE_AGENT_BRANCH_SNAPSHOT_FAILED,
        errors.CODE_AGENT_BRANCH_WORKSPACE_FAILED,
        errors.CODE_AGENT_BRANCH_NOT_FOUND,
    }
)

#: 0.3.0 · S2f · Story 解绑 / 归档切换守卫拒绝码（状态码取 ``commands._HTTP_STATUS``）。
_STORY_SWITCH_CODES: frozenset[str] = frozenset(
    {
        errors.CODE_STORY_BINDING_OWNED_BY_SESSION,
        errors.CODE_STORY_NOT_RESOLVED,
        errors.CODE_STORY_BINDING_NOT_FOUND,
        errors.CODE_CONFIRM_ARCHIVE_REQUIRED,
    }
)

_SUBJECT_FORBIDDEN_CODES: frozenset[str] = frozenset(
    {
        flow_subjects.CODE_FORBIDDEN_PROJECT,
        flow_subjects.CODE_FORBIDDEN_ROLE,
        errors.CODE_PROJECT_NOT_FOUND,
    }
)


def _credential_of(who: auth.Authenticated) -> flow_subjects.Credential:
    """认证结果 ⇒ 命令服务要的凭据对象（已验签，**不重算哈希**）。

    ``owner_uid`` 必须原样带过去：它是验收独立性的判据来源（``agent_keys.owner_uid``，
    由 ``flow/credentials.read_credential()`` 读出）—— 丢了它，授权链就只剩 uid，
    建验收会以 ``owner_unknown`` 全拒。

    ``authz_revision`` 同理必须原样带过去（#28 P1b）：命令服务的 ``_verify()`` 会
    用**同一个** :func:`shepherd.flow.subjects.verified_subject` 再判一次归属级，
    拿 0 去比绑定版本会把每一把正常凭据都判成 ``authz_stale``。

    ``acting_as`` 是 #51 P5a 的同一类事实：命令服务会**再判一次**授权级与项目级，
    丢了这个值，``owner`` 模式会在命令层静默降级成 ``self`` 模式（查错一组授权、
    算错一个人的角色）—— 方向恰好是提权。

    ``actor_uid``（#393）同理：人类 owner 带 ``agent:<uid>`` 时凭据是**派生出来的
    effective 智能体凭据**，真实操作者（human）只在这一格上。丢了它，审计就把
    「谁实际做的」记成了 effective 智能体的 uid。
    """
    return flow_subjects.build_credential(
        uid=who.uid,
        key_label=who.key_label,
        device_label=who.device_label,
        authz_epoch=who.authz_epoch,
        verified=True,
        owner_uid=who.owner_uid,
        authz_revision=who.authz_revision,
        acting_as=who.acting_as,
        actor_uid=who.audit_actor_uid,
    )


def _audit_actor_uid(who: auth.Authenticated) -> str:
    """审计账本里的**真实操作者**（#393）：代理调用记 actor（人类），不记 effective。

    授权 / 角色 / 任务条件按 effective（``who.uid``）判；审计账本（``domain_events``
    拒绝流水）记「谁实际做的」。非代理调用时两者是同一个人。
    """
    return who.audit_actor_uid


def _credential_actor_uid(credential: flow_subjects.Credential) -> str:
    """同 :func:`_audit_actor_uid`，入参换成已构造好的凭据。"""
    return credential.normalized_actor_uid


def _command_response(
    result: flow_commands.CommandResult,
    fields: tuple[str, ...],
) -> Response:
    """命令结果 ⇒ 响应：成功按契约 schema **投影**，失败翻成错误信封。"""
    if result.ok:
        payload = {name: result.data[name] for name in fields if name in result.data}
        return _json(int(result.http_status or 200), payload)
    raise _command_error(result)


def _command_error(result: flow_commands.CommandResult) -> errors.ApiError:
    """命令失败 ⇒ :class:`errors.ApiError`（**一处**映射，调用点不各自翻译）。

    ``message`` 不进信封：命令层的 message 面向运维（可能带 uid），而契约规定
    message 面向人、identity 不进 message。机器可读的事实全部走 ``details``。
    """
    code = str(result.code or "")
    data = dict(result.data or {})
    details = {key: value for key, value in data.items() if key != "message"}

    if code in _SUBJECT_FORBIDDEN_CODES:
        # 分界是「调用方知不知道这个项目存在」（见 errors.forbidden_role）：
        # 非成员 / 项目不存在 ⇒ 404，响应体逐字不泄露存在性；
        # **已是成员、只是角色不足** ⇒ 403 forbidden_role —— 再回 404 只会让他
        # 以为打错了 id，而审计与客户端都需要「缺的是角色」这条事实。
        level = str(data.get("failed_level") or "project_authorized")
        project_id = str(data.get("project_id") or "")
        if code == flow_subjects.CODE_FORBIDDEN_ROLE:
            return errors.forbidden_role(
                code, level=level, project_id=project_id, details=details
            )
        return errors.project_hidden(code, level=level, project_id=project_id)
    if code in flow_subjects.OWNERSHIP_CODES:
        # #28 P1b：命令层的归属级拒绝（``_verify()`` → ``_from_subject()``）在 API 层
        # 统一成 403 + 稳定 code。**不在这里登记**就会落进最后的
        # ``unmapped_command_code`` 分支变成 500（上一轮
        # ``DELETE /v1/projects/{id}`` 在未绑定 agent 下的复现路径）。
        return errors.ownership_denied(
            code,
            level=str(data.get("failed_level") or "ownership"),
            details=details,
        )
    if code in flow_subjects.GRANT_CODES:
        # #51 P5a：授权级（没授这项作用域 / owner 角色不够）同样是 403 + 稳定 code。
        # 同样**必须在这里登记**：命令层与接口层用的是同一个 gate，命令层的拒绝
        # 若不进这张表就会变成 500 ``unmapped_command_code``。
        return errors.grant_denied(
            code,
            level=str(data.get("failed_level") or "grant"),
            details=details,
        )
    if code in flow_subjects.ACTING_AS_CODES:
        # 身份维度的参数错 ⇒ 400（不是权限问题）
        return errors.acting_as_denied(
            code,
            level=str(data.get("failed_level") or "grant"),
            details=details,
        )
    if code in (
        flow_subjects.CODE_UNAUTHORIZED,
        flow_subjects.CODE_TOKEN_EXPIRED,
        flow_subjects.CODE_ACCOUNT_DISABLED,
    ):
        return errors.from_subject_code(code, level="authenticated")
    if code == flow_commands.CODE_MEMBER_NOT_FOUND:
        return errors.ApiError(
            code=errors.CODE_MEMBER_NOT_FOUND, http_status=404, details=details
        )
    if code == flow_commands.CODE_INVALID_ROLE:
        return errors.ApiError(
            code=errors.CODE_INVALID_ROLE, http_status=400, details=details
        )
    if code in (
        errors.CODE_IDENTITY_UNKNOWN,
        errors.CODE_IDENTITY_AMBIGUOUS,
        errors.CODE_IDENTITY_DISABLED,
        errors.CODE_IDENTITY_RESOLUTION_FAILED,
    ):
        # #149 · 成员标识解析不了 ⇒ 400 + resolver 的 distinct code（不是 404）
        return errors.ApiError(code=code, http_status=400, details=details)
    if code == flow_commands.CODE_LAST_OWNER:
        return errors.ApiError(
            code=errors.CODE_LAST_OWNER, http_status=409, details=details
        )
    if code in (
        flow_commands.CODE_SELF_ESCALATION,
        flow_commands.CODE_GRANT_TO_SUB_AGENT,
        flow_commands.CODE_SELF_APPROVAL,
        flow_commands.CODE_ROLE_EXCEEDS_OWNER,
    ):
        return errors.ApiError(code=code, http_status=403, details=details)
    if code == flow_commands.CODE_PENDING_HUMAN_APPROVAL:
        return errors.ApiError(
            code=errors.CODE_PENDING_HUMAN_APPROVAL, http_status=409, details=details
        )
    if code == flow_commands.CODE_TASK_NOT_FOUND:
        return errors.ApiError(code=errors.CODE_TASK_NOT_FOUND, http_status=404)
    if code == flow_commands.CODE_PHASE_NOT_FOUND:
        # 0.5.3 · #401 · PATCH /v1/phases/{phaseId}：Phase 不存在（与 flow/phase_graph.py 同串）
        return errors.ApiError(
            code=errors.CODE_PHASE_NOT_FOUND, http_status=404, details=details
        )
    if code == flow_commands.CODE_STORY_NOT_FOUND:
        return errors.ApiError(code=errors.CODE_STORY_NOT_FOUND, http_status=404)
    # 0.7.1 · #442 M6 · identity 属性写面：目标身份不存在 / HTTP override
    if code == flow_commands.CODE_IDENTITY_NOT_FOUND:
        return errors.ApiError(code=errors.CODE_IDENTITY_NOT_FOUND, http_status=404)
    if code == flow_commands.CODE_PLATFORM_ADMIN_REQUIRED:
        return errors.ApiError(
            code=errors.CODE_PLATFORM_ADMIN_REQUIRED,
            http_status=403,
            details=details,
        )
    if code == flow_commands.CODE_VERSION_NOT_FOUND:
        return errors.ApiError(code=errors.CODE_VERSION_NOT_FOUND, http_status=404)
    # 036 阶段 4 · 联调 Gate：绑定不存在 / 非 Integrator / 返工目标缺失
    if code == flow_commands.CODE_FLOW_BINDING_NOT_FOUND:
        return errors.ApiError(code=code, http_status=404, details=details)
    if code == flow_commands.CODE_NOT_INTEGRATOR:
        return errors.ApiError(code=code, http_status=403, details=details)
    if code in (flow_commands.CODE_REWORK_TARGET_REQUIRED, flow_commands.CODE_FLOW_GATE_INVALID):
        return errors.ApiError(code=code, http_status=400, details=details)
    if code in (
        flow_commands.CODE_INTEGRATION_GATE_REQUIRED,
        flow_commands.CODE_INTEGRATION_GATE_FAILED,
    ):
        return errors.ApiError(code=code, http_status=409, details=details)
    # 生命周期基座 · 绑定 / 迁移：状态码取命令服务的单表（``_HTTP_STATUS``）。
    if code in _LIFECYCLE_CODES:
        return errors.ApiError(
            code=code, http_status=flow_commands.http_status_for(code), details=details
        )
    if code in _AGENT_RUN_CODES:
        return errors.ApiError(
            code=code, http_status=flow_commands.http_status_for(code), details=details
        )
    if code in _STORY_SWITCH_CODES:
        return errors.ApiError(
            code=code, http_status=flow_commands.http_status_for(code), details=details
        )
    if code in _SUBSCRIPTION_CODES:
        # 0.5.0 · #317 4B：订阅码的状态档位取命令层单表（404 / 400 / 403）
        return errors.ApiError(
            code=code, http_status=flow_commands.http_status_for(code), details=details
        )
    if code in _CUSTOM_FIELD_CODES:
        # 0.7.1 · #260 M2：自定义字段码（400 校验 / 404 unknown_field / 409 冲突族）。
        # 状态取命令结果给的（同一个 unknown_field 在定义面 404、在选择面 400）。
        return errors.ApiError(
            code=code,
            http_status=int(result.http_status or flow_commands.http_status_for(code)),
            details=details,
        )
    if code in _AUTOMATION_RULE_CODES:
        # 0.7.0 · #432 M1：自动化规则配置码（400 校验失败 / 404 不存在或已软删）
        return errors.ApiError(
            code=code, http_status=flow_commands.http_status_for(code), details=details
        )
    if code in _SPRINT_CODES:
        # 0.7.2 · 迁移 070 · Sprint 码（404 sprint_not_found / 403 sprint_disabled /
        # 409 sprint_closed / sprint_state_conflict / sprint_has_open_issues / sprint_conflict）
        return errors.ApiError(
            code=code,
            http_status=int(result.http_status or flow_commands.http_status_for(code)),
            details=details,
        )
    if code == flow_commands.CODE_ISSUE_ARCHIVED:
        # 0.7.2 · §8.5：已归档 Issue 不能改 Sprint（与「改目标版本」同码同状态）
        return errors.ApiError(code=code, http_status=409, details=details)
    # 批次 D：交付 / 验收资源不存在（404 与「不支持这个动作」严格区分）
    if code == flow_commands.CODE_DELIVERY_NOT_FOUND:
        return errors.ApiError(code=errors.CODE_DELIVERY_NOT_FOUND, http_status=404)
    if code == flow_commands.CODE_ACCEPTANCE_NOT_FOUND:
        return errors.ApiError(code=errors.CODE_ACCEPTANCE_NOT_FOUND, http_status=404)
    # 批次 D：验收语义码。403 两码都是「人不对」，409 是「这张验收已经结束」——
    # 客户端按 code 分支（403 换人，409 换一张验收），所以不许合并成一个码。
    if code in (flow_commands.CODE_SELF_ACCEPTANCE_DENIED, flow_commands.CODE_OWNER_UNKNOWN):
        return errors.ApiError(code=code, http_status=403, details=details)
    if code in (flow_commands.CODE_ACCEPTANCE_CLOSED,):
        return errors.ApiError(code=code, http_status=409, details=details)
    if code in (
        flow_subjects.CODE_NOT_TASK_RESPONSIBLE,
        flow_subjects.CODE_NOT_TASK_ASSIGNEE,
    ):
        # 两个 403 的语义不同（责任 / 被派人），客户端按 code 分支，不合并
        return errors.ApiError(code=code, http_status=403, details=details)
    if code == flow_commands.CODE_INVALID_ARGUMENT:
        return errors.ApiError(
            code=errors.CODE_INVALID_ARGUMENT, http_status=400, details=details
        )
    # 0.6.0 · #407 M1c · 全局工作流配置：校验失败 400 / 不存在 404
    if code in (
        flow_commands.CODE_INVALID_WORKFLOW_CONFIG,
        flow_commands.CODE_WORKFLOW_NOT_FOUND,
    ):
        return errors.ApiError(
            code=code, http_status=flow_commands.http_status_for(code), details=details
        )
    if code in _BINDING_SCOPE_CODES:
        return errors.ApiError(code=code, http_status=400, details=details)
    if code in _CONFLICT_CODES:
        return errors.ApiError(
            code=code, http_status=int(result.http_status or 409), details=details
        )
    if code == flow_commands.CODE_INTERNAL_ERROR:
        return errors.internal_error(str(data.get("message") or ""))
    # 未登记的码不猜：500 + 点名，宁可显眼也别拿别的码蒙混（客户端会走错分支）
    return errors.internal_error(f"unmapped_command_code:{code or 'empty'}")


#: 写请求的路径参数 → 审计里的资源类型。按「主资源」优先级排列：一条路径上只取
#: 第一个命中的参数（任务级写操作即使下面挂着 delivery/acceptance，也记到 task 上）。
_WRITE_RESOURCE_PARAMS: tuple[tuple[str, str], ...] = (
    ("taskId", "task"),
    ("deliveryId", "delivery"),
    ("acceptanceId", "acceptance"),
    ("runId", "run"),
    ("claimId", "claim"),
    ("subscriptionId", "subscription"),
    # 0.7.0 · #432 M1 · 自动化规则（路径参数 `ruleId`）
    ("ruleId", "automation_rule"),
    ("issueId", "issue"),
    ("storyId", "story"),
    # 0.6.0 · #407 M1c · 全局工作流配置的资源键（路径参数 `key` / `policyKey`）
    ("policyKey", "workflow_policy"),
    ("key", "workflow_config"),
    # 0.8.2 · #541 · 项目级写路由（`/v1/projects/{projectId}*`）：主资源是项目本身。
    # 排在所有更具体的资源之后 —— 一条路径上只取第一个命中的参数（任务级写操作
    # 即使挂在项目路径下也记到 task 上）。
    ("projectId", "project"),
)

#: 业务 4xx 拒绝的闭集（设计 §2.2）：401（无主体）/ 未路由 404/405 / 5xx / 读请求 4xx 不记。
_REJECTION_HTTP_STATUSES: frozenset[int] = frozenset({400, 403, 404, 409, 412, 415, 422})


def _write_resource_from_params(path_params: Mapping[str, str]) -> tuple[str, str]:
    """路径参数 ⇒ ``(resource_type, resource_id)``（只从路径参数取名，不查库）。"""
    for param, resource_type in _WRITE_RESOURCE_PARAMS:
        value = str(path_params.get(param) or "")
        if value:
            return resource_type, value
    return "request", ""


def _write_resource(request: WriteRequest) -> tuple[str, str]:
    """写请求 ⇒ ``(resource_type, resource_id)``（只从路径参数取名）。

    拒绝发生时项目可能压根解析不到（``project_not_found``），所以不能指望命令层
    回传资源 id —— 路径参数是唯一在拒绝之前就确定的事实。
    """
    return _write_resource_from_params(request.path_params)


def _rejection_scalar(conn: sqlite3.Connection, sql: str, value: str) -> str:
    """``SELECT <one col> FROM … WHERE … = ?`` ⇒ 字符串（查不到 / 出错 ⇒ ``""``）。"""
    try:
        row = conn.execute(sql, (value,)).fetchone()
    except sqlite3.Error:
        return ""
    return str(row[0] or "") if row is not None else ""


def _rejection_project_of(conn: sqlite3.Connection, kind: str, value: str) -> str:
    """按资源类型沿归属链找到 ``issues.project_id``（只读；解不出 ⇒ ``""``）。

    业务冲突记账专用（#541）：命令层的 ``_fail`` 不带 ``project_id``（响应体不许改），
    所以这一侧按路径参数查一次 —— 任务 → issue、阶段 → issue、运行 / 领取 / 交付 →
    任务、验收 → 交付 → 任务，任一环查不到就停。
    """
    if not value:
        return ""
    try:
        if kind == "issue":
            return reads.project_of_story(conn, value)
        if kind == "phase":
            issue_id = _rejection_scalar(
                conn, "SELECT issue_id FROM flow_phases WHERE id = ?", value
            )
            return reads.project_of_story(conn, issue_id) if issue_id else ""
        if kind == "task":
            issue_id = _rejection_scalar(
                conn, "SELECT issue_id FROM flow_tasks WHERE id = ?", value
            )
            return reads.project_of_story(conn, issue_id) if issue_id else ""
        if kind == "run":
            task_id = _rejection_scalar(conn, "SELECT task_id FROM runs WHERE run_id = ?", value)
            return _rejection_project_of(conn, "task", task_id)
        if kind == "claim":
            task_id = _rejection_scalar(
                conn, "SELECT task_id FROM task_claims WHERE claim_id = ?", value
            )
            return _rejection_project_of(conn, "task", task_id)
        if kind == "delivery":
            task_id = _rejection_scalar(
                conn,
                "SELECT task_id FROM delivery_manifests WHERE delivery_id = ?",
                value,
            )
            return _rejection_project_of(conn, "task", task_id)
        if kind == "acceptance":
            delivery_id = _rejection_scalar(
                conn,
                "SELECT delivery_id FROM acceptance_tasks WHERE acceptance_id = ?",
                value,
            )
            return _rejection_project_of(conn, "delivery", delivery_id)
    except sqlite3.Error:
        return ""
    return ""


#: 路径参数 → 归属解析的输入种类（按具体程度排序；命中第一个非空参数即停）。
_REJECTION_PROJECT_PARAMS: tuple[tuple[str, str], ...] = (
    ("taskId", "task"),
    ("runId", "run"),
    ("claimId", "claim"),
    ("deliveryId", "delivery"),
    ("acceptanceId", "acceptance"),
    ("phaseId", "phase"),
    ("issueId", "issue"),
    ("storyId", "issue"),
)


def _rejection_project_from_params(
    conn: sqlite3.Connection, params: Mapping[str, str]
) -> str:
    """路径参数 ⇒ 项目 id（业务冲突记账用；``projectId`` 直接返回，查不到 ⇒ ``""``）。"""
    project_id = str((params or {}).get("projectId") or "")
    if project_id:
        return project_id
    for param, kind in _REJECTION_PROJECT_PARAMS:
        value = str((params or {}).get(param) or "")
        if value:
            return _rejection_project_of(conn, kind, value)
    return ""


def _record_write_denial(
    error: errors.ApiError,
    request: WriteRequest,
    *,
    actor_uid: str,
    audit_path: str | None,
) -> None:
    """写侧的**项目级拒绝** ⇒ 一条 ``write.denied`` 审计（**不改变响应**）。

    ``audit_details`` 是真实原因（``forbidden_project`` / ``forbidden_role`` /
    ``project_not_found``）、失败层级（``failed_level``）与 ``project_id`` 的唯一
    来源 —— 它们本来就在 :func:`errors.project_hidden` / :func:`errors.forbidden_role`
    里算好了，这里只负责原样搬进账本（字段够用，表结构不动）。

    ``project_id`` 从 ``audit_details`` 来（命令层把主体核验时的项目 id 带回来了）：
    按项目聚合拒绝事件时缺这一格就等于漏掉整条写侧。解不出就是空串 ——
    拒绝路径上不再查库、不猜。

    **没有** ``audit_details.reason`` ⇒ 不记：那不是「项目身份/角色」这一层的拒绝，
    而是业务冲突（409）或别的 403，混进拒绝账本只会把信号稀释成噪声。

    审计写失败不影响响应（``audit_sink.record_denial`` 自己降级成 WARNING）——
    与读侧同一纪律：审计不得把 404 变成 500。
    """
    reason = str(error.audit_details.get("reason") or "")
    if not reason:
        return
    resource_type, resource_id = _write_resource(request)
    # 404 的那一族对外/对内状态不同（对外 404 不泄露存在性）；403 的那一族内对外
    # 都是 403，账本上不必再区分——note 如实写明，读账的人不用去猜口径。
    hidden = int(error.http_status) == 404
    audit_sink.record_denial(
        action="write.denied",
        resource_type=resource_type,
        resource_id=resource_id,
        actor_uid=actor_uid,
        project_id=str(error.audit_details.get("project_id") or ""),
        request_id=request.request_id,
        code=reason,
        endpoint=request.path,
        method=request.method,
        http_status=int(error.http_status),
        audit_status=int(error.audit_status or 403),
        level=str(error.audit_details.get("failed_level") or ""),
        note=(
            "对外 404 为不泄露存在性；审计记录真实拒绝原因"
            if hidden
            else "对外 403：调用方已是项目成员，拒绝只说明角色不足"
        ),
        path=audit_path,
    )


#: 已接上命令服务的 handler（**唯一**注册点：路由表里的 handler 名 → 方法）。
_WRITE_HANDLERS: dict[str, Callable[..., Response]] = {
    "create_issue": ApiApp._create_issue,
    # 0.7.1 · #442 M6 · identity 全局属性（PUT /v1/identities/{uid}/attributes）
    "set_identity_attributes": ApiApp._set_identity_attributes,
    # Issue 编辑（#43 + #47）：PATCH /v1/issues/{issueId}
    "update_issue": ApiApp._update_issue,
    "claim_task": ApiApp._claim_task,
    "release_claim": ApiApp._release_claim,
    "start_run": ApiApp._start_run,
    "run_heartbeat": ApiApp._run_heartbeat,
    "run_block": ApiApp._run_block,
    "run_stop_request": ApiApp._run_stop_request,
    "run_stop_confirm": ApiApp._run_stop_confirm,
    "submit_delivery": ApiApp._submit_delivery,
    "create_acceptance": ApiApp._create_acceptance,
    "record_verdict": ApiApp._record_verdict,
    "record_gate_decision": ApiApp._record_gate_decision,
    "bind_flow": ApiApp._bind_flow,
    "supersede_binding": ApiApp._supersede_binding,
    "transition_issue": ApiApp._transition_issue,
    # 0.7.0 · #434 M5 · 管理员状态纠错（maintainer+）
    "correct_issue_status": ApiApp._correct_issue_status,
    # 0.6.0 · #407 M1c · 全局工作流配置（状态 / 角色 / 策略 / 预设 / 项目绑定）
    "create_workflow_status": ApiApp._create_workflow_status,
    "update_workflow_status": ApiApp._update_workflow_status,
    "delete_workflow_status": ApiApp._delete_workflow_status,
    "create_workflow_role": ApiApp._create_workflow_role,
    "update_workflow_role": ApiApp._update_workflow_role,
    "delete_workflow_role": ApiApp._delete_workflow_role,
    "create_workflow_policy": ApiApp._create_workflow_policy,
    "clone_workflow_policy": ApiApp._clone_workflow_policy,
    "rebind_issue_policies": ApiApp._rebind_issue_policies,
    "update_workflow_policy": ApiApp._update_workflow_policy,
    "set_workflow_role_preset": ApiApp._set_workflow_role_preset,
    "set_project_workflow_binding": ApiApp._set_project_workflow_binding,
    # 0.6.0 · #419 · 项目自定义角色启用选择
    "set_project_role_selection": ApiApp._set_project_role_selection,
    # 0.7.0 · #432 M1 · 事件自动化规则配置（创建 / 修改或启停 / 软删）
    "create_automation_rule": ApiApp._create_automation_rule,
    "update_automation_rule": ApiApp._update_automation_rule,
    "delete_automation_rule": ApiApp._delete_automation_rule,
    # 0.7.1 · #260 M2 · 自定义字段（全局定义写入 / 项目字段选择）
    "create_custom_field": ApiApp._create_custom_field,
    "update_custom_field": ApiApp._update_custom_field,
    "archive_custom_field": ApiApp._archive_custom_field,
    "set_project_field_selection": ApiApp._set_project_field_selection,
    # 0.7.1 - #260 M3 - custom field values (issue / task write surface)
    "set_issue_custom_fields": ApiApp._set_issue_custom_fields,
    "set_task_custom_fields": ApiApp._set_task_custom_fields,
    "clear_issue_custom_field": ApiApp._clear_issue_custom_field,
    "clear_task_custom_field": ApiApp._clear_task_custom_field,
    # 054（0.4.0）· Issue 级 Review / QA 门禁判定
    "issue_review": ApiApp._issue_review,
    "issue_qa": ApiApp._issue_qa,
    "issue_gate_late_verdict": ApiApp._issue_gate_late_verdict,
    "assign_issue": ApiApp._assign_issue,
    "reassign_task": ApiApp._reassign_task,
    "decline_task": ApiApp._decline_task,
    # 053（0.4.0 · #284）：Task 生命周期 —— 追加 / 取消 / 拒绝
    "append_task": ApiApp._append_task,
    "cancel_task": ApiApp._cancel_task,
    "refuse_task": ApiApp._refuse_task,
    # 0.6.0 · #411 · 同项目跨 Issue 移动 Task
    "move_task": ApiApp._move_task,
    "rekey_task": ApiApp._rekey_task,
    # 0.5.3 · #401 · Task / Phase 标题编辑（PATCH）
    "update_task_title": ApiApp._update_task,
    "update_phase_title": ApiApp._update_phase,
    # 0.4.5 · #362 · Task 自完成（assignee 自测完成）
    "complete_task": ApiApp._complete_task,
    "update_project": ApiApp._update_project,
    "update_task_settings": ApiApp._update_task_settings,
    "update_issue_gate_policy": ApiApp._update_issue_gate_policy,
    "set_project_display_name": ApiApp._set_project_display_name,
    "delete_project": ApiApp._delete_project,
    "batch_delete_issues": ApiApp._batch_delete_issues,
    "create_version": ApiApp._create_version,
    "update_version": ApiApp._update_version,
    "start_version": ApiApp._start_version,
    "archive_version": ApiApp._archive_version,
    "release_version": ApiApp._release_version,
    "set_target_version": ApiApp._set_target_version,
    "clear_target_version": ApiApp._clear_target_version,
    # 0.7.2 · 迁移 070 · Sprint（§8.5）
    "create_sprint": ApiApp._create_sprint,
    "update_sprint": ApiApp._update_sprint,
    "start_sprint": ApiApp._start_sprint,
    "close_sprint": ApiApp._close_sprint,
    "set_sprint": ApiApp._set_sprint,
    "clear_sprint": ApiApp._clear_sprint,
    # #128 项目成员管理
    "put_project_member": ApiApp._put_project_member,
    "delete_project_member": ApiApp._delete_project_member,
    # 0.3.0 · S2b2 · branch + worktree + file_scope
    "agent_branch_create": ApiApp._agent_branch_create,
    # 0.3.0 · S2b3 · branch env recipe
    "agent_branch_env_verify": ApiApp._agent_branch_env_verify,
    "agent_branch_env_cleanup": ApiApp._agent_branch_env_cleanup,
    "agent_branch_env_rebaseline": ApiApp._agent_branch_env_rebaseline,
    # 0.3.0 · S1a · agent run 生命周期
    "agent_run_create": ApiApp._agent_run_create,
    # 0.3.0 · S2a · route 解析预览（只解析不落库）
    "agent_run_preview": ApiApp._agent_run_preview,
    # 0.3.0 · S2b1 · context manifest（preview 只解析 / attach write-once）
    "agent_context_preview": ApiApp._agent_context_preview,
    "agent_context_attach": ApiApp._agent_context_attach,
    "agent_run_claim": ApiApp._agent_run_claim,
    "agent_run_heartbeat": ApiApp._agent_run_heartbeat,
    "agent_run_finish": ApiApp._agent_run_finish,
    "agent_run_cancel": ApiApp._agent_run_cancel,
    # 0.3.0 · S1b · checkpoint / effect / reconcile / pause / resume
    "agent_checkpoint_create": ApiApp._agent_checkpoint_create,
    "agent_checkpoint_verify": ApiApp._agent_checkpoint_verify,
    "agent_checkpoint_invalidate": ApiApp._agent_checkpoint_invalidate,
    "agent_effect_intent": ApiApp._agent_effect_intent,
    "agent_effect_resolve": ApiApp._agent_effect_resolve,
    "agent_effect_reconcile": ApiApp._agent_effect_reconcile,
    "agent_run_pause": ApiApp._agent_run_pause,
    "agent_run_resume": ApiApp._agent_run_resume,
    # 0.3.0 · S2c1 · progress + wake inbox ack
    "agent_run_progress": ApiApp._agent_run_progress,
    "agent_run_wake_ack": ApiApp._agent_run_wake_ack,
    # 0.3.0 · S2c2 · run 指令消息 + 分支干预
    "agent_run_message_create": ApiApp._agent_run_message_create,
    "agent_run_messages_ack": ApiApp._agent_run_messages_ack,
    # 0.3.0 · S2d1 · 结构化 handoff manifest
    "agent_run_handoff": ApiApp._agent_run_handoff,
    # 0.3.0 · S2d2 · 验收任务 / 复核结论 / 返工
    "agent_branch_acceptance_task_create": ApiApp._agent_branch_acceptance_task_create,
    "agent_branch_review": ApiApp._agent_branch_review,
    "agent_branch_rework": ApiApp._agent_branch_rework,
    # 0.3.0 · S2e1 · rebase 合回
    "agent_branch_merge": ApiApp._agent_branch_merge,
    # 0.3.0 · S2e2 · 分支放弃
    "agent_branch_discard": ApiApp._agent_branch_discard,
    # 0.3.0 · S2f · Story 解绑 / 归档切换守卫
    "story_switch_request": ApiApp._story_switch_request,
    "story_switch_decision": ApiApp._story_switch_decision,
    "agent_branch_pause": ApiApp._agent_branch_pause,
    "agent_branch_resume": ApiApp._agent_branch_resume,
    "agent_branch_cancel": ApiApp._agent_branch_cancel,
    "agent_branch_message_create": ApiApp._agent_branch_message_create,
    # 0.5.0 · #317 4B · 内核事件订阅定义（创建 / 更新 / 暂停 / 恢复 / 重置游标 / 删除）
    "create_subscription": ApiApp._create_subscription,
    "update_subscription": ApiApp._update_subscription,
    "pause_subscription": ApiApp._pause_subscription,
    "resume_subscription": ApiApp._resume_subscription,
    "reset_subscription_cursor": ApiApp._reset_subscription_cursor,
    "delete_subscription": ApiApp._delete_subscription,
}

#: 归属类写操作的 handler 表（#28 P2a）。与 :data:`_WRITE_HANDLERS` 分开的**理由**：
#: 这些操作写的是**身份账本**（``identity.db``），不经过 ``flow/commands.py`` 的
#: ``BEGIN IMMEDIATE`` 事务，也不做 flow 侧幂等；它们需要 ``Authenticated``
#: （要 ``kind`` 区分 agent / human），而不是命令层要的 ``Credential``。
#: 🔴 身份一律来自凭据：请求体不参与身份判定（``credential`` 就是唯一来源）。
_OWNERSHIP_WRITE_HANDLERS: dict[str, Callable[..., Response]] = {
    # 0.9.1 · #593 · M2 · 身份开通（``POST /v1/identities``）：写身份账本的
    # 归属 / 授权 / 事件（不经过 ``flow/commands.py``），需要 ``Authenticated``。
    "create_agent_identity": ApiApp._create_agent_identity,
    # 0.9.1 · #593 · M3 · owner key 端点（``POST /v1/agents/{agentUid}/keys`` /
    # ``.../keys/rotate``）：owner 判据是身份账本语义，跨库写入交给
    # ``identity_provisioning``（本层一条 SQL 都不写）。
    "create_agent_key": ApiApp._create_agent_key,
    "rotate_agent_key": ApiApp._rotate_agent_key,
    "request_ownership": ApiApp._request_ownership,
    "confirm_ownership": ApiApp._confirm_ownership,
    "reject_ownership": ApiApp._reject_ownership,
    # #28 P2b · 撤销（``DELETE /v1/agents/{agentUid}/ownership``）
    "revoke_ownership": ApiApp._revoke_ownership,
    # #51 P5b · owner 自管授权（``PUT /v1/agents/{agentUid}/ownership/grants``）
    "set_ownership_grants": ApiApp._set_ownership_grants,
    # #395 · 默认授权开关（``PUT /v1/agents/{agentUid}/ownership/default-authorization``）
    "set_default_authorization": ApiApp._set_default_authorization,
    # #386 · 身份昵称（``PATCH /v1/identities/{uid}``）：写身份账本、不经过
    # ``flow/commands.py``，需要 ``Authenticated``（``kind`` / 本人判定）。
    "update_identity_nickname": ApiApp._update_identity_nickname,
}

#: #110b · owner-tier 项目动作审批的决策端点（写侧直接拿 ``Authenticated``，
#: 需要 ``who.kind`` / 账户事实判定「是否 active human owner」，不经过命令服务）。
_APPROVAL_WRITE_HANDLERS: dict[str, Callable[..., Response]] = {
    "decide_project_action_approval": ApiApp._decide_project_action_approval,
}


#: 契约真源在仓储里的相对位置（安装后也可用 ``SHEPHERD_API_CONTRACT_PATH`` 覆盖）。
CONTRACT_RELPATH = Path("docs") / "contracts" / "api-v1.yaml"


def contract_path() -> Path:
    override = os.environ.get("SHEPHERD_API_CONTRACT_PATH", "").strip()
    if override:
        return Path(override)
    return Path(__file__).resolve().parents[3] / CONTRACT_RELPATH


#: ``/openapi.json`` 的解析缓存：``(路径, mtime_ns, 字节数, 文档)``。
#: 只按文件指纹失效 —— 换契约文件 / 改内容立刻重读，不做「进程内永久缓存」
#: （那等于把真源钉在启动那一刻）。线程安全：整体赋值是原子的，最坏情况是
#: 两个请求各解析一次。
_OPENAPI_CACHE: tuple[str, int, int, dict[str, Any]] | None = None


def openapi_document(path: str | Path | None = None) -> dict[str, Any]:
    """把契约 yaml **原样**转成 JSON 可序列化的文档（``/openapi.json`` 的唯一来源）。

    单一真源：这里**不增删任何字段、不改写任何值**。手抄第二份契约的后果不是
    「文档过期」，而是客户端照着分叉的文档生成代码，然后对着一台正确的服务
    「调不通」。

    解析失败 ⇒ 500 ``internal_error``（宁可显眼，也不发一份残缺契约）。
    """
    import yaml  # 延迟导入：服务运行期只有这个端点需要 yaml

    target = Path(path) if path is not None else contract_path()
    stat = target.stat()
    fingerprint = (str(target), int(stat.st_mtime_ns), int(stat.st_size))
    global _OPENAPI_CACHE
    cached = _OPENAPI_CACHE
    if cached is not None and cached[:3] == fingerprint:
        return cached[3]
    try:
        document = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # noqa: BLE001 - 契约坏了要显式报，不静默降级
        raise errors.internal_error(f"contract_unreadable:{type(exc).__name__}") from exc
    if not isinstance(document, dict):
        raise errors.internal_error("contract_not_an_object")
    _OPENAPI_CACHE = (*fingerprint, document)
    return document


def contract_operations(path: str | Path | None = None) -> frozenset[str]:
    """契约里的全部操作，形如 ``"POST /v1/tasks/{taskId}/claims"``。

    **从 yaml 读，不手抄**：契约加了操作而实现没跟上，差集立刻非空 ——
    这条是「契约 ↔ 实现」一致性的唯一真源。
    """
    import yaml  # 延迟导入：服务运行期不需要 yaml，自检与契约测试才需要

    target = Path(path) if path is not None else contract_path()
    document = yaml.safe_load(target.read_text(encoding="utf-8")) or {}
    return frozenset(
        f"{method.upper()} {template}"
        for template, item in (document.get("paths") or {}).items()
        if isinstance(item, dict)
        for method in item
        if str(method).lower() in _HTTP_METHODS
    )


def served_operations() -> frozenset[str]:
    """**真正实现**了的操作：读侧 + 已接上命令服务的写侧（全部契约操作）。"""
    return frozenset(spec.key for spec in _READ_ROUTES + _IMPLEMENTED_WRITE_ROUTES)


def implemented_write_operations() -> frozenset[str]:
    """已接上 ``flow/commands.py`` 的写操作（**不是**路由表里全部写操作）。"""
    return frozenset(spec.key for spec in _IMPLEMENTED_WRITE_ROUTES)


def routed_operations() -> frozenset[str]:
    """路由表里**有处理器**的全部操作（读侧实现 + 写侧：已实现 / 501 占位）。"""
    return frozenset(spec.key for spec in _ROUTES)


def pending_operations() -> frozenset[str]:
    """契约里已声明、实现里尚未落地的操作（批次 E 之后为空集）。"""
    return frozenset(spec.key for spec in _PENDING_WRITE_ROUTES + _PENDING_READ_ROUTES)


def contract_coverage(path: str | Path | None = None) -> dict[str, Any]:
    """算一遍「契约 ↔ 实现」的覆盖度（``python -m shepherd.api --check`` 用它）。"""
    operations = contract_operations(path)
    served = served_operations()
    covered = operations & served
    return {
        "contract_covered": f"{len(covered)}/{len(operations)}",
        "covered": sorted(covered),
        "pending": sorted(operations - served),
        "uncontracted": sorted(served - operations),
    }


def _json(status: int, payload: Any, *, headers: Mapping[str, str] | None = None) -> Response:
    merged = {
        "Content-Type": "application/json; charset=utf-8",
        "Cache-Control": "no-store",
    }
    merged.update(dict(headers or {}))
    return Response(status=status, payload=payload, headers=merged)


def _error_response(exc: errors.ApiError, request_id: str) -> Response:
    response = _json(exc.http_status, exc.envelope(request_id))
    response.headers["X-Request-Id"] = request_id
    return response


__all__ = [
    "ApiApp",
    "CONTRACT_RELPATH",
    "Config",
    "FORBIDDEN_PARAMS",
    "IDENTITY_RESOLVE_MAX",
    "ISSUE_TASK_COUNTS_MAX",
    "LEASE_SECONDS_MAX",
    "LEASE_SECONDS_MIN",
    "RELEASE_REASONS",
    "Response",
    "RouteSpec",
    "SERVICE_NAME",
    "SERVICE_VERSION",
    "WriteRequest",
    "build_write_request",
    "contract_coverage",
    "contract_operations",
    "contract_path",
    "implemented_write_operations",
    "openapi_document",
    "pending_operations",
    "routed_operations",
    "served_operations",
]
