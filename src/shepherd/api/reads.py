"""对外 API · 读模型（**只读 SQL，过滤全部下推**）。

契约：``docs/contracts/api-v1.yaml``（``Project`` / ``Issue`` / ``IssueDetail`` /
``FlowInstance`` / ``Event``）

四条纪律（每条都有对应测试）：

1. **过滤在 SQL 里，不在 Python 里**：成员判定是查询内的 ``EXISTS (project_members …)``，
   绝不「先拉全量再筛」。``project_ids`` 只可能来自 ``project_members`` 的查询结果，
   **不接受客户端传入**（接口层也不接受该参数，见 :mod:`shepherd.api.app`）。
2. **keyset 游标，禁止 offset**：排序键与索引一致
   （``idx_fs_project_page(project_id, updated_at, id)``），游标里带 ``s``（作用域），
   换到另一个项目/另一种筛选复用同一游标 ⇒ 400 ``invalid_cursor``。
3. **状态原值透传**：这里不出现任何「open 当 in_progress」之类的映射。
4. **零写 SQL**：本模块只有 ``SELECT``。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Iterable

from shepherd.api import branch_audit
from shepherd.api import db as db_access
from shepherd.api import errors
from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import agent_branch_store as branch_store
from shepherd.flow import authz
from shepherd.flow import claim_identity as claim_identity_store
from shepherd.flow import claim_lease_expiry as claim_lease_store
from shepherd.flow import events as event_store
from shepherd.flow import field_query as field_query_store
from shepherd.flow import field_selection
from shepherd.flow import field_values as field_value_store
from shepherd.flow import grant_policy
from shepherd.flow import gate_results as gate_store
from shepherd.flow import idempotency
from shepherd.flow import issue_gates as issue_gate_store
from shepherd.flow import lifecycle_actions as lifecycle_actions_store
from shepherd.flow import lifecycle_vocabulary as lifecycle_vocab
from shepherd.flow import pagination
from shepherd.flow import task_keys as task_key_store
from shepherd.flow import task_lifecycle as task_lifecycle_store
from shepherd.flow import phase_graph
from shepherd.flow import projects as project_store
from shepherd.flow import status_policy
from shepherd.flow import subjects as subject_store
from shepherd.flow import subscriptions as subscription_policy
from shepherd.flow import sprints as sprint_store
from shepherd.flow import versions as version_store

#: 读动作名（与 ``authz.ACTION_MIN_ROLE`` 对应）。
ACTION_PROJECT_READ = "project:read"
ACTION_ISSUE_READ = "issue:read"
ACTION_VERSION_READ = "version:read"
#: 0.7.2 · 迁移 070 · Sprint 读（§8.7）：与 version:read 同档（reporter 及以上）
ACTION_SPRINT_READ = "sprint:read"
#: 0.8.2 · #541 · 拒绝审计读面（``GET /v1/projects/{projectId}/audit/rejections``）：
#: 维护者档（maintainer / owner），developer / reporter 不足。
ACTION_AUDIT_READ = "audit:read"
ACTION_STORY_READ = ACTION_ISSUE_READ  # 兼容别名（deprecated）


def roles_at_least(action: str) -> tuple[str, ...]:
    """该动作允许的角色集合（从 ``authz.ROLE_ORDER`` 推导，不抄一份角色表）。"""
    need = authz.ACTION_MIN_ROLE.get(action)
    if need is None or need not in authz.ROLE_ORDER:
        raise errors.internal_error(f"unknown_action:{action}")
    floor = authz.ROLE_ORDER[need]
    return tuple(role for role, rank in authz.ROLE_ORDER.items() if rank >= floor)


def _role_placeholders(action: str) -> tuple[str, tuple[str, ...]]:
    roles = roles_at_least(action)
    return ",".join("?" for _ in roles), roles


# ── 游标 ─────────────────────────────────────────────────────────────────

def decode_keyset(
    cursor: str | None,
    *,
    scope: str,
    secret: str | bytes | None,
    key_len: int = 2,
) -> list[Any]:
    """解游标并校验作用域；任何异常形态 ⇒ 400 ``invalid_cursor``。

    ``scope`` 绑进签名内容：游标不是「万能的 whence」，它是**这一次查询**的位置。
    把 A 项目的游标拿去查 B 项目必须被拒 —— 否则越权者能借游标推断别的项目有多少条。

    ``key_len``：该查询的 keyset 键个数。既有列表是 2（``updated_at`` / ``id`` 或
    对应排序键 + ``id``）；0.7.1 · #260 M5 的字段排序是 3
    （``(has_value, sort_value, id)``）—— 形状不对同样 400（不猜测缺哪个键）。
    """
    if not cursor:
        return []
    try:
        payload = pagination.decode_cursor(cursor, secret=secret)
    except pagination.PageError as exc:
        raise errors.invalid_cursor(exc.code) from exc
    if str(payload.get("s") or "") != scope:
        raise errors.invalid_cursor("scope_mismatch")
    keys = payload.get("k")
    if not isinstance(keys, list) or len(keys) != key_len:
        raise errors.invalid_cursor("keyset_shape")
    return keys


def _paginate(
    rows: list[sqlite3.Row],
    *,
    limit: Any,
    item_fn,
    key_fn,
    scope: str,
    secret: str | bytes | None,
) -> dict[str, Any]:
    """多取一条判「还有下一页」，游标只由**本页最后一条**生成。

    行 → 契约形状的转换放在这里（``item_fn``）：游标键取自**原始行**，
    不用「先转成 dict 再按值反查」—— 那样一旦两条记录字段完全一致就会错位。
    """
    page_size = pagination.clamp_limit(limit)
    has_more = len(rows) > page_size
    kept = rows[:page_size]
    items = [item_fn(row) for row in kept]
    next_cursor = None
    if has_more and kept:
        keys = list(key_fn(kept[-1]))
        next_cursor = pagination.encode_cursor({"k": keys, "s": scope}, secret=secret)
    return {"items": items, "next_cursor": next_cursor}


# ── 行 → 契约形状 ────────────────────────────────────────────────────────

def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _normalized_operating_mode(value: Any) -> str:
    """读侧兜底：``solo`` / ``team`` 之外（含缺列时的空串）一律 ``solo``.

    与 ``flow/projects.py::operating_mode_of`` 同一判据 —— 读面不因老库/脏值报错，
    也不把非法值原样透给客户端。
    """
    mode = str(value or "").strip()
    return mode if mode in ("solo", "team") else "solo"


def _normalized_workspace_mode(value: Any) -> str:
    """读侧兜底：``integrated`` / ``none`` 之外（含缺列时的空串）一律 ``integrated``.

    与 ``flow/projects.py::workspace_mode_of`` 同一判据（补列之前的老行为 =
    ``integrated``）。读面**不**按「有没有路径」推断 —— ``paths`` 为空但
    ``workspace_mode='integrated'`` 是合法状态（路径被删了，项目还在等新路径）。
    """
    mode = str(value or "").strip()
    return mode if mode in ("integrated", "none") else "integrated"


def _switch_of(row: sqlite3.Row, column: str) -> bool:
    """读侧兜底：项目级门禁开关（0/1）；缺列 / 脏值 ⇒ ``False``（默认关）。"""
    keys = row.keys()
    if column not in keys:
        return False
    try:
        return bool(int(row[column] or 0))
    except (TypeError, ValueError):
        return False


def _project_row(row: sqlite3.Row) -> dict[str, Any]:
    keys = row.keys()
    return {
        "id": str(row["id"] or ""),
        "name": str(row["name"] or ""),
        "project_key": str(row["project_key"] or "") if "project_key" in keys else "",
        "role": str(row["role"] or ""),
        "created_at_ms": db_access.local_ms(row["created_at"] if "created_at" in keys else ""),
        # 项目运行模式：solo 个人 / team 协作（缺列 ⇒ solo，见 _normalized_operating_mode）
        "operating_mode": _normalized_operating_mode(
            row["operating_mode"] if "operating_mode" in keys else ""
        ),
        # 工作区模式（041）：integrated 有工程路径 / none 管理型项目。
        # 缺列 / 脏值 ⇒ integrated（缺列 ⇒ 如实缺；不把老库读成 500）。
        "workspace_mode": _normalized_workspace_mode(
            row["workspace_mode"] if "workspace_mode" in keys else ""
        ),
        # 显示名（042）：可变、不唯一、不参与路由；空串 = 没设（显示回落 name）。
        # 缺列（老库 ALTER 前）⇒ 空串 —— 与 flow/projects.py::display_name_of 同一口径。
        "display_name": str(row["display_name"] or "") if "display_name" in keys else "",
        # Task 编号 / 必填设置（052 · 0.4.0 #246/#283）：缺列 / 脏值走 task_keys 读侧兜底
        "task_key_mode": task_key_store.task_key_mode_of(row),
        "task_key_prefix": task_key_store.task_key_prefix_of(row),
        "task_key_padding": task_key_store.task_key_padding_of(
            row, batch_segment=task_key_store.task_key_batch_segment_of(row)
        ),
        "task_key_batch_segment": task_key_store.task_key_batch_segment_of(row),
        "task_required": task_key_store.task_required_of(row),
        # Task 生命周期开关（053 · 0.4.0 #284）：缺列 / 脏值走 task_lifecycle 读侧兜底（默认 ON）
        "auto_resolve_on_last_task": task_lifecycle_store.auto_resolve_on_last_task_of(row),
        # 0.5.1 · #378（claim 身份策略）：agent 默认 / owner 代领；缺列 / 脏值兜底 agent
        "claim_identity": claim_identity_store.claim_identity_of(row),
        # 0.6.0 · #408（claim 租约过期开关）：off 默认 / lazy 懒清理；缺列 / 脏值兜底 off
        "claim_lease_expiry": claim_lease_store.claim_lease_expiry_of(row),
        # 项目级 Review / QA 门禁开关（055 · 0.4.0 卡 7）：默认 OFF，缺列 / 脏值 ⇒ False。
        "review_required": _switch_of(row, "review_required"),
        "qa_required": _switch_of(row, "qa_required"),
    }


#: ``issues`` 表里 037 才出现的列（老库在 ``ensure_schema()`` 补列之前没有它们）。
#: 读面按「列在不在」组装：缺列 ⇒ 给常量（空串 / NULL），**不现算**语义。
_ISSUE_LIFECYCLE_COLUMNS: tuple[tuple[str, str], ...] = (
    # (列名, 缺列时的常量 SQL)
    ("lifecycle_version_id", "'' AS lifecycle_version_id"),
    ("completion_policy", "'' AS completion_policy"),
    ("verifier_uid", "'' AS verifier_uid"),
    ("archived_at", "NULL AS archived_at"),
    ("archive_reason", "'' AS archive_reason"),
    ("archived_by", "'' AS archived_by"),
    # 037 卡 2：归档原始状态 + 完成确认证据引用（缺列给常量，不 500）
    ("archived_from_status", "'' AS archived_from_status"),
    ("verification_evidence", "'' AS verification_evidence"),
    # 0.4.0 · 051：第一责任人（首个领取该 Issue 任意 Task 的人，写入即不可变）。
    # 缺列 / 老库 ⇒ 空串 / 0（读面不猜、不回填）。
    ("first_owner_uid", "'' AS first_owner_uid"),
    ("first_owner_at_ms", "0 AS first_owner_at_ms"),
    # 生命周期时间戳（§8.1）：读面五个整数键。缺列 / 老库给 0，不 500。
    # 写入现状：``resolved_at_ms`` 由 completion.resolve_issue 写；
    # ``verified_at_ms`` 由 confirm_done 写；``assigned_at_ms`` 由 assign 路径写
    # （本卡只是给读面补上投影）；
    # ``refused_at_ms`` / ``closed_at_ms`` 因 refused/closed 状态不可达**保留但不写**
    # （保留 schema 列，不做迁移）—— 读到 0 是预期，不代表迁移漏了。
    ("assigned_at_ms", "0 AS assigned_at_ms"),
    ("resolved_at_ms", "0 AS resolved_at_ms"),
    ("verified_at_ms", "0 AS verified_at_ms"),
    ("refused_at_ms", "0 AS refused_at_ms"),
    ("closed_at_ms", "0 AS closed_at_ms"),
    # 054（0.4.0）· Issue 级 Review / QA 门禁槽位与策略覆盖（老库缺列 ⇒ 空串 / inherit）。
    ("reviewer_uid", "'' AS reviewer_uid"),
    ("qa_uid", "'' AS qa_uid"),
    ("review_policy", "'inherit' AS review_policy"),
    ("qa_policy", "'inherit' AS qa_policy"),
    # 交付轮次 = 门禁快照（``snapshot_ref = cycle:<reopen_count>``）；缺列 ⇒ 0。
    ("reopen_count", "0 AS reopen_count"),
    # 056（0.4.0 · 卡 8 / #267）· Issue 业务线分类 + 绑定时刻定义摘要（老库缺列 ⇒ 空串）。
    ("business_line_key", "'' AS business_line_key"),
    ("business_line_digest", "'' AS business_line_digest"),
)


def _issue_lifecycle_select(conn: sqlite3.Connection) -> str:
    """``issues`` 生命周期列 + 归档留痕列的 SELECT 片段（**不带**首尾逗号）。

    与 ``_project_columns`` 同一纪律：补列是启动侧 ``ensure_schema()`` 的事，
    读接口不替它做迁移，但也不能因此 500。
    """
    columns = guard.table_columns(conn, "issues")
    parts = [
        f"s.{name} AS {name}" if name in columns else fallback
        for name, fallback in _ISSUE_LIFECYCLE_COLUMNS
    ]
    return ", ".join(parts)


def _workflow_policy_key_select(conn: sqlite3.Connection) -> str:
    """``issues.workflow_policy_key`` 的 SELECT 片段（老库缺列 ⇒ 常量 ``default``）。

    0.8.3 · #510 M2：详情 / 列表投影的行也要带这一列 —— 门禁判定人模式按 Issue 行上的
    策略 key 解析（``decider_modes_for_row``），缺列时回落到 ``default`` 而不是
    拼几条 SQL 再查一遍。
    """
    if "workflow_policy_key" in guard.table_columns(conn, "issues"):
        return " s.workflow_policy_key AS workflow_policy_key"
    return " '' AS workflow_policy_key"


def _issue_row(
    row: Any,
    primary_flow: dict[str, Any] | None = None,
    target_version: dict[str, Any] | None = None,
    sprint: dict[str, Any] | None = None,
    *,
    include_content: bool = False,
    conn: sqlite3.Connection | None = None,
    available_actions: list[dict[str, Any]] | None = None,
    gate_fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Issue 的对外投影。

    ``include_content`` 只在**详情**（``get_issue`` / 短的 ``/issues/{n}`` 路径）打开：
    正文（``issues.content``）是可写不可省的大文本字段，列表是翻页投影（默认 50、
    上限 200 条）⇒ 列表不带正文，要正文走详情。与工具层
    ``flow.db.list_stories``（「不含 content，控上下文」）同一口径。

    ``available_actions`` / ``gate_fields``：批量读面（``resolve_issues``）把整批预取
    好的行级派生值传进来 —— 不传时保持原行为（按 ``conn`` 现算）。
    """
    keys = row.keys()
    issue_id = str(row["id"] or "")

    def _text(name: str) -> str:
        return str(row[name] or "") if name in keys else ""

    lifecycle_version_id = _text("lifecycle_version_id")
    return {
        # 🏷 对外术语：Issue（工作项）。``story_id`` / ``id`` 保留一版兼容
        "issue_id": issue_id,
        "issue_key": str(row["issue_key"] or "") if "issue_key" in keys else "",
        "type": str(row["type"] or "story") if "type" in keys else "story",
        "parent_issue_id": (
            str(row["parent_issue_id"] or "") if "parent_issue_id" in keys else ""
        ),
        "id": issue_id,
        "story_id": issue_id,
        "project_id": str(row["project_id"] or ""),
        "title": str(row["title"] or ""),
        # 正文：**只有**详情带（``include_content``）；列表投影不带 —— 见函数 docstring。
        **({"content": _text("content")} if include_content else {}),
        "status": str(row["status"] or ""),
        "revision": _int(row["revision"]),
        "story_owner": str(row["story_owner"] or ""),
        "assignee": str(row["assignee"] or ""),
        # ── 037 生命周期基座（快照列 + 归档留痕）─────────────────────────
        # ``lifecycle_version_id`` 原值透传（空 = 未版本化：表族尚未落地）；
        # ``lifecycle_version`` 是对外读面沿用的名字，两键同值。
        "lifecycle_version_id": lifecycle_version_id,
        "lifecycle_version": lifecycle_version_id,
        # ``completion_policy`` 空 = 未快照的历史行 —— 读面**不现算**、不按当前
        # 项目模式倒推（那正是本卡要消灭的歧义）。
        "completion_policy": _text("completion_policy"),
        "verifier_uid": _text("verifier_uid"),
        "archived_at": _text("archived_at"),
        "archived_at_ms": db_access.local_ms(_text("archived_at")),
        "archive_reason": _text("archive_reason"),
        "archived_by": _text("archived_by"),
        # 归档 = 收纳，不代表完成：``archived_from_status`` 是归档前的原始状态；
        # 历史归档行（空串）标 ``legacy_archived``，**不**静默算成 done。
        "archived_from_status": _text("archived_from_status"),
        "legacy_archived": (
            str(row["status"] or "").strip().lower() == "archived"
            and not _text("archived_from_status")
        ),
        "verification_evidence": _text("verification_evidence"),
        # 第一责任人（0.4.0 · 051）：首个领取该 Issue 任意 Task 的人；写入即不可变。
        # 空串 / 0 = 尚未有人领取（老库缺列同样给空值，不 500）。
        "first_owner_uid": _text("first_owner_uid"),
        "first_owner_at_ms": (
            _int(row["first_owner_at_ms"]) if "first_owner_at_ms" in keys else 0
        ),
        # 生命周期时间戳（037 §8.1）：缺列 / 老库 ⇒ 0（不改变既有键）。
        "assigned_at_ms": _int(row["assigned_at_ms"]) if "assigned_at_ms" in keys else 0,
        "resolved_at_ms": _int(row["resolved_at_ms"]) if "resolved_at_ms" in keys else 0,
        "verified_at_ms": _int(row["verified_at_ms"]) if "verified_at_ms" in keys else 0,
        # refused / closed 状态当前不可达（无写入口）：这两个键保留但恒为 0，
        # 直到状态机真正支持对应迁移。
        "refused_at_ms": _int(row["refused_at_ms"]) if "refused_at_ms" in keys else 0,
        "closed_at_ms": _int(row["closed_at_ms"]) if "closed_at_ms" in keys else 0,
        "flow": str(row["flow"] or ""),
        # 目标版本：关系表的 active ``target`` 投影；没有 ⇒ None（不伪造「未分配」对象）。
        # ``target_version_id`` 是扁平便捷键，详情与列表同一口径。
        "target_version_id": (
            str(target_version.get("version_id") or "") if target_version else ""
        ),
        "target_version": target_version,
        # 0.7.2 · 迁移 070 · Sprint 归属（§8.5）：字段**恒存在**；未分配 ⇒ ``""`` / None。
        "sprint_id": str(sprint.get("sprint_id") or "") if sprint else "",
        "sprint": sprint,
        # 054（0.4.0）· Issue 级门禁槽位与策略覆盖（design §五 的 0.4.0 追加投影）。
        # 老库缺列 ⇒ 空串 / ``inherit``（读面不猜、不回填）。
        "reviewer_uid": _text("reviewer_uid"),
        "qa_uid": _text("qa_uid"),
        "review_policy": _text("review_policy") or issue_gate_store.POLICY_INHERIT,
        "qa_policy": _text("qa_policy") or issue_gate_store.POLICY_INHERIT,
        # 056（0.4.0 · 卡 8 / #267）· 业务线分类（跨项目复用的定义 key）+ 绑定时刻的定义
        # 摘要快照。空串 = 未分类；摘要**不现算**（定义事后改了老 Issue 也不变）。
        "business_line_key": _text("business_line_key"),
        "business_line_digest": _text("business_line_digest"),
        # 该状态允许的迁移动作（状态级；能不能由**这个人**做，由写入时判）。
        # 054：新增 review / qa：门禁动作挂状态，能不能判由写路径按策略判。
        # 0.6.0 · #407 M1b：可执行动作取自该 Issue 的**迁移策略**（默认策略 = 词表）。
        "available_actions": (
            available_actions
            if available_actions is not None
            else _available_actions(conn, issue_id, str(row["status"] or ""))
        ),
        # 036：active 主 Flow 投影（没有 ⇒ None）。调用方**不需要**自己从绑定历史里
        # 猜主次 —— 「谁最后写的谁就是主」正是要被消灭的歧义。
        "primary_flow": primary_flow,
        "updated_at_ms": db_access.local_ms(row["updated_at"]),
        "created_at_ms": db_access.local_ms(row["created_at"]),
        **(
            gate_fields
            if gate_fields is not None
            else (_gate_view_fields(conn, row, issue_id) if conn is not None else {})
        ),
    }


def _workflow_policy_key_of(conn: sqlite3.Connection, issue_id: str) -> str:
    """Issue 的 ``workflow_policy_key``（老库缺列 / 查不到 ⇒ ``default``）。"""
    if "workflow_policy_key" not in guard.table_columns(conn, "issues"):
        return "default"
    try:
        found = conn.execute(
            "SELECT workflow_policy_key FROM issues WHERE id = ?", (str(issue_id or ""),)
        ).fetchone()
    except sqlite3.Error:
        return "default"
    if found is None:
        return "default"
    return str(found[0] or "").strip() or "default"


def _available_actions(
    conn: sqlite3.Connection | None, issue_id: str, status: str
) -> list[dict[str, Any]]:
    """``available_actions``：该状态在该 Issue 策略下的可用动作（0.6.0 · #407 M1b）。

    没有连接 ⇒ 退回静态词表（老读路径）；策略坏配置 ⇒ 空清单（fail closed：读面不
    承诺任何写不进去的动作）。默认策略下逐项等于 ``lifecycle_vocabulary``。
    """
    if conn is None:
        return lifecycle_vocab.actions_for_status(status)
    row = {
        "id": str(issue_id or ""),
        "status": status,
        "workflow_policy_key": _workflow_policy_key_of(conn, issue_id),
    }
    try:
        return status_policy.actions_for_row(conn, row)
    except status_policy.PolicyError:
        return []


def _gate_row_view(row: Any) -> dict[str, Any]:
    """把详情投影行折成「门禁/负责人判定」要的字段视图。

    ``lifecycle_actions`` / ``issue_gates`` 读的是 ``issues`` 整行（``owner`` /
    ``assignee`` / ``verifier_uid`` / ``reopen_count`` …）；读面的 SELECT 把
    ``owner`` 别名成 ``story_owner``，这里补回同名键，其余原样带上。
    """
    view: dict[str, Any] = {}
    try:
        keys = list(row.keys())
    except AttributeError:
        keys = []
    for name in keys:
        try:
            view[name] = row[name]
        except (IndexError, KeyError):
            continue
    if "owner" not in view:
        view["owner"] = view.get("story_owner", "")
    return view


def _gate_view_fields(
    conn: sqlite3.Connection, row: Any, issue_id: str
) -> dict[str, Any]:
    """054（0.4.0）· 门禁投影三件套：``gate_policy`` / ``issue_gates`` / ``current_responsible``。

    🔴 读面**不收** ``issue_gates`` 表不可用（迁移 054 未装）就直接 500 ——
    ``gate_projection`` 在缺表时给空历史，``current_responsible`` 只读行上字段。
    """
    view = _gate_row_view(row)
    if not str(view.get("workflow_policy_key") or "").strip():
        # 0.8.3 · #510 M2：投影行没带 policy key（老 SELECT / 老调用方）⇒ 按库读一次；
        # 判定人模式取决于 Issue 绑定的策略，缺这个键会静默回落成 independent。
        view["workflow_policy_key"] = _workflow_policy_key_of(conn, issue_id)
    try:
        projection = issue_gate_store.gate_projection(conn, issue_id, view)
    except sqlite3.Error:  # pragma: no cover - 读面不因投影炸掉
        projection = {"snapshot_ref": "", "gate_policy": {}, "issue_gates": {}}
    return {
        "gate_policy": projection["gate_policy"],
        "issue_gates": projection["issue_gates"],
        "gate_snapshot_ref": projection.get("snapshot_ref", ""),
        "current_responsible": lifecycle_actions_store.current_responsible(conn, view),
    }


#: 绑定行的对外字段（读面**一处**定义；``binding_id`` 是行 id，不是 flow 版本）。
_BINDING_COLUMNS: tuple[str, ...] = (
    "id",
    "flow",
    "bound_by",
    "reason",
    "source",
    "flow_version",
    "flow_digest",
    "binding_role",
    "scope_kind",
    "scope_id",
    "state",
    "origin",
    "created_at",
    "superseded_at_ms",
)


def _binding_columns(conn: sqlite3.Connection) -> set[str]:
    """``issue_flow_bindings`` 实际有哪些列（036 之前的库缺六列 ⇒ 如实缺）。

    走 ``guard.table_columns``：静态 schema 事实命中进程内缓存（#353），不每请求
    ``PRAGMA table_info``。
    """
    return guard.table_columns(conn, "issue_flow_bindings")


def _primary_flow_projection(row: sqlite3.Row) -> dict[str, Any]:
    """主 Flow 投影（**绑定行是唯一真源**；不读现在的模板文件）。"""
    keys = set(row.keys())

    def _text(name: str) -> str:
        return str(row[name] or "") if name in keys else ""

    return {
        "binding_id": _int(row["id"]) if "id" in keys else 0,
        "flow": _text("flow"),
        "flow_version": _text("flow_version"),
        "flow_digest": _text("flow_digest"),
        "scope_kind": _text("scope_kind"),
        "scope_id": _text("scope_id"),
        "origin": _text("origin"),
        "bound_at_ms": db_access.local_ms(_text("created_at")),
    }


def _flow_binding_row(row: sqlite3.Row) -> dict[str, Any]:
    keys = set(row.keys())

    def _text(name: str) -> str:
        return str(row[name] or "") if name in keys else ""

    stamp = row["superseded_at_ms"] if "superseded_at_ms" in keys else None
    return {
        "binding_id": _int(row["id"]) if "id" in keys else 0,
        "flow": _text("flow"),
        "binding_role": _text("binding_role"),
        "scope_kind": _text("scope_kind"),
        "scope_id": _text("scope_id"),
        "state": _text("state"),
        "origin": _text("origin"),
        "flow_version": _text("flow_version"),
        "flow_digest": _text("flow_digest"),
        "bound_by": _text("bound_by"),
        "reason": _text("reason"),
        "source": _text("source"),
        "created_at_ms": db_access.local_ms(_text("created_at")),
        "superseded_at_ms": None if stamp is None else int(stamp),
    }


def _select_binding_rows(
    conn: sqlite3.Connection, issue_id: str
) -> list[sqlite3.Row]:
    """按**库里实际有的列**读这条 Issue 的全部绑定行（升序 = 历史顺序）。"""
    columns = _binding_columns(conn)
    if not columns or "issue_id" not in columns:
        return []
    select = ", ".join(name for name in _BINDING_COLUMNS if name in columns)
    try:
        return conn.execute(
            f"SELECT {select} FROM issue_flow_bindings WHERE issue_id = ? ORDER BY id",
            (issue_id,),
        ).fetchall()
    except sqlite3.Error:  # 表形态不认识 ⇒ 如实空（不猜、不伪造主次）
        return []


def _primary_of(rows: list[sqlite3.Row]) -> dict[str, Any] | None:
    """在绑定行里找 **active 主 Flow**（``binding_role='primary' AND state='active'``）。

    未分类行（``binding_role=''``）、sub Flow、已被 supersede 的行**一概不算**主 Flow
    —— 1/5 的迁移是 ``strict=False``，歧义行会一直留成未分类；读路径必须能把它们
    当「没有主 Flow」处理，而不是拿最后一行顶替。
    """
    if not rows:
        return None
    keys = set(rows[0].keys())
    if "binding_role" not in keys or "state" not in keys:
        return None
    for row in reversed(rows):
        if str(row["binding_role"] or "") == "primary" and str(row["state"] or "") == "active":
            return _primary_flow_projection(row)
    return None


def _legacy_binding_projection(
    conn: sqlite3.Connection, issue_id: str
) -> dict[str, Any] | None:
    """036 之前的库：**没有主次概念** ⇒ 按旧读法取最后一条（仅用于未迁移的库）。

    这不是「谁最后写的谁就是主」复活：一旦库里有了 ``binding_role`` 列（迁移跑过），
    读面一律走 :func:`_primary_of`，未分类行不会被当成主 Flow。这里只服务
    「整个列都还不存在」的历史库 —— 那时没有 sub / superseded 可言，唯一可行的
    事实来源就是历史行本身。
    """
    columns = _binding_columns(conn)
    if not columns:
        return None
    select = ", ".join(name for name in _BINDING_COLUMNS if name in columns)
    try:
        row = conn.execute(
            f"SELECT {select} FROM issue_flow_bindings WHERE issue_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (issue_id,),
        ).fetchone()
    except sqlite3.Error:
        return None
    return _primary_flow_projection(row) if row is not None else None


def _phase_row(
    row: sqlite3.Row,
    depends_on: Iterable[str] = (),
    blocked_by: Iterable[str] = (),
) -> dict[str, Any]:
    keys = set(row.keys())
    unmet = list(blocked_by)
    return {
        "id": str(row["id"] or ""),
        "title": str(row["title"] or ""),
        "sequence": _int(row["sequence"]),
        "status": str(row["status"] or ""),
        # 阶段图的两条非图元数据（老库没有这两列 ⇒ 空串 / all，读面不改写历史）
        "parallel_group": str(row["parallel_group"] or "")
        if "parallel_group" in keys
        else "",
        "join_policy": str(row["join_policy"] or "all") if "join_policy" in keys else "all",
        # 061（0.5.3 · #401）：乐观锁版本号（与 ``flow_tasks.revision`` 同口径投影）。
        # 老库缺列 ⇒ 1（= 建列默认值），不猜 0 —— 客户端拿它当 If-Match 时不会白白冲突。
        "revision": _int(row["revision"]) if "revision" in keys else 1,
        # 入边（depends_on 的前置阶段）与**派生的** blocked：不新增阶段状态
        "depends_on": list(depends_on),
        "blocked": bool(unmet),
        "blocked_by": unmet,
    }


def _metadata(raw: Any) -> dict[str, Any]:
    """``flow_tasks.metadata`` 是 JSON 文本；坏值 ⇒ ``{}``（不抛）。"""
    loaded = guard.loads(raw, {})
    return loaded if isinstance(loaded, dict) else {}


def _task_row(
    row: sqlite3.Row,
    depends_on: Iterable[str],
    blocked_by: Iterable[str] = (),
    execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    keys = set(row.keys())
    unmet = list(blocked_by)
    return {
        "id": str(row["id"] or ""),
        "phase_id": str(row["phase_id"] or ""),
        "title": str(row["title"] or ""),
        "sequence": _int(row["sequence"]),
        "status": str(row["status"] or ""),
        "assignee": str(row["assignee"] or ""),
        # 052（0.4.0 · #246/#283）：项目内可读编号（空串 = 未发号 / 老库缺列）
        "task_key": str(row["task_key"] or "") if "task_key" in keys else "",
        # 0.6.0 · #407 M2：Task 角色（缺省 handler = 0.5.4 的「经办人」；老库缺列 ⇒ handler）
        "role_key": (
            str(row["role_key"] or "") if "role_key" in keys and row["role_key"] else "handler"
        ),
        "revision": _int(row["revision"]) if "revision" in keys else 0,
        "verified_delivery_id": str(row["verified_delivery_id"] or "")
        if "verified_delivery_id" in keys
        else "",
        "metadata": _metadata(row["metadata"] if "metadata" in keys else "{}"),
        # 0.5.0 · #315C：轻量执行摘要（与 GET /v1/tasks/{taskId}/execution 同源投影）
        "execution": execution
        if execution is not None
        else _empty_task_execution_summary(),
        "depends_on": list(depends_on),
        # 派生态：依赖未满足 ⇒ blocked（**不新增第五个任务状态**）
        "blocked": bool(unmet),
        "blocked_by": unmet,
    }


# ── 授权面 ───────────────────────────────────────────────────────────────

def authorized_project_ids(
    conn: sqlite3.Connection,
    uid: str,
    action: str = ACTION_PROJECT_READ,
) -> list[str]:
    """主体在该动作下**有权限**的项目 id（服务端唯一合法来源）。

    接口层从不读客户端的 ``project_ids`` —— 这个函数就是那句话的可执行版本：
    集合只可能来自 ``project_members``（未吊销 + 角色够）。
    """
    placeholder, roles = _role_placeholders(action)
    rows = conn.execute(
        f"SELECT project_id FROM project_members"
        f" WHERE uid = ? AND revoked_at_ms IS NULL AND role IN ({placeholder})"
        f" ORDER BY project_id",
        (uid, *roles),
    ).fetchall()
    return [str(row[0] or "") for row in rows]


def role_in_project(conn: sqlite3.Connection, uid: str, project_id: str) -> str:
    """当前有效角色；不是成员 / 已撤销 ⇒ 空串（不区分「没有这个项目」）。"""
    row = conn.execute(
        "SELECT role FROM project_members WHERE project_id = ? AND uid = ?"
        " AND revoked_at_ms IS NULL ORDER BY granted_at_ms DESC, id DESC LIMIT 1",
        (project_id, uid),
    ).fetchone()
    return str(row[0] or "") if row is not None else ""


def project_of_story(conn: sqlite3.Connection, story_id: str) -> str:
    """Story 的（有效）项目归属；无绑定 ⇒ 空串。"""
    row = conn.execute(
        "SELECT project_id FROM issues WHERE id = ?", (story_id,)
    ).fetchone()
    return str(row[0] or "") if row is not None else ""


def issue_exists(conn: sqlite3.Connection, story_id: str) -> bool:
    row = conn.execute("SELECT 1 FROM issues WHERE id = ?", (story_id,)).fetchone()
    return row is not None


# ── /v1/projects ─────────────────────────────────────────────────────────

def _project_columns(conn: sqlite3.Connection) -> set[str]:
    """``projects`` 表**实际**有哪些列（老库缺 ``operating_mode`` ⇒ 如实缺）。

    读面与写面（``flow/projects.py``）都按「列在不在」分支：补列是启动侧
    ``ensure_schema()`` 的事，读接口不替它做迁移，但也不能因此 500。
    走 ``guard.table_columns``：静态 schema 事实命中进程内缓存（#353）。
    """
    return guard.table_columns(conn, "projects")


def list_projects(
    conn: sqlite3.Connection,
    uid: str,
    *,
    cursor: str | None = None,
    limit: Any = pagination.LIMIT_DEFAULT,
    action: str = ACTION_PROJECT_READ,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """当前主体可见的项目。排序键 ``(granted_at_ms, id)`` —— 单调且无并列。"""
    scope = f"projects:{uid}"
    keys = decode_keyset(cursor, scope=scope, secret=secret)
    after_ms = _int(keys[0]) if keys else 0
    after_id = _int(keys[1]) if keys else 0
    placeholder, roles = _role_placeholders(action)
    page_size = pagination.clamp_limit(limit)
    # 老库可能还没有 operating_mode / project_key（ensure_schema 的补列尚未跑到）⇒
    # 读侧按缺列组装：缺列时给常量空串，_project_row 兜底 —— 读面不因补列时序报错。
    columns = _project_columns(conn)
    mode_expr = (
        "p.operating_mode AS operating_mode"
        if "operating_mode" in columns
        else "'' AS operating_mode"
    )
    key_expr = (
        "p.project_key AS project_key"
        if "project_key" in columns
        else "'' AS project_key"
    )
    # 041：工作区模式（缺列 ⇒ 常量空串，_project_row 兜底成 integrated）
    workspace_expr = (
        "p.workspace_mode AS workspace_mode"
        if "workspace_mode" in columns
        else "'' AS workspace_mode"
    )
    # 042：显示名（缺列 ⇒ 常量空串，_project_row 兜底成「没设过」）
    display_expr = (
        "p.display_name AS display_name"
        if "display_name" in columns
        else "'' AS display_name"
    )
    # 052：Task 编号 / 必填设置（缺列 ⇒ 常量，_project_row 走 task_keys 读侧兜底）
    tk_mode_expr = (
        "p.task_key_mode AS task_key_mode"
        if "task_key_mode" in columns
        else "'' AS task_key_mode"
    )
    tk_prefix_expr = (
        "p.task_key_prefix AS task_key_prefix"
        if "task_key_prefix" in columns
        else "'' AS task_key_prefix"
    )
    tk_padding_expr = (
        "p.task_key_padding AS task_key_padding"
        if "task_key_padding" in columns
        else "0 AS task_key_padding"
    )
    tk_batch_expr = (
        "p.task_key_batch_segment AS task_key_batch_segment"
        if "task_key_batch_segment" in columns
        else "1 AS task_key_batch_segment"
    )
    tk_required_expr = (
        "p.task_required AS task_required"
        if "task_required" in columns
        else "1 AS task_required"
    )
    # 053：自动收口开关（缺列 ⇒ 常量 1，_project_row 走 task_lifecycle 读侧兜底 = 默认 ON）
    auto_resolve_expr = (
        "p.auto_resolve_on_last_task AS auto_resolve_on_last_task"
        if "auto_resolve_on_last_task" in columns
        else "1 AS auto_resolve_on_last_task"
    )
    # 055：项目级门禁开关（缺列 ⇒ 常量 0，_project_row 读侧兜底 = 默认 OFF）
    review_expr = (
        "p.review_required AS review_required"
        if "review_required" in columns
        else "0 AS review_required"
    )
    qa_expr = (
        "p.qa_required AS qa_required" if "qa_required" in columns else "0 AS qa_required"
    )
    # 0.5.1 · #378：claim 身份策略（缺列 ⇒ 常量 agent，_project_row 读侧兜底 = 默认值）
    claim_identity_expr = (
        "p.claim_identity AS claim_identity"
        if "claim_identity" in columns
        else "'agent' AS claim_identity"
    )
    # 0.6.0 · #408：claim 租约过期开关（缺列 ⇒ 常量 off = 默认值）
    claim_lease_expiry_expr = (
        "p.claim_lease_expiry AS claim_lease_expiry"
        if "claim_lease_expiry" in columns
        else "'off' AS claim_lease_expiry"
    )

    rows = conn.execute(
        "SELECT p.id AS id, p.name AS name, p.created_at AS created_at,"
        f" {mode_expr}, {key_expr}, {workspace_expr}, {display_expr},"
        f" {tk_mode_expr}, {tk_prefix_expr}, {tk_padding_expr}, {tk_required_expr},"
        f" {tk_batch_expr},"
        f" {auto_resolve_expr}, {review_expr}, {qa_expr}, {claim_identity_expr},"
        f" {claim_lease_expiry_expr},"
        " pm.role AS role, pm.granted_at_ms AS granted_at_ms, pm.id AS member_id"
        " FROM project_members pm JOIN projects p ON p.id = pm.project_id"
        " WHERE pm.uid = ? AND pm.revoked_at_ms IS NULL"
        f"   AND pm.role IN ({placeholder})"
        "   AND (pm.granted_at_ms > ? OR (pm.granted_at_ms = ? AND pm.id > ?))"
        " ORDER BY pm.granted_at_ms, pm.id LIMIT ?",
        (uid, *roles, after_ms, after_ms, after_id, page_size + 1),
    ).fetchall()

    return _paginate(
        rows,
        limit=page_size,
        item_fn=_project_row,
        key_fn=lambda row: (row["granted_at_ms"], row["member_id"]),
        scope=scope,
        secret=secret,
    )


# ── /v1/projects/{id}/members ───────────────────────────────────────────


def _member_view(
    row: sqlite3.Row, project_id: str, *, conn: sqlite3.Connection | None = None
) -> dict[str, Any]:
    """成员行 → 契约 ``ProjectMember`` 投影（与写命令返回同一形状；#147 含 scope 提示）。"""
    role = str(row["role"] or "")
    revision = _int(row["granted_at_ms"])
    payload: dict[str, Any] = {
        "project_id": str(project_id),
        "uid": str(row["uid"] or ""),
        "role": role,
        "status": "active",
        "revision": revision,
        "granted_by": str(row["granted_by"] or ""),
        "granted_at_ms": revision,
        "permitted_actions": authz.permitted_actions_for_role(role),
    }
    payload.update(
        grant_policy.role_scope_hint(str(row["uid"] or ""), role, conn=conn).to_projection()
    )
    return payload


def list_members(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    viewer_uid: str,
    cursor: str | None = None,
    limit: Any = pagination.LIMIT_DEFAULT,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """项目当前有效成员（keyset 分页；撤销历史不返回）。

    游标作用域绑定 ``(project_id, viewer_uid)``：跨项目 / 跨主体复用游标一律
    400 ``invalid_cursor``，避免借游标推断另一个项目的成员规模。
    """
    scope = f"members:{project_id}:{viewer_uid}"
    keys = decode_keyset(cursor, scope=scope, secret=secret)
    after_ms = _int(keys[0]) if keys else 0
    after_id = _int(keys[1]) if keys else 0
    page_size = pagination.clamp_limit(limit)
    rows = _member_page_rows(
        conn, project_id, after_ms=after_ms, after_id=after_id, limit=page_size + 1
    )
    return _paginate(
        rows,
        limit=page_size,
        item_fn=lambda row: _member_view(row, project_id, conn=conn),
        key_fn=lambda row: (row["granted_at_ms"], row["id"]),
        scope=scope,
        secret=secret,
    )


def get_member(
    conn: sqlite3.Connection,
    project_id: str,
    subject_uid: str,
) -> dict[str, Any] | None:
    """单个当前有效成员的投影；不存在 / 已撤销 ⇒ ``None``（接口层回 404）。"""
    row = conn.execute(
        "SELECT id, uid, role, granted_by, granted_at_ms FROM project_members"
        " WHERE project_id = ? AND uid = ? AND revoked_at_ms IS NULL"
        " ORDER BY granted_at_ms DESC, id DESC LIMIT 1",
        (str(project_id), str(subject_uid)),
    ).fetchone()
    if row is None:
        return None
    return _member_view(row, project_id, conn=conn)


# ── /v1/projects/{id}/identities（0.7.2 · #425）─────────────────────────

#: 身份枚举单次请求最多**扫描**的成员行数（扫描上限）。``kind`` / ``status`` 命中有
#: 选择性时，页可能不足 ``limit``（甚至为空）—— 只要还有未扫的成员行，响应就带
#: ``next_cursor`` 让调用方继续；**绝不**在一次请求里无界续扫。
IDENTITY_ENUM_SCAN_MAX = 200
#: 身份枚举的最小扫描窗口：``limit`` 很小时仍扫这么多行，给过滤留出填页余量；
#: 整窗一次批量投影 ⇒ 查询次数不随命中条数 / ``limit`` 增长。
IDENTITY_ENUM_SCAN_MIN = 50


def _member_page_rows(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    after_ms: int,
    after_id: int,
    limit: int,
) -> list[sqlite3.Row]:
    """有效成员行（``revoked_at_ms IS NULL``）的 keyset 一页：``(granted_at_ms, id)`` 升序。"""
    return conn.execute(
        "SELECT id, uid, role, granted_by, granted_at_ms FROM project_members"
        " WHERE project_id = ? AND revoked_at_ms IS NULL"
        "   AND (granted_at_ms > ? OR (granted_at_ms = ? AND id > ?))"
        " ORDER BY granted_at_ms, id LIMIT ?",
        (str(project_id), after_ms, after_ms, after_id, limit),
    ).fetchall()


def list_project_identities(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    viewer_uid: str,
    kind: str = "",
    status: str = "",
    limit: Any = pagination.LIMIT_DEFAULT,
    cursor: str | None = None,
    secret: str | bytes | None = None,
    projector: Callable[[list[str]], list[dict[str, Any]]],
) -> dict[str, Any]:
    """项目范围的身份枚举（0.7.2 · #425）：当前有效成员 → 身份投影 + ``project_role``。

    主游标是 ``project_members`` 的既有 keyset（``granted_at_ms, id``），**排除已撤销
    成员**。身份账本在另一个库，不能跨库 JOIN ⇒「成员行分页 → 一次批量投影」：
    单次请求最多扫描 :data:`IDENTITY_ENUM_SCAN_MAX` 行，整窗交给 ``projector``
    （``ApiApp._identity_projections``，含可见 ``attributes``）**一次**取完
    —— 查询次数不随命中条数 / ``limit`` 增长。

    游标作用域绑定 ``(project_id, viewer_uid, kind, status)``：跨项目 / 跨主体 /
    换过滤条件复用游标一律 400 ``invalid_cursor``。

    ``kind`` / ``status`` 在投影上判：``exists:false`` 的最小投影没有 ``kind`` 且
    ``status`` 为 ``never_provisioned`` ⇒ 带 ``kind`` 或 ``active``/``disabled``
    过滤时自然不命中。游标永远指向**本页最后一条已检查的成员行**：过滤命中率低 /
    扫描窗口用尽时页会不足 ``limit``（可为空）但照旧带 ``next_cursor``，下一页从
    该行之后继续 ⇒ 不重复、不漏行；没有未扫成员时 ``next_cursor`` 才为 ``None``。
    """
    scope = f"project-identities:{project_id}:{viewer_uid}:{kind}:{status}"
    keys = decode_keyset(cursor, scope=scope, secret=secret)
    after_ms = _int(keys[0]) if keys else 0
    after_id = _int(keys[1]) if keys else 0
    page_size = pagination.clamp_limit(limit)
    window = min(IDENTITY_ENUM_SCAN_MAX, max(page_size, IDENTITY_ENUM_SCAN_MIN))
    rows = _member_page_rows(
        conn, project_id, after_ms=after_ms, after_id=after_id, limit=window + 1
    )
    more_rows = len(rows) > window
    rows = rows[:window]
    if not rows:
        return {"items": [], "next_cursor": None}
    projections = projector([str(row["uid"] or "") for row in rows])
    matched: list[tuple[int, dict[str, Any]]] = []
    for index, (row, projection) in enumerate(zip(rows, projections)):
        seen_kind = str(projection.get("kind") or "").strip().lower()
        seen_status = str(projection.get("status") or "").strip().lower()
        if kind and seen_kind != kind:
            continue
        if status and seen_status != status:
            continue
        item = dict(projection)
        item["project_role"] = str(row["role"] or "")
        matched.append((index, item))
    truncated = len(matched) > page_size
    kept = matched[:page_size]
    cursor_index = kept[-1][0] if truncated else len(rows) - 1
    next_cursor = None
    if truncated or more_rows:
        last = rows[cursor_index]
        next_cursor = pagination.encode_cursor(
            {"k": [last["granted_at_ms"], last["id"]], "s": scope}, secret=secret
        )
    return {"items": [item for _, item in kept], "next_cursor": next_cursor}


def list_directory_identities(
    conn: sqlite3.Connection | None,
    *,
    viewer_uid: str,
    kind: str = "",
    status: str = "",
    limit: Any = pagination.LIMIT_DEFAULT,
    cursor: str | None = None,
    secret: str | bytes | None = None,
    projector: Callable[[list[str]], list[dict[str, Any]]],
) -> dict[str, Any]:
    """全局身份目录（0.7.3 · #425 · ``GET /v1/identities``）：账本 keyset 一页 + 批量投影。

    与 :func:`list_project_identities` 的分界：这里是**整库**目录（``identities`` 单表
    单库），过滤直接落 SQL ``WHERE`` ⇒ 页**恒满**（一次取 ``limit + 1`` 行判断是否还有
    下一页），短页只可能出现在最后一页 —— 没有项目枚举那套扫描窗口 / 空页。

    排序 ``ORDER BY created_at ASC, uid ASC``，主游标 ``(created_at, uid)``；游标签名
    scope 绑定 ``(kind, status, viewer_uid)`` —— 换过滤条件 / 换调用者 / 跨路由复用
    ⇒ 400 ``invalid_cursor``。存量 ``created_at`` 为空串的行排最前（稳定性不受影响）。
    身份不删除（只有 ``disabled``）⇒ 翻页期间不漏行；新身份追加在尾部 ⇒ 不重复。

    ``conn`` 是身份账本连接（``open_ledger_readonly()``）；缺失 ⇒ 空页（调用方已在
    鉴权层保证账本可读，这里只是 fail closed）。整窗一次交给 ``projector``
    （``ApiApp._identity_projections``）⇒ 查询次数不随条目数 / ``limit`` 增长。
    """
    scope = f"identity-directory:{kind}:{status}:{viewer_uid}"
    keys = decode_keyset(cursor, scope=scope, secret=secret)
    after_created = str(keys[0] or "") if keys else ""
    after_uid = str(keys[1] or "") if keys else ""
    page_size = pagination.clamp_limit(limit)
    if conn is None:
        return {"items": [], "next_cursor": None}

    sql = "SELECT uid, created_at FROM identities WHERE 1=1"
    params: list[Any] = []
    if kind:
        sql += " AND kind = ?"
        params.append(kind)
    if status:
        sql += " AND status = ?"
        params.append(status)
    if keys:
        sql += " AND (created_at > ? OR (created_at = ? AND uid > ?))"
        params.extend((after_created, after_created, after_uid))
    sql += " ORDER BY created_at ASC, uid ASC LIMIT ?"
    params.append(page_size + 1)
    rows = conn.execute(sql, params).fetchall()
    has_more = len(rows) > page_size
    rows = rows[:page_size]
    if not rows:
        return {"items": [], "next_cursor": None}

    projections = projector([str(row["uid"] or "") for row in rows])
    items = [dict(projection) for projection in projections]
    next_cursor = None
    if has_more:
        last = rows[-1]
        next_cursor = pagination.encode_cursor(
            {"k": [str(last["created_at"] or ""), str(last["uid"] or "")], "s": scope},
            secret=secret,
        )
    return {"items": items, "next_cursor": next_cursor}


def member_events(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    after: Any = 0,
    limit: Any = event_store.LIMIT_DEFAULT,
) -> dict[str, Any]:
    """项目成员变更事件读回（``member.*``，``id > after`` 升序）。"""
    try:
        after_id = int(after or 0)
    except (TypeError, ValueError):
        raise errors.invalid_argument("after_must_be_integer")
    if after_id < 0:
        raise errors.invalid_argument("after_must_be_non_negative")
    page_size = min(
        pagination.clamp_limit(limit, default=event_store.LIMIT_DEFAULT), 200
    )
    found = event_store.list_member_events(
        project_id, after_id=after_id, limit=page_size, conn=conn
    )
    items = [item.to_dict() for item in found[:page_size]]
    next_after = int(items[-1]["id"]) if items else after_id
    return {"items": items, "next_after": next_after}


def project_events(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    after: Any = 0,
    limit: Any = event_store.LIMIT_DEFAULT,
    types: Any = None,
) -> dict[str, Any]:
    """项目级、跨 Issue 的事件流（0.5.0 · #317 4A）。

    与 :func:`story_events` 同形（``{"items": [...], "next_after": int}``，按
    ``domain_events.id`` 升序，``id > after``）。范围是项目的**全部** ``project_id``
    事件（project / member / issue / task / claim / run 等），不再按 ``member.*``
    收窄。``types`` 是逗号分隔的事件 action 模式（glob：``*`` / ``?`` / 精确值）；
    去空项后为空 ⇒ 不过滤。过滤在 SQL 里完成（不改 id 游标语义、不会一页取少）。
    缺 ``domain_events`` 表 ⇒ 空 items、``next_after = after``（降级不 500）。
    """
    try:
        after_id = int(after or 0)
    except (TypeError, ValueError):
        raise errors.invalid_argument("after_must_be_integer")
    if after_id < 0:
        raise errors.invalid_argument("after_must_be_non_negative")
    page_size = min(
        pagination.clamp_limit(limit, default=event_store.LIMIT_DEFAULT), 200
    )
    patterns = event_store.parse_action_patterns(types)
    found = event_store.list_for_project(
        project_id,
        after_id=after_id,
        action_patterns=patterns,
        limit=page_size,
        conn=conn,
    )
    items = [item.to_dict() for item in found[:page_size]]
    next_after = int(items[-1]["id"]) if items else after_id
    return {"items": items, "next_after": next_after}


# ── /v1/projects/{id}/subscriptions（0.5.0 · #317 4B）─────────────────────


def list_subscriptions(
    conn: sqlite3.Connection, project_id: str
) -> dict[str, Any]:
    """项目内事件订阅定义（**只投影策略字段**，不含桥的游标 / 目标）。

    按 ``(created_at_ms, id)`` 升序。订阅是低基数的策略对象（每个项目几条），
    与项目版本列表同口径：不做游标分页，一页给全。缺 ``event_subscriptions``
    表（旧库）⇒ 空 items（降级不 500）。
    """
    if not guard.has_table(conn, "event_subscriptions"):
        return {"items": []}
    rows = conn.execute(
        "SELECT * FROM event_subscriptions WHERE project_id = ?"
        " ORDER BY created_at_ms, id",
        (str(project_id),),
    ).fetchall()
    return {
        "items": [subscription_policy.row_to_subscription(row) for row in rows]
    }


def get_subscription(
    conn: sqlite3.Connection, project_id: str, subscription_id: str
) -> dict[str, Any] | None:
    """单个订阅定义；不存在 / 不属于该项目 / 旧库缺表 ⇒ ``None``。"""
    if not guard.has_table(conn, "event_subscriptions"):
        return None
    row = conn.execute(
        "SELECT * FROM event_subscriptions WHERE id = ? AND project_id = ?",
        (str(subscription_id), str(project_id)),
    ).fetchone()
    if row is None:
        return None
    return subscription_policy.row_to_subscription(row)


# ── /v1/projects/{id}/versions ───────────────────────────────────────────

def list_versions(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    state: str | None = None,
) -> dict[str, Any]:
    """项目版本列表（含目标 Issue 计数与「未分配」桶）。

    版本数量远小于 Issue，第一版不做游标分页；排序固定为
    「当前 → 计划 → 已归档」，同一状态内按计划开始时间、创建顺序。
    """
    state_filter = str(state or "").strip()
    if state_filter and state_filter not in version_store.VERSION_STATES:
        raise errors.invalid_argument(
            "invalid_version_state", state=state_filter
        )
    params: list[Any] = [project_id]
    clause = ""
    if state_filter:
        clause = " AND state = ?"
        params.append(state_filter)
    rows = conn.execute(
        "SELECT * FROM project_versions WHERE project_id = ?" + clause +
        " ORDER BY CASE state"
        "   WHEN 'current' THEN 0 WHEN 'planned' THEN 1 ELSE 2 END,"
        "   CASE WHEN starts_at_ms IS NULL THEN 1 ELSE 0 END,"
        "   starts_at_ms, sequence, version_id",
        tuple(params),
    ).fetchall()
    counts = version_store.counts_for(
        conn, project_id, [str(row["version_id"] or "") for row in rows]
    )
    return {
        "items": [
            version_store.version_row(
                row, counts.get(str(row["version_id"] or ""))
            )
            for row in rows
        ],
        "unassigned_count": version_store.unassigned_count(conn, project_id),
    }


def get_version(
    conn: sqlite3.Connection, project_id: str, version_id: str
) -> dict[str, Any] | None:
    """单个项目版本（含计数）。不存在 / 不属于该项目 ⇒ ``None``。"""
    row = conn.execute(
        "SELECT * FROM project_versions WHERE project_id = ? AND version_id = ?",
        (project_id, version_id),
    ).fetchone()
    if row is None:
        return None
    counts = version_store.counts_for(conn, project_id, [str(row["version_id"] or "")])
    return version_store.version_row(row, counts.get(str(row["version_id"] or "")))


# ── /v1/projects/{id}/sprints（0.7.2 · 迁移 070 · §8.5）────────────────────

def list_sprints(
    conn: sqlite3.Connection,
    project_id: str,
    *,
    state: str | None = None,
) -> dict[str, Any]:
    """项目 Sprint 列表（每项带 ``counts`` / ``progress`` + 「未分配」桶）。

    排序固定「active → planned → closed」，同状态内按 ``starts_at_ms``、
    ``sequence``、``sprint_id``。缺表（未迁移）/ 旧库 ⇒ 空页 + 0，不报错。
    """
    state_filter = str(state or "").strip()
    if state_filter and state_filter not in sprint_store.SPRINT_STATES:
        raise errors.invalid_argument("invalid_sprint_state", state=state_filter)
    if not guard.has_table(conn, "project_sprints"):
        return {"items": [], "unassigned_count": 0}
    params: list[Any] = [project_id]
    clause = ""
    if state_filter:
        clause = " AND state = ?"
        params.append(state_filter)
    rows = conn.execute(
        "SELECT * FROM project_sprints WHERE project_id = ?" + clause +
        " ORDER BY CASE state"
        "   WHEN 'active' THEN 0 WHEN 'planned' THEN 1 ELSE 2 END,"
        "   CASE WHEN starts_at_ms IS NULL THEN 1 ELSE 0 END,"
        "   starts_at_ms, sequence, sprint_id",
        tuple(params),
    ).fetchall()
    counts = sprint_store.counts_for(
        conn, project_id, [str(row["sprint_id"] or "") for row in rows]
    )
    return {
        "items": [
            sprint_store.sprint_row(row, counts.get(str(row["sprint_id"] or "")))
            for row in rows
        ],
        "unassigned_count": sprint_store.unassigned_count(conn, project_id),
    }


def get_sprint(
    conn: sqlite3.Connection, project_id: str, sprint_id: str
) -> dict[str, Any] | None:
    """单个 Sprint（含 counts / progress）。不存在 / 不属于该项目 ⇒ ``None``。"""
    if not guard.has_table(conn, "project_sprints"):
        return None
    row = conn.execute(
        "SELECT * FROM project_sprints WHERE project_id = ? AND sprint_id = ?",
        (project_id, sprint_id),
    ).fetchone()
    if row is None:
        return None
    counts = sprint_store.counts_for(conn, project_id, [str(row["sprint_id"] or "")])
    return sprint_store.sprint_row(row, counts.get(str(row["sprint_id"] or "")))


# ── /v1/projects/{id}/stories ────────────────────────────────────────────

def list_issues(
    conn: sqlite3.Connection,
    project_id: str,
    uid: str,
    *,
    status: str | None = None,
    issue_type: str | None = None,
    target_version_id: str | None = None,
    business_line_key: str | None = None,
    sprint_id: str | None = None,
    parent_issue_id: str | None = None,
    cursor: str | None = None,
    limit: Any = pagination.LIMIT_DEFAULT,
    action: str = ACTION_STORY_READ,
    secret: str | bytes | None = None,
    include_fields: bool = False,
    field_query: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, Any]:
    """项目内 Story。成员判定与筛选**都在一条 SQL 里**（无「拉全量再筛」）。

    ⚠️ 列表投影**不带 ``content``**（正文只走详情 / 创建回显）：一页默认 50、上限 200
    条，而 ``issues.content`` 是完整需求正文且无长度上限 —— 带进列表就是把响应体按条数
    放大。调用方要正文用 ``GET /v1/issues/{id}`` 或短的 ``/v1/projects/{id}/issues/{n}``。

    ``include_fields``（0.7.1 · #260 M3 · §7.4）：列表**默认不带**自定义字段（避免队列
    变重）；``include=fields`` 时才带 —— 只含本项目已选择且对调用者可见、且有值的字段。

    ``parent_issue_id``（0.7.3 · #268）：原生过滤参数（**不走** ``field.*``）；空 = 不过滤；
    精确匹配 ``issues.parent_issue_id``（规范化内部 id，空串 = 顶层）；非空时进游标 scope
    （``:parent=``）⇒ 换过滤条件旧游标 `invalid_cursor`；为空时 scope 一字不改。

    ``field_query``（0.7.1 · #260 M5 · §4.2–§4.4）：整份 query 字典。解析 ``field.<key>``
    过滤（AND）与 ``sort=±field.<key>`` 排序 —— 只对已选字段生效，未选 / 不可见稳定 400；
    游标 scope 绑规范化过滤指纹 + 排序指纹 + 查看者 + 项目字段选择版本。无 ``field.*`` /
    ``sort`` 时 SQL 与游标 scope **一字不改**（既有顺序 / 性能 / 旧游标兼容）。
    """
    status_filter = (status or "").strip()
    target_filter = (target_version_id or "").strip()
    # 056（0.4.0 · 卡 8 / #267）：按业务线分类过滤（空 = 不过滤）。进 scope ⇒ 换过滤条件
    # 后游标失效（不会把两个过滤集的翻页位置串起来）。
    branch_filter = (business_line_key or "").strip()
    # 0.7.2 · Sprint 归属过滤（§8.5）：原生参数，不走 ``field.*``；空 = 不过滤。
    # 只匹配有效成员关系（``removed_at_ms IS NULL``）；未知 ``sprint_id`` ⇒ 空页（不 404）。
    sprint_filter = (sprint_id or "").strip()
    # 0.7.3 · #268：父工作项过滤（原生参数，不走 ``field.*``）；空 = 不过滤。
    # 值为父 Issue 的**规范化内部 id**（``issues.parent_issue_id`` 存的就是它）；
    # 未知 / 非本项目的 id ⇒ 空页（不 404，与 ``sprint_id`` 同一口径）。
    parent_filter = (parent_issue_id or "").strip()
    role = role_in_project(conn, uid, project_id) if (include_fields or field_query) else ""
    try:
        plan = field_query_store.build_plan(
            conn,
            project_id=project_id,
            entity_type="issue",
            project_role=role,
            query=field_query,
            entity_alias="s",
        )
    except field_query_store.FieldQueryError as exc:
        raise errors.ApiError(code=exc.code, http_status=400, details=dict(exc.details)) from exc
    legacy_scope = f"stories:{project_id}:{status_filter}:{target_filter}:{branch_filter}:{uid}"
    # 0.7.2 · Sprint 过滤进 cursor scope（§8.5）：**为空时 scope 字符串一字不改**
    # （SQL、排序、旧游标全部兼容）；非空 ⇒ 追加 ``:sp=<sprint_id>``。
    if sprint_filter:
        legacy_scope = f"{legacy_scope}:sp={sprint_filter}"
    # 0.7.3 · #268：父工作项过滤进 cursor scope，**为空时 scope 字符串一字不改**
    # （SQL、排序、旧游标全部兼容）；非空 ⇒ 追加 ``:parent=<parent_issue_id>``。
    if parent_filter:
        legacy_scope = f"{legacy_scope}:parent={parent_filter}"
    if plan.active:
        # §4.4：过滤指纹 + 排序指纹 + 查看者 + **项目字段选择版本**（选择变了旧游标失效）。
        scope = (
            f"{legacy_scope}:fq={plan.filter_fingerprint}"
            f":so={plan.sort_fingerprint}:sr={field_selection.selection_revision(conn, project_id)}"
        )
    else:
        scope = legacy_scope
    keys = decode_keyset(
        cursor, scope=scope, secret=secret, key_len=3 if plan.sort is not None else 2
    )
    keyset_clause = ""
    keyset_params: tuple[Any, ...] = ()
    if plan.sort is not None:
        if keys:
            keyset_clause, keyset_params = field_query_store.sort_keyset_sql(plan.sort, keys)
            keyset_clause = f" AND {keyset_clause}"
    else:
        after_updated = str(keys[0]) if keys else ""
        after_id = str(keys[1]) if keys else ""
        keyset_clause = "   AND (s.updated_at > ? OR (s.updated_at = ? AND s.id > ?))"
        keyset_params = (after_updated, after_updated, after_id)
    placeholder, roles = _role_placeholders(action)
    page_size = pagination.clamp_limit(limit)

    # 参数顺序 = SQL 文本里 ``?`` 的出现顺序：JOIN 片段（在 FROM 之后、WHERE 之前）
    # → 项目 / 成员 → 既有过滤 → 字段过滤 → keyset → LIMIT。
    status_clause = ""
    status_params: list[Any] = []
    if status_filter:
        status_clause = " AND s.status = ?"
        status_params.append(status_filter)
    type_filter = (issue_type or "").strip().lower()
    if type_filter:
        status_clause += " AND s.type = ?"
        status_params.append(type_filter)
    if branch_filter:
        status_clause += " AND s.business_line_key = ?"
        status_params.append(branch_filter)
    if target_filter:
        status_clause += (
            " AND EXISTS (SELECT 1 FROM issue_versions iv"
            "             WHERE iv.issue_id = s.id AND iv.version_id = ?"
            "               AND iv.relation = 'target' AND iv.removed_at_ms IS NULL)"
        )
        status_params.append(target_filter)
    if sprint_filter:
        # 0.7.2 · Sprint 归属过滤：只认有效成员关系（removed_at_ms IS NULL）。
        status_clause += (
            " AND EXISTS (SELECT 1 FROM issue_sprints isp"
            "             WHERE isp.issue_id = s.id AND isp.sprint_id = ?"
            "               AND isp.removed_at_ms IS NULL)"
        )
        status_params.append(sprint_filter)
    if parent_filter:
        # 0.7.3 · #268：按父工作项过滤 —— 精确匹配 ``issues.parent_issue_id``
        # （列上按原样存的规范化内部 id；空串 = 顶层，不等于任何非空过滤值）。
        status_clause += " AND s.parent_issue_id = ?"
        status_params.append(parent_filter)
    filter_clause = "".join(f" AND ({sql})" for sql, _ in plan.where)
    params: list[Any] = [
        *plan.join_params,
        project_id,
        uid,
        *roles,
        *status_params,
        *plan.where_params,
        *keyset_params,
        page_size + 1,
    ]
    select_extra = "".join(f", {col}" for col in plan.select_columns)
    joins_sql = "".join(f" {sql}" for sql, _ in plan.joins)
    order_by = f" ORDER BY {plan.order_by}" if plan.order_by else " ORDER BY s.updated_at, s.id"

    rows = conn.execute(
        "SELECT s.id AS id, s.project_id AS project_id, s.title AS title,"
        " s.status AS status, s.revision AS revision, s.owner AS story_owner,"
        " s.assignee AS assignee, s.flow AS flow, s.type AS type,"
        " s.issue_key AS issue_key, s.issue_number AS issue_number,"
        " s.parent_issue_id AS parent_issue_id,"
        f"{_issue_lifecycle_select(conn)},"
        f"{_workflow_policy_key_select(conn)},"
        " s.updated_at AS updated_at, s.created_at AS created_at"
        f"{select_extra}"
        " FROM issues s"
        f"{joins_sql}"
        " WHERE s.project_id = ?"
        "   AND EXISTS (SELECT 1 FROM project_members pm"
        "               WHERE pm.project_id = s.project_id AND pm.uid = ?"
        f"                 AND pm.revoked_at_ms IS NULL AND pm.role IN ({placeholder}))"
        f"{status_clause}"
        f"{filter_clause}"
        f"{keyset_clause}"
        f"{order_by} LIMIT ?",
        tuple(params),
    ).fetchall()

    primaries = _primary_flows_for(conn, [str(row["id"] or "") for row in rows])
    targets = version_store.target_versions_for(
        conn, [str(row["id"] or "") for row in rows]
    )
    # 0.7.2 · 迁移 070 · Sprint 摘要：一页一条 SQL（缺表 ⇒ 空映射 ⇒ 恒为空值）。
    sprints = sprint_store.sprints_for(conn, [str(row["id"] or "") for row in rows])
    # 0.7.1 · #260 M3 · ``include=fields``：一页一次批量取（不逐行 N+1）。
    field_maps = (
        field_value_store.value_map_for_entities(
            conn,
            entity_type="issue",
            entity_ids=[str(row["id"] or "") for row in rows],
            project_id=project_id,
            project_role=role,
        )
        if include_fields
        else {}
    )

    def _item(row: sqlite3.Row) -> dict[str, Any]:
        item = _issue_row(
            row,
            primaries.get(str(row["id"] or "")),
            targets.get(str(row["id"] or "")),
            sprints.get(str(row["id"] or "")),
            conn=conn,
        )
        if include_fields:
            item["fields"] = field_maps.get(str(row["id"] or ""), {})
        return item

    return _paginate(
        rows,
        limit=page_size,
        item_fn=_item,
        key_fn=lambda row: field_query_store.sort_key_of_row(row, sort=plan.sort),
        scope=scope,
        secret=secret,
    )


def issue_task_counts(
    conn: sqlite3.Connection,
    project_id: str,
    uid: str,
    issue_ids: Iterable[str],
    *,
    action: str = ACTION_ISSUE_READ,
) -> dict[str, Any]:
    """一页 Issue 的任务计数聚合读面（0.5.2 · #384）：**一条 SQL**，无 N+1。

    授权门与 :func:`list_issues` 同源（查询内的 ``EXISTS (project_members …)`` +
    ``_role_placeholders(action)``），可见性过滤与计数在同一条 SQL 里完成 ——
    不先查任务再鉴权，不可见的 Issue 连一行任务计数都不会被读出。

    - 可见但无任务的 Issue：``LEFT JOIN`` 产出一行 ``status IS NULL``、计数 0 ⇒
      结果里出现 ``task_total: 0`` / ``task_by_status: {}``。
    - 不可见 / 不存在 / 属于别的项目：一律进 ``missing_ids``，三者不区分。
    - ``task_done`` 复用 ``phase_graph.TASK_COMPLETE_STATES``（不硬编码状态名）；
      ``task_cancelled`` 是 ``cancelled`` 的计数；``task_by_status`` 只含实际出现的状态。
    - 顺序：``items`` 与 ``missing_ids`` 都按 ``issue_ids`` 的入参顺序（调用方已去重）。
    """
    requested = [str(item) for item in issue_ids]
    if not requested:
        return {"items": [], "missing_ids": []}
    placeholder, roles = _role_placeholders(action)
    marks = ",".join("?" for _ in requested)
    rows = conn.execute(
        "SELECT s.id AS issue_id, t.status AS status, COUNT(t.id) AS task_count"
        " FROM issues s"
        " LEFT JOIN flow_tasks t ON t.issue_id = s.id"
        " WHERE s.project_id = ?"
        f"   AND s.id IN ({marks})"
        "   AND EXISTS (SELECT 1 FROM project_members pm"
        "               WHERE pm.project_id = s.project_id AND pm.uid = ?"
        f"                 AND pm.revoked_at_ms IS NULL AND pm.role IN ({placeholder}))"
        " GROUP BY s.id, t.status",
        (project_id, *requested, uid, *roles),
    ).fetchall()
    buckets: dict[str, dict[str, int]] = {}
    for row in rows:
        issue_id = str(row["issue_id"] or "")
        if not issue_id:
            continue
        bucket = buckets.setdefault(issue_id, {})
        status = row["status"]
        count = int(row["task_count"] or 0)
        if status is None or count <= 0:
            continue
        bucket[str(status)] = bucket.get(str(status), 0) + count

    done_states = frozenset(phase_graph.TASK_COMPLETE_STATES)
    items: list[dict[str, Any]] = []
    missing: list[str] = []
    for issue_id in requested:
        bucket = buckets.get(issue_id)
        if bucket is None:
            missing.append(issue_id)
            continue
        items.append(
            {
                "issue_id": issue_id,
                "task_total": sum(bucket.values()),
                "task_done": sum(
                    n for status, n in bucket.items() if status in done_states
                ),
                "task_cancelled": bucket.get("cancelled", 0),
                "task_by_status": {
                    status: bucket[status] for status in sorted(bucket)
                },
            }
        )
    return {"items": items, "missing_ids": missing}


def resolve_issues(
    conn: sqlite3.Connection,
    issue_ids: Sequence[str],
    uid: str,
    *,
    include_fields: bool = False,
    action: str = ACTION_ISSUE_READ,
) -> dict[str, Any]:
    """``POST /v1/issues/resolve`` —— 按 ID 集合批量只读解析（0.7.2）。

    供已知 Issue ID 集合的消费方一次取回列表同形投影（消除逐条
    ``GET /v1/issues/{issueId}`` 的 N+1）。语义与 ``reads.list_issues`` 同源：

    - **投影**：每项走同一个 :func:`_issue_row`（默认**不含 content**）；``include_fields``
      时按项目批量取 :func:`field_value_store.value_map_for_entities`（只含本项目已选择且
      对调用者可见、且有值的字段，**不第二套解码**）。默认不带 ``fields``。
    - **可见性**：对每个 Issue 复用既有项目读权限 —— 查询内 ``EXISTS (project_members)``
      + ``_role_placeholders(action)``（action 默认 ``issue:read``，与 ``list_issues``
      同一道门）；非成员 / 角色不足 / 别的项目 / 已软删 / 不存在一律进 ``missing_ids``，
      三者不区分、不泄露存在性。每条都带 ``project_id`` 以区分跨项目结果。
    - **顺序**：``items`` 与 ``missing_ids`` 都按去重后的请求顺序（去重在 handler 做），
      两集合不交、并集 = 请求去重后的 id 集合。
    - **查询次数有限**：主查询 1 条（``s.id IN (...)`` 绑定参数）＋主 Flow 1 条 + 目标
      版本 1 条 + 整批门禁（项目开关 1 + 门禁结论 1）+ 策略按**不同 policy_key** 各一份
      + 人类主体批量 1 批（账本连接至多 1 次）；自定义字段值按项目一次（项目数可接受，
      不随条数增长）。不按条查库、不逐条开连接。
    """
    requested = [str(item) for item in issue_ids]
    if not requested:
        return {"items": [], "missing_ids": []}

    placeholder, roles = _role_placeholders(action)
    marks = ",".join("?" for _ in requested)
    issue_columns = guard.table_columns(conn, "issues")
    policy_select = (
        _workflow_policy_key_select(conn).lstrip() + ","
        if "workflow_policy_key" in issue_columns
        else " '' AS workflow_policy_key,"
    )
    deleted_clause = (
        " AND s.deleted_at_ms IS NULL" if "deleted_at_ms" in issue_columns else ""
    )
    raw_rows = conn.execute(
        "SELECT s.id AS id, s.project_id AS project_id, s.title AS title,"
        " s.status AS status, s.revision AS revision, s.owner AS story_owner,"
        " s.assignee AS assignee, s.flow AS flow, s.type AS type,"
        " s.issue_key AS issue_key, s.issue_number AS issue_number,"
        " s.parent_issue_id AS parent_issue_id,"
        f" {_issue_lifecycle_select(conn)},"
        f"{policy_select}"
        " s.updated_at AS updated_at, s.created_at AS created_at"
        " FROM issues s"
        f" WHERE s.id IN ({marks})"
        "   AND EXISTS (SELECT 1 FROM project_members pm"
        "               WHERE pm.project_id = s.project_id AND pm.uid = ?"
        f"                 AND pm.revoked_at_ms IS NULL AND pm.role IN ({placeholder}))"
        f"{deleted_clause}",
        (*requested, uid, *roles),
    ).fetchall()

    rows_by_id: dict[str, dict[str, Any]] = {}
    for row in raw_rows:
        item = dict(row)
        rows_by_id[str(item.get("id") or "")] = item
    visible_ids = [issue_id for issue_id in requested if issue_id in rows_by_id]
    missing_ids = [issue_id for issue_id in requested if issue_id not in rows_by_id]
    if not visible_ids:
        return {"items": [], "missing_ids": missing_ids}

    visible_rows = [rows_by_id[issue_id] for issue_id in visible_ids]

    # 每个项目一次：调用者在该项目的有效角色（与 role_in_project 同口径：最新授予）。
    project_ids: list[str] = []
    seen_projects: set[str] = set()
    for row in visible_rows:
        pid = str(row.get("project_id") or "")
        if pid and pid not in seen_projects:
            seen_projects.add(pid)
            project_ids.append(pid)
    project_roles: dict[str, str] = {}
    if project_ids:
        role_marks = ",".join("?" for _ in project_ids)
        for role_row in conn.execute(
            "SELECT project_id, role FROM project_members WHERE uid = ?"
            "   AND revoked_at_ms IS NULL"
            f"   AND project_id IN ({role_marks})"
            " ORDER BY granted_at_ms DESC, id DESC",
            (uid, *project_ids),
        ).fetchall():
            project_roles.setdefault(
                str(role_row["project_id"] or ""), str(role_row["role"] or "")
            )

    primaries = _primary_flows_for(conn, visible_ids)
    targets = version_store.target_versions_for(conn, visible_ids)
    sprints = sprint_store.sprints_for(conn, visible_ids)

    # 0.7.1 · #260 M3：与 list_issues 同源的字段可见性/解码（每个项目一次批量取值）。
    field_maps: dict[str, dict[str, Any]] = {}
    if include_fields:
        by_project: dict[str, list[str]] = {}
        for issue_id in visible_ids:
            pid = str(rows_by_id[issue_id].get("project_id") or "")
            by_project.setdefault(pid, []).append(issue_id)
        for pid, ids in by_project.items():
            field_maps.update(
                field_value_store.value_map_for_entities(
                    conn,
                    entity_type="issue",
                    entity_ids=ids,
                    project_id=pid,
                    project_role=project_roles.get(pid, ""),
                )
            )

    # 整批门禁投影 + 当前负责人（项目开关 1 条 + 门禁结论 1 条 + 人类主体批量 1 批）。
    views = {issue_id: _gate_row_view(rows_by_id[issue_id]) for issue_id in visible_ids}
    gate_fields_by_id: dict[str, dict[str, Any]] = {}
    try:
        gate_plans, gate_projections = issue_gate_store.batch_gate_projections(
            conn, visible_rows
        )
        candidates: list[str] = []
        seen_candidates: set[str] = set()
        for issue_id in visible_ids:
            view = views[issue_id]
            for column in ("verifier_uid", "user_id", "owner"):
                if column not in view:
                    continue
                candidate = str(view[column] or "").strip()
                if candidate and candidate not in seen_candidates:
                    seen_candidates.add(candidate)
                    candidates.append(candidate)
        accounts = subject_store.resolve_accounts(conn, candidates)
        human_uids = {
            candidate
            for candidate, account in accounts.items()
            if str(account.kind or "").strip().lower() == "human"
        }
        for issue_id in visible_ids:
            projection = gate_projections.get(issue_id) or {}
            plan = gate_plans.get(issue_id) or {}

            def _human_of(candidate: str) -> bool:
                return str(candidate or "").strip() in human_uids

            gate_fields_by_id[issue_id] = {
                "gate_policy": projection.get("gate_policy", {}),
                "issue_gates": projection.get("issue_gates", {}),
                "gate_snapshot_ref": str(projection.get("snapshot_ref", "")),
                "current_responsible": lifecycle_actions_store.current_responsible_from(
                    views[issue_id],
                    gate_plan_of=lambda _row, _plan=plan: _plan,
                    human_of=_human_of,
                ),
            }
    except sqlite3.Error:  # 与单条读面同口径：投影炸了不 500
        gate_fields_by_id = {
            issue_id: _gate_view_fields(conn, views[issue_id], issue_id)
            for issue_id in visible_ids
        }

    # available_actions：按**不同 policy_key** 各加载一次策略，跨行复用（不逐行 load_policy）。
    policy_cache: dict[str, status_policy.Policy | None] = {}

    def _actions_for(row: dict[str, Any]) -> list[dict[str, Any]]:
        key = status_policy.policy_key_of(row)
        if key not in policy_cache:
            try:
                policy_cache[key] = status_policy.load_policy(conn, key)
            except status_policy.PolicyError:
                policy_cache[key] = None
        policy = policy_cache[key]
        if policy is None:
            return []
        try:
            return status_policy.actions_for_policy(policy, row)
        except status_policy.PolicyError:
            return []

    items: list[dict[str, Any]] = []
    for issue_id in visible_ids:
        row = rows_by_id[issue_id]
        item = _issue_row(
            row,
            primaries.get(issue_id),
            targets.get(issue_id),
            sprints.get(issue_id),
            conn=None,
            available_actions=_actions_for(row),
            gate_fields=gate_fields_by_id.get(issue_id, {}),
        )
        if include_fields:
            item["fields"] = field_maps.get(issue_id, {})
        items.append(item)
    return {"items": items, "missing_ids": missing_ids}


def _primary_flows_for(
    conn: sqlite3.Connection, issue_ids: Iterable[str]
) -> dict[str, dict[str, Any]]:
    """一页 Issue 的 active 主 Flow 投影（**一条 SQL**，不做 N+1）。

    缺列 / 缺表 / 旧库 ⇒ 空映射（读面如实「没有主 Flow」，不猜）。
    """
    ids = [str(item) for item in issue_ids if str(item or "").strip()]
    if not ids:
        return {}
    columns = _binding_columns(conn)
    if not {"issue_id", "id", "flow", "binding_role", "state"}.issubset(columns):
        return {}
    select = ", ".join(
        ["issue_id"] + [name for name in _BINDING_COLUMNS if name in columns]
    )
    marks = ",".join("?" for _ in ids)
    try:
        rows = conn.execute(
            f"SELECT {select} FROM issue_flow_bindings"
            f" WHERE issue_id IN ({marks})"
            "   AND binding_role = 'primary' AND state = 'active'"
            " ORDER BY id",
            tuple(ids),
        ).fetchall()
    except sqlite3.Error:
        return {}
    return {str(item["issue_id"]): _primary_flow_projection(item) for item in rows}


# ── /v1/stories/{id} ─────────────────────────────────────────────────────

def get_issue(
    conn: sqlite3.Connection,
    story_id: str,
    uid: str,
    *,
    action: str = ACTION_STORY_READ,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """Story 详情（含 content / phases / tasks）。不可见与不存在**同一个** ``None``。

    ``now_ms``（0.5.0 · #315C）：整页 Task 的 ``execution`` 摘要共用同一个 now
    （过期投影与 ``heartbeat_age_ms`` 同口径）；不传时本函数只取一次
    ``guard.now_ms()``。
    """
    placeholder, roles = _role_placeholders(action)
    row = conn.execute(
        "SELECT s.id AS id, s.project_id AS project_id, s.title AS title,"
        " s.content AS content,"
        " s.status AS status, s.revision AS revision, s.owner AS story_owner,"
        " s.assignee AS assignee, s.flow AS flow, s.type AS type,"
        " s.issue_key AS issue_key, s.issue_number AS issue_number,"
        " s.parent_issue_id AS parent_issue_id,"
        f"{_issue_lifecycle_select(conn)},"
        f"{_workflow_policy_key_select(conn)},"
        " s.updated_at AS updated_at, s.created_at AS created_at"
        " FROM issues s"
        " WHERE (s.id = ? OR s.issue_key = ?)"
        "   AND EXISTS (SELECT 1 FROM project_members pm"
        "               WHERE pm.project_id = s.project_id AND pm.uid = ?"
        f"                 AND pm.revoked_at_ms IS NULL AND pm.role IN ({placeholder}))"
        " LIMIT 1",
        (story_id, story_id.strip().upper(), uid, *roles),
    ).fetchone()
    if row is None:
        return None

    detail = _issue_row(row, include_content=True, conn=conn)
    resolved = str(row["id"])
    # 0.7.1 · #260 M3 · §7.4：详情**默认**带自定义字段（只含已选且可见、且有值的）。
    detail_project = str(row["project_id"] or "")
    detail_role = role_in_project(conn, uid, detail_project)
    detail["fields"] = field_value_store.value_map_for_entity(
        conn,
        entity_type="issue",
        entity_id=resolved,
        project_id=detail_project,
        project_role=detail_role,
    )
    detail["target_version"] = version_store.target_version_for(conn, resolved)
    detail["target_version_id"] = (
        str(detail["target_version"].get("version_id") or "")
        if detail["target_version"]
        else ""
    )
    # 0.7.2 · 迁移 070 · Sprint 摘要（与列表投影同一份 sprints_for，缺表 ⇒ None / ""）
    detail["sprint"] = sprint_store.sprint_for(conn, resolved)
    detail["sprint_id"] = (
        str(detail["sprint"].get("sprint_id") or "") if detail["sprint"] else ""
    )
    # 036：绑定历史 + 主 Flow 投影一起给出 —— 调用方不必自己从历史里猜主次。
    binding_rows = _select_binding_rows(conn, resolved)
    detail["flow_bindings"] = [_flow_binding_row(item) for item in binding_rows]
    if "binding_role" not in _binding_columns(conn):
        # pre-036 的库（列都还没有）：与 GET .../flow 同一口径 —— 按旧读法取最后一条。
        detail["primary_flow"] = _legacy_binding_projection(conn, resolved)
    else:
        detail["primary_flow"] = _primary_of(binding_rows)
    detail["phases"] = []
    phase_columns = guard.table_columns(conn, "flow_phases")
    if phase_columns:
        wanted = [
            column
            for column in (
                "id",
                "title",
                "sequence",
                "status",
                "parallel_group",
                "join_policy",
                # 061（0.5.3 · #401）：Phase 的乐观锁版本号（PATCH /v1/phases/{phaseId} 的 If-Match 值）
                "revision",
            )
            if column in phase_columns
        ]
        phase_rows = conn.execute(
            f"SELECT {', '.join(wanted)} FROM flow_phases"
            " WHERE issue_id = ? ORDER BY sequence, id",
            (resolved,),
        ).fetchall()
    else:  # pragma: no cover - flow_phases 是必需表，这里只是不炸
        phase_rows = []
    # 阶段图（036 · 阶段 3）：入边 + 派生的 blocked。老库没有边表 ⇒ 空图，读面照旧。
    phase_status = {str(row["id"]): str(row["status"] or "") for row in phase_rows}
    phase_deps = phase_graph.dependency_map(conn, resolved) if phase_rows else {}
    phase_blocked = phase_graph.phase_blockers(phase_status, phase_deps)
    detail["phases"] = [
        _phase_row(
            row,
            phase_deps.get(str(row["id"]), []),
            phase_blocked.get(str(row["id"]), []),
        )
        for row in phase_rows
    ]
    #: 阶段边**原样给出**（depends_on / rework / handoff）：返工边是历史事实，
    #: 读面不做「只留 depends_on」的裁剪 —— 那会让审计看不见返工回路。
    detail["phase_edges"] = phase_graph.list_edges(conn, resolved)

    deps: dict[str, list[str]] = {}
    try:
        for dep in conn.execute(
            "SELECT task_id, depends_on FROM task_dependencies"
            " WHERE task_id IN (SELECT id FROM flow_tasks WHERE issue_id = ?)"
            " ORDER BY depends_on",
            (resolved,),
        ).fetchall():
            deps.setdefault(str(dep["task_id"] or ""), []).append(str(dep["depends_on"] or ""))
    except sqlite3.Error:  # 迁移未装 ⇒ 依赖为空（不伪造边）
        deps = {}

    detail["tasks"] = []
    task_rows = conn.execute(
        "SELECT t.* FROM flow_tasks t"
        " JOIN flow_phases p ON p.id = t.phase_id"
        " WHERE t.issue_id = ?"
        " ORDER BY p.sequence, t.sequence, t.id",
        (resolved,),
    ).fetchall()
    task_status = {str(item["id"] or ""): str(item["status"] or "") for item in task_rows}
    task_blocked = phase_graph.task_blockers(task_status, deps)
    # 0.5.0 · #315C：整页一次批量查 claims / runs / agent_runs（禁止每 Task 一次查询），
    # 用与专用执行读面同一套投影算出轻量 execution 摘要；now 本页只取一次。
    execution_summaries = _task_execution_summaries(
        conn,
        [str(item["id"] or "") for item in task_rows],
        now_ms=int(now_ms if now_ms is not None else guard.now_ms()),
        # 0.6.0 · #408：同一 Issue 的 Task 同属一个项目 ⇒ 模式一次读出传下去
        lease_expiry_lazy=claim_lease_store.project_lease_expires_implicitly(
            conn, str(row["project_id"] or "")
        ),
    )
    # 0.7.1 · #260 M3 · §7.4：详情里的 Task 同样默认带 ``fields``（一页一次批量取）。
    task_field_maps = field_value_store.value_map_for_entities(
        conn,
        entity_type="task",
        entity_ids=[str(item["id"] or "") for item in task_rows],
        project_id=detail_project,
        project_role=detail_role,
    )
    detail["tasks"] = []
    for item in task_rows:
        task_view = _task_row(
            item,
            deps.get(str(item["id"] or ""), []),
            task_blocked.get(str(item["id"] or ""), []),
            execution_summaries.get(str(item["id"] or "")),
        )
        task_view["fields"] = task_field_maps.get(str(item["id"] or ""), {})
        detail["tasks"].append(task_view)
    # 036 · 阶段 4：联调 Gate 结论 + 「进 resolved 是否就绪」。
    # 🔴 没有 Gate 的 Flow 如实给 ``gate_mode='none'`` / ``gates=[]`` —— 空真放行，
    #    但**不伪造一条 pass**（读方分得清「验过了」和「这 Flow 没有验收门」）。
    detail["gates"] = gate_store.required_gates(conn, resolved)
    detail["resolution"] = gate_store.resolution_projection(conn, resolved)
    return detail


# ── /v1/stories/{id}/flow ────────────────────────────────────────────────

def resolve_issue_id(conn: sqlite3.Connection, ident: str) -> str:
    """把 ``issue_id`` 或 ``KEY-123`` 解析成内部 id；解析不到原样返回。"""
    raw = str(ident or "").strip()
    if not raw:
        return raw
    row = conn.execute(
        "SELECT id FROM issues WHERE id = ? OR issue_key = ? LIMIT 1",
        (raw, raw.upper()),
    ).fetchone()
    return str(row["id"]) if row is not None else raw


def get_issue_by_project_number(
    conn: sqlite3.Connection,
    project_ref: str,
    number: str,
    uid: str,
    *,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """``/v1/projects/{projectRef}/issues/{n}`` —— 项目内短路径。

    ``projectRef`` 可以是项目 id、``project_key`` 或项目名（走唯一解析点
    ``flow/projects.py::resolve_project_ref``；歧义 / 不存在 ⇒ ``None``）；``number``
    是项目内序号。解析成 ``<KEY>-<n>`` 后复用 :func:`get_issue`，可见性判定与全局路径
    完全一致。``now_ms`` 原样透传（整页 Task 的 ``execution`` 摘要共用同一个 now）。
    """
    raw_ref = str(project_ref or "").strip()
    if not raw_ref:
        return None
    try:
        seq = int(str(number or "").strip())
    except (TypeError, ValueError):
        return None
    if seq <= 0:
        return None
    project = project_store.resolve_project_ref(raw_ref, conn=conn).project
    if project is None:
        return None
    key = str(project.project_key or "").strip()
    if not key:
        return None
    return get_issue(conn, f"{key}-{seq}", uid, now_ms=now_ms)


def get_story_flow(conn: sqlite3.Connection, story_id: str, uid: str) -> dict[str, Any] | None:
    """Flow 实例：**主 Flow** / 绑定时刻的模板快照 / 绑定状态 + 阶段。

    🔴 只认 **active 主 Flow**（``binding_role='primary' AND state='active'``）：
    曾经这里取 ``ORDER BY id DESC LIMIT 1`` —— 一旦出现 Sub Flow 或 ``superseded``
    行，它会把**子 Flow / 已停用的历史行**顶成「这条 Issue 的 Flow」。主次由绑定行
    自己回答，不由写入顺序回答。

    ``flow_version`` / ``flow_digest`` 读的是主绑定行上的快照（迁移 031），
    **不读现在的模板文件** —— 模板后续演化不得改变已绑定 Story 的语义。
    ``snapshot_source`` 如实交代这份值的来源：

    - ``binding`` — 主绑定行带快照（031 之后写的新行）
    - ``legacy`` — 主绑定行是老行（031 之前写的，两列都是空串）：无快照可追溯
    - ``unbound`` — 没有 active 主 Flow（无绑定 / 都已 supersede / 只有未分类行）

    不可见或不存在 ⇒ ``None``。
    """
    story = get_issue(conn, story_id, uid)
    if story is None:
        return None
    resolved = str(story["issue_id"] or story_id)
    if "binding_role" not in _binding_columns(conn):
        # 036 之前的库：还没有主次概念 ⇒ 按旧读法取最后一条（读侧不改写历史，
        # 也不假装它是「已分类的主 Flow」）。快照列同样可能缺 ⇒ 如实空串。
        primary = _legacy_binding_projection(conn, resolved)
    else:
        primary = _primary_of(_select_binding_rows(conn, resolved))
    if primary is None:
        flow_name = flow_version = flow_digest = ""
        snapshot_source = "unbound"
        bound_at_ms = 0
    else:
        flow_name = str(primary.get("flow") or "")
        flow_version = str(primary.get("flow_version") or "")
        flow_digest = str(primary.get("flow_digest") or "")
        snapshot_source = "binding" if (flow_version or flow_digest) else "legacy"
        bound_at_ms = int(primary.get("bound_at_ms") or 0)
    return {
        "story_id": story["id"],
        "flow": flow_name or story["flow"],
        # 绑定时刻的快照（固化在主绑定行上）；老行如实返回空串。
        "flow_version": flow_version,
        "flow_digest": flow_digest,
        "snapshot_source": snapshot_source,
        "bound_at_ms": bound_at_ms,
        "primary_flow": primary,
        "phases": story["phases"],
    }


# ── /v1/stories/{id}/events ──────────────────────────────────────────────

def story_events(
    conn: sqlite3.Connection,
    story_id: str,
    *,
    after: Any = 0,
    limit: Any = event_store.LIMIT_DEFAULT,
) -> dict[str, Any]:
    """Story 自身 + 其任务的事件流（``id > after``，升序）。"""
    try:
        after_id = int(after or 0)
    except (TypeError, ValueError):
        raise errors.invalid_argument("after_must_be_integer")
    if after_id < 0:
        raise errors.invalid_argument("after_must_be_non_negative")
    task_ids = [
        str(row[0] or "")
        for row in conn.execute(
            "SELECT id FROM flow_tasks WHERE issue_id = ? ORDER BY sequence, id", (story_id,)
        ).fetchall()
    ]
    found = event_store.list_for_resources(
        [story_id, *task_ids],
        after_id=after_id,
        resource_types=("issue", "story", "task"),
        limit=limit,
        conn=conn,
    )
    page_size = min(pagination.clamp_limit(limit, default=event_store.LIMIT_DEFAULT), 200)
    items = [item.to_dict() for item in found[:page_size]]
    next_after = int(items[-1]["id"]) if items else after_id
    return {"items": items, "next_after": next_after}


# ── /v1/issues/{issueId}/gates/{gateKey}/decisions ────────────────────────

def issue_gate_decisions(
    conn: sqlite3.Connection,
    issue_id: str,
    gate_key: str,
    *,
    limit: Any = 50,
) -> list[dict[str, Any]]:
    """Issue 级门禁结论历史（**倒序**：最新在前；只追加，不删行）。

    054 未装（缺表）⇒ 空列表（读面不 500）。每条带 ``decision`` / ``decided_by`` /
    ``reason`` / ``evidence`` / ``snapshot_ref`` / ``created_at_ms``。
    """
    try:
        cap = max(1, min(int(limit or 50), 200))
    except (TypeError, ValueError):
        cap = 50
    return issue_gate_store.results_for(conn, issue_id, gate_key)[:cap]


# ── /v1/operations/{key} ─────────────────────────────────────────────────

def operation_result(
    conn: sqlite3.Connection,
    key: str,
    uid: str,
    *,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """幂等结果查询（**只读幂等表，不重放副作用**）。

    返回 ``{"status_code": 当时的状态码, "response": 当时的响应体}``；
    查不到 / 键已过 TTL / 表不存在 ⇒ ``None``（接口层回 404）。

    三条边界：

    - **作用域按主体**：只查 ``subject_uid = uid`` 的行。别人用同一个键跑的
      操作对本次调用方等于不存在（幂等表主键就是 ``(key, subject_uid)``）。
    - **过期即不存在**：TTL 到了这个键可以被重新占用，历史值不再代表「这次操
      作」⇒ 与「查不到」同一处理（不返回一条会误导客户端重放的新旧混血结果）。
    - ``status_code == 0`` 表示首次请求**仍在执行**（账已登记、结果未写回）。
      接口层据此回 409 ``idempotency_in_progress``，而不是拿 0 冒充「当时那次
      响应」。
    """
    outcome = idempotency.lookup(str(key or ""), subject_uid=str(uid or ""), conn=conn)
    if outcome is None:
        return None
    now = int(now_ms if now_ms is not None else guard.now_ms())
    if outcome.expires_at_ms and outcome.expires_at_ms <= now:
        return None
    stored = outcome.response
    body = stored.get("data") if isinstance(stored, dict) else None
    if not isinstance(body, dict):
        body = stored if isinstance(stored, dict) else None
    return {"status_code": int(outcome.status_code or 0), "response": body}


# ── /v1/agent-branches（044 · 0.3.0 S0 只读基础视图） ────────────────────
#
# owner 隔离：可见 ⇔ 分支创建者本人，或该分支上某条 run 的 owner
# （SQL 片段与 repository 共用 ``branch_store.branch_visibility_clause``）。
# 不可见与不存在同一条路径：静默走 ``_agent_branch_row`` 的 WHERE（不 404 探测）。
# 旧库（044 之前）没建表 ⇒ 列表 200 + 空、详情 404，不 500。


def _agent_branch_row(
    conn: sqlite3.Connection, branch_id: str, uid: str
) -> sqlite3.Row | None:
    """按「可见性 + id」取行；不可见 ⇒ ``None``（调用方回 404）。"""
    if not guard.has_table(conn, "agent_branches"):
        return None
    visibility, _ = branch_store.branch_visibility_clause("b")
    return conn.execute(
        f"SELECT b.* FROM agent_branches b WHERE b.branch_id = ? AND {visibility} LIMIT 1",
        (str(branch_id or ""), str(uid or ""), str(uid or ""), str(uid or "")),
    ).fetchone()


def _branch_runs(conn: sqlite3.Connection, branch_id: str) -> list[dict[str, Any]]:
    """该分支的 run（升序：首条是建支那条 run）。缺表 ⇒ 空。"""
    if not guard.has_table(conn, "agent_runs"):
        return []
    rows = conn.execute(
        "SELECT * FROM agent_runs WHERE branch_id = ? ORDER BY created_at_ms, run_id",
        (str(branch_id),),
    ).fetchall()
    return [branch_store.run_to_dict(row) for row in rows]


def list_agent_branches(
    conn: sqlite3.Connection,
    uid: str,
    *,
    state: str | None = None,
    project_id: str | None = None,
    cursor: str | None = None,
    limit: Any = pagination.LIMIT_DEFAULT,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """当前主体可见的分支（新 → 旧，排序键 ``(created_at_ms, branch_id)``）。"""
    if not guard.has_table(conn, "agent_branches"):
        return {"items": [], "next_cursor": None}
    state_filter = (state or "").strip()
    project_filter = (project_id or "").strip()
    scope = f"agent-branches:{uid}:{state_filter}:{project_filter}"
    keys = decode_keyset(cursor, scope=scope, secret=secret)
    page_size = pagination.clamp_limit(limit)
    visibility, _ = branch_store.branch_visibility_clause("b")
    params: list[Any] = [str(uid), str(uid), str(uid)]
    extra = ""
    if state_filter:
        extra += " AND b.state = ?"
        params.append(state_filter)
    if project_filter:
        extra += " AND b.project_id = ?"
        params.append(project_filter)
    # 降序 keyset：无游标 ⇒ 不加比较条件（不能用 0 当哨兵，那会滤掉全部正时间戳）
    if keys:
        extra += (
            " AND (b.created_at_ms < ? OR (b.created_at_ms = ? AND b.branch_id < ?))"
        )
        params.extend([_int(keys[0]), _int(keys[0]), str(keys[1])])
    params.append(page_size + 1)
    rows = conn.execute(
        f"SELECT b.* FROM agent_branches b WHERE {visibility}{extra}"
        " ORDER BY b.created_at_ms DESC, b.branch_id DESC LIMIT ?",
        tuple(params),
    ).fetchall()
    return _paginate(
        rows,
        limit=page_size,
        item_fn=branch_store.branch_to_dict,
        key_fn=lambda row: (row["created_at_ms"], row["branch_id"]),
        scope=scope,
        secret=secret,
    )


def get_agent_branch(
    conn: sqlite3.Connection, branch_id: str, uid: str
) -> dict[str, Any] | None:
    """分支详情：分支 + 该分支的 runs + ``current_run``（悬空引用 ⇒ None）。"""
    row = _agent_branch_row(conn, branch_id, uid)
    if row is None:
        return None
    branch = branch_store.branch_to_dict(row)
    runs = _branch_runs(conn, branch["branch_id"])
    current = next(
        (item for item in runs if item["run_id"] == branch["current_run_id"]), None
    )
    return {"branch": branch, "runs": runs, "current_run": current}


def list_agent_branch_acceptances(
    conn: sqlite3.Connection, branch_id: str, uid: str
) -> dict[str, Any] | None:
    """``GET /v1/agent-branches/{branchId}/acceptance-tasks``（owner 隔离读）。

    不可见 / 不存在 ⇒ ``None``（调用方回 404 ``agent_branch_not_found``）。
    返回该分支全部 handoff 上的验收任务（含历史 decided 记录）。
    """
    row = _agent_branch_row(conn, branch_id, uid)
    if row is None:
        return None
    branch = branch_store.branch_to_dict(row)
    branch_id_s = str(branch["branch_id"])
    return {
        "branch_id": branch_id_s,
        "items": branch_store.list_acceptances(conn, branch_id=branch_id_s),
    }


def list_agent_branch_merges(
    conn: sqlite3.Connection, branch_id: str, uid: str
) -> dict[str, Any] | None:
    """``GET /v1/agent-branches/{branchId}/merges``（owner 隔离读）。

    不可见 / 不存在 ⇒ ``None``（调用方回 404 ``agent_branch_not_found``）。
    返回该分支全部合回记录（含 conflict / failed / revalidation_required）。
    """
    row = _agent_branch_row(conn, branch_id, uid)
    if row is None:
        return None
    branch = branch_store.branch_to_dict(row)
    branch_id_s = str(branch["branch_id"])
    return {
        "branch_id": branch_id_s,
        "items": branch_store.list_merges(conn, branch_id_s),
    }


def get_agent_branch_audit(
    conn: sqlite3.Connection,
    branch_id: str,
    uid: str,
    *,
    limit: Any = branch_audit.EVENTS_LIMIT_DEFAULT,
    cursor: str | None = None,
    secret: str | bytes | None = None,
) -> dict[str, Any] | None:
    """分支审计视图（可还原全过程；0.3.0 · S2e2 脱敏 + 事件分页）。

    - 每条 run 带 attempt 历史 / checkpoint（**去掉 state 正文**，只留 digest 与
      state_ref）/ effect 对账状态 / 事件流 / 交接 manifest 元数据；
    - 合回记录、验收任务、逐 run 预算 usage、discard 记录、env fingerprint、
      file_scope、context manifest 摘要；
    - 事件流按 ``(created_at_ms, event_id)`` keyset 分页（``events_next_cursor``）；
    - **脱敏**：密钥 / endpoint / 对话正文类字段一律 ``[redacted]``，过长串截断；
    - 旧库缺表缺列 ⇒ 对应数组为空，不 500。
    """
    detail = get_agent_branch(conn, branch_id, uid)
    if detail is None:
        return None
    branch = detail["branch"]
    branch_id_s = str(branch["branch_id"])
    audit_runs: list[dict[str, Any]] = []
    flat_attempts: list[dict[str, Any]] = []
    context_manifests: list[dict[str, Any]] = []
    delivery_ids: set[str] = set()
    for run in detail["runs"]:
        run_id = str(run["run_id"])
        handoffs = branch_store.list_handoffs(conn, agent_run_id=run_id)
        delivery_ids.update(str(item["delivery_id"]) for item in handoffs)
        checkpoints = [
            {key: value for key, value in item.items() if key != "state"}
            for item in branch_store.list_checkpoints(conn, run_id)
        ]
        attempts = branch_store.list_attempts(conn, run_id)
        run_view = branch_audit.audit_run(run)
        sanitized_attempts = [branch_audit.sanitize(item) for item in attempts]
        audit_runs.append(
            {
                **run_view,
                "attempts": sanitized_attempts,
                "checkpoints": [branch_audit.sanitize(item) for item in checkpoints],
                "effects": [
                    branch_audit.sanitize(item)
                    for item in branch_store.list_effects(conn, run_id)
                ],
                "events": [
                    branch_audit.audit_event(item)
                    for item in branch_store.list_events(conn, run_id)
                ],
                "handoffs": [branch_audit.audit_handoff(item) for item in handoffs],
            }
        )
        for attempt in sanitized_attempts:
            flat_attempts.append(
                {
                    **attempt,
                    "run_id": str(attempt.get("run_id") or run_id),
                    "role": run.get("role"),
                    "route_id": run_view.get("route_id", ""),
                    "llm_provider": run_view.get("llm_provider", ""),
                    "llm_model": run_view.get("llm_model", ""),
                }
            )
        manifest = run_view.get("context_manifest") or {}
        if manifest or run_view.get("context_mode"):
            context_manifests.append(
                {
                    "run_id": run_id,
                    "context_mode": str(run_view.get("context_mode") or ""),
                    "manifest": manifest,
                    "digest": str(manifest.get("digest") or "") if isinstance(manifest, dict) else "",
                }
            )
    branch_handoffs = branch_store.list_handoffs(conn, branch_id=branch_id_s)
    delivery_ids.update(str(item["delivery_id"]) for item in branch_handoffs)
    acceptances = branch_store.list_acceptances(
        conn, branch_id=branch_id_s, delivery_ids=sorted(delivery_ids)
    )
    merges = branch_store.list_merges(conn, branch_id_s)
    events_page = branch_audit.page_branch_events(
        conn, branch_id=branch_id_s, limit=limit, cursor=cursor, secret=secret
    )
    return {
        "branch": branch_audit.audit_branch(branch),
        "runs": audit_runs,
        "attempts": flat_attempts,
        "events": events_page["events"],
        "events_next_cursor": events_page["next_cursor"],
        "handoffs": [branch_audit.audit_handoff(item) for item in branch_handoffs],
        "merges": [branch_audit.audit_merge(item) for item in merges],
        "acceptances": [branch_audit.audit_acceptance(item) for item in acceptances],
        "discard": branch_audit.latest_discard_record(conn, branch_id_s),
        "env_fingerprint": branch_audit.sanitize_fingerprint(
            branch.get("env_fingerprint")
        ),
        "file_scope": branch_audit.sanitize(branch.get("file_scope") or []),
        "context_manifests": context_manifests,
        "budget_usage": [
            {"run_id": item["run_id"], "budget": item["budget"], "used": item["used"]}
            for item in detail["runs"]
        ],
        "limit": events_page["limit"],
    }


# ── /v1/agent-runs（0.3.0 S1a · agent run 生命周期只读视图） ────────────────
#
# owner 隔离：可见 ⇔ ``run.owner_uid == 主体`` 或 ``run.created_by_uid == 主体``。
# 不可见与不存在同一路径（静默走 ``_agent_run_row`` 的 WHERE）⇒ 404
# ``agent_run_not_found``，不泄露存在性。旧库（044 之前）没建表 ⇒ 列表 200 空、
# 详情 404，不 500。

_RUN_VISIBILITY = "(r.owner_uid = ? OR r.created_by_uid = ?)"


def _agent_run_row(
    conn: sqlite3.Connection, run_id: str, uid: str
) -> sqlite3.Row | None:
    """按「可见性 + id」取 agent run 行；不可见 ⇒ ``None``（调用方回 404）。"""
    if not guard.has_table(conn, "agent_runs"):
        return None
    return conn.execute(
        f"SELECT r.* FROM agent_runs r WHERE r.run_id = ? AND {_RUN_VISIBILITY} LIMIT 1",
        (str(run_id or ""), str(uid or ""), str(uid or "")),
    ).fetchone()


def list_agent_runs(
    conn: sqlite3.Connection,
    uid: str,
    *,
    status: str | None = None,
    project_id: str | None = None,
    parent_run_id: str | None = None,
    root_run_id: str | None = None,
    cursor: str | None = None,
    limit: Any = pagination.LIMIT_DEFAULT,
    secret: str | bytes | None = None,
) -> dict[str, Any]:
    """当前主体可见的 agent run（新 → 旧，排序键 ``(created_at_ms, run_id)``）。"""
    if not guard.has_table(conn, "agent_runs"):
        return {"items": [], "next_cursor": None}
    status_filter = (status or "").strip()
    project_filter = (project_id or "").strip()
    parent_filter = (parent_run_id or "").strip()
    root_filter = (root_run_id or "").strip()
    scope = (
        f"agent-runs:{uid}:{status_filter}:{project_filter}:{parent_filter}:{root_filter}"
    )
    keys = decode_keyset(cursor, scope=scope, secret=secret)
    page_size = pagination.clamp_limit(limit)
    params: list[Any] = [str(uid), str(uid)]
    extra = ""
    for column, value in (
        ("status", status_filter),
        ("project_id", project_filter),
        ("parent_run_id", parent_filter),
        ("root_run_id", root_filter),
    ):
        if value:
            extra += f" AND r.{column} = ?"
            params.append(value)
    if keys:
        extra += " AND (r.created_at_ms < ? OR (r.created_at_ms = ? AND r.run_id < ?))"
        params.extend([_int(keys[0]), _int(keys[0]), str(keys[1])])
    params.append(page_size + 1)
    rows = conn.execute(
        f"SELECT r.* FROM agent_runs r WHERE {_RUN_VISIBILITY}{extra}"
        " ORDER BY r.created_at_ms DESC, r.run_id DESC LIMIT ?",
        tuple(params),
    ).fetchall()
    return _paginate(
        rows,
        limit=page_size,
        item_fn=branch_store.run_to_dict,
        key_fn=lambda row: (row["created_at_ms"], row["run_id"]),
        scope=scope,
        secret=secret,
    )


def get_agent_run_handoff(
    conn: sqlite3.Connection, run_id: str, uid: str
) -> dict[str, Any] | None:
    """``GET /v1/agent-runs/{runId}/handoff`` —— 最新 handoff manifest 元数据 + digest。

    owner 隔离：run 不可见 / 不存在 ⇒ ``None``（调用方回 404
    ``agent_run_not_found``）。可见但尚未提交 handoff ⇒ ``handoff=None`` 与空 digest。
    """
    row = _agent_run_row(conn, run_id, uid)
    if row is None:
        return None
    items = branch_store.list_handoffs(conn, agent_run_id=str(row["run_id"]), limit=1)
    latest = items[0] if items else None
    return {
        "run_id": str(row["run_id"]),
        "handoff": latest,
        "manifest_digest": str(latest.get("manifest_digest") or "") if latest else "",
    }


def get_agent_run(
    conn: sqlite3.Connection, run_id: str, uid: str
) -> dict[str, Any] | None:
    """run 详情：run + attempts（升序）+ events（seq 升序）+ checkpoints + effects。

    0.3.0 S1b 起详情带 ``checkpoints``（含 state 正文）与 ``effects``（对账状态）。
    """
    row = _agent_run_row(conn, run_id, uid)
    if row is None:
        return None
    run = branch_store.run_to_dict(row)
    run_id_s = str(run["run_id"])
    return {
        "run": run,
        "attempts": branch_store.list_attempts(conn, run_id_s),
        "events": branch_store.list_events(conn, run_id_s),
        "checkpoints": branch_store.list_checkpoints(conn, run_id_s),
        "effects": branch_store.list_effects(conn, run_id_s),
    }


def get_agent_run_tree(
    conn: sqlite3.Connection, run_id: str, uid: str
) -> dict[str, Any] | None:
    """``GET /v1/agent-runs/{runId}/tree`` —— 以该 run 为根的子树（owner 隔离）。

    节点字段：``name``（树内路径，按 role 分段；同 role 兄弟带 ``#2`` 后缀）、
    ``role`` / ``status`` / ``attempt_no`` / ``latest_step`` / ``latest_progress``
    （最新 ``run.progress`` 摘要）/ ``waiting_reason`` / ``created_at_ms`` /
    ``started_at_ms`` / ``ended_at_ms``。**不**返回路由快照 / manifest 正文 /
    完整对话等内部字段。根 run 不可见 ⇒ ``None``（调用方回 404）。
    """
    row = _agent_run_row(conn, run_id, uid)
    if row is None:
        return None
    root = branch_store.run_to_dict(row)
    runs: list[dict[str, Any]] = []
    if guard.has_table(conn, "agent_runs"):
        rows = conn.execute(
            "SELECT * FROM agent_runs WHERE root_run_id = ?"
            " ORDER BY created_at_ms ASC, run_id ASC",
            (str(root["root_run_id"]),),
        ).fetchall()
        runs = [
            item
            for item in (branch_store.run_to_dict(r) for r in rows)
            if _run_node_visible(item, uid)
        ]
    nodes = _project_run_tree(
        conn,
        runs,
        root_ids=[str(root["run_id"])],
        fallback_roots=False,
    )
    return {
        "root_run_id": str(root["run_id"]),
        "branch_id": root.get("branch_id"),
        "nodes": nodes,
        "count": len(nodes),
    }


def get_agent_branch_tree(
    conn: sqlite3.Connection, branch_id: str, uid: str
) -> dict[str, Any] | None:
    """``GET /v1/agent-branches/{branchId}/tree`` —— 分支 + 挂在该分支的 runs 森林。

    根节点 = 直接挂在分支上的 run（``branch_id`` 命中）；子节点 = 沿
    ``parent_run_id`` 的后代。每个节点与 ``GET /v1/agent-runs/{runId}/tree`` 同形，
    额外带 ``is_current``（是否分支的 ``current_run_id``）。分支不可见 ⇒ ``None``。
    """
    row = _agent_branch_row(conn, branch_id, uid)
    if row is None:
        return None
    branch = branch_store.branch_to_dict(row)
    branch_id_s = str(branch["branch_id"])
    runs: list[dict[str, Any]] = []
    branch_roots: list[str] = []
    if guard.has_table(conn, "agent_runs"):
        root_rows = conn.execute(
            "SELECT * FROM agent_runs WHERE branch_id = ? ORDER BY created_at_ms ASC, run_id ASC",
            (branch_id_s,),
        ).fetchall()
        branch_runs = [
            item
            for item in (branch_store.run_to_dict(r) for r in root_rows)
            if _run_node_visible(item, uid)
        ]
        branch_roots = [str(item["run_id"]) for item in branch_runs]
        by_id = {str(item["run_id"]): item for item in branch_runs}
        root_ids = sorted({str(item["root_run_id"]) for item in branch_runs})
        if root_ids:
            marks = ",".join("?" for _ in root_ids)
            tree_rows = conn.execute(
                f"SELECT * FROM agent_runs WHERE root_run_id IN ({marks})"
                " ORDER BY created_at_ms ASC, run_id ASC",
                tuple(root_ids),
            ).fetchall()
            children: dict[str, list[dict[str, Any]]] = {}
            for r in tree_rows:
                item = branch_store.run_to_dict(r)
                if not _run_node_visible(item, uid):
                    continue
                rid = str(item["run_id"])
                by_id.setdefault(rid, item)
                pid = str(item.get("parent_run_id") or "")
                if pid:
                    children.setdefault(pid, []).append(item)
            # 只保留 branch 根 + 其后代（BFS；按创建顺序）
            frontier = list(branch_roots)
            seen = set(frontier)
            while frontier:
                nxt: list[str] = []
                for rid in frontier:
                    for child in children.get(rid, []):
                        cid = str(child["run_id"])
                        if cid in seen:
                            continue
                        seen.add(cid)
                        nxt.append(cid)
                frontier = nxt
            runs = [by_id[rid] for rid in branch_roots] + [
                by_id[rid] for rid in seen if rid not in set(branch_roots)
            ]
            runs.sort(key=lambda item: (int(item.get("created_at_ms") or 0), str(item.get("run_id"))))
    nodes = _project_run_tree(
        conn,
        runs,
        root_ids=branch_roots,
        fallback_roots=False,
        current_run_id=str(branch.get("current_run_id") or ""),
    )
    return {
        "branch": branch,
        "run_ids": branch_roots,
        "nodes": nodes,
        "count": len(nodes),
    }


def _run_node_visible(run: dict[str, Any], uid: str) -> bool:
    """节点级 owner 隔离：owner_uid 或 created_by_uid 是调用方本人。"""
    viewer = str(uid or "").strip()
    if not viewer:
        return False
    return (
        str(run.get("owner_uid") or "") == viewer
        or str(run.get("created_by_uid") or "") == viewer
    )


def _run_latest_progress(conn: sqlite3.Connection, run_id: str) -> dict[str, Any] | None:
    """最新一条 ``run.progress`` 事件的摘要（无 ⇒ None）。"""
    if not guard.has_table(conn, "agent_events"):
        return None
    row = conn.execute(
        "SELECT * FROM agent_events WHERE run_id = ? AND event_type = 'run.progress'"
        " ORDER BY seq DESC LIMIT 1",
        (str(run_id),),
    ).fetchone()
    if row is None:
        return None
    event = branch_store.event_to_dict(row)
    raw_payload = event.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    return {
        "step": str(payload.get("step") or ""),
        "percent": payload.get("percent"),
        "summary": str(payload.get("summary") or ""),
        "attempt_no": payload.get("attempt_no"),
        "truncated": bool(payload.get("truncated")),
        "at_ms": int(event.get("created_at_ms") or 0),
    }


def _run_latest_checkpoint_step(conn: sqlite3.Connection, run_id: str) -> str:
    if not guard.has_table(conn, "agent_checkpoints"):
        return ""
    row = conn.execute(
        "SELECT step_key FROM agent_checkpoints WHERE run_id = ? AND step_key != ''"
        " ORDER BY seq DESC LIMIT 1",
        (str(run_id),),
    ).fetchone()
    return str(row["step_key"] or "") if row is not None else ""


def _run_max_attempt_no(conn: sqlite3.Connection, run_id: str) -> int:
    if not guard.has_table(conn, "agent_attempts"):
        return 0
    row = conn.execute(
        "SELECT COALESCE(MAX(attempt_no), 0) AS n FROM agent_attempts WHERE run_id = ?",
        (str(run_id),),
    ).fetchone()
    return int(row["n"] or 0) if row is not None else 0


def _run_tree_node(
    conn: sqlite3.Connection,
    run: dict[str, Any],
    *,
    name: str,
    depth: int,
    is_current: bool,
) -> dict[str, Any]:
    run_id = str(run["run_id"])
    progress = _run_latest_progress(conn, run_id)
    step = str((progress or {}).get("step") or "")
    if not step:
        step = _run_latest_checkpoint_step(conn, run_id)
    return {
        "run_id": run_id,
        "parent_run_id": run.get("parent_run_id"),
        "name": name,
        "depth": depth,
        "role": str(run.get("role") or "executor"),
        "status": str(run.get("status") or ""),
        "attempt_no": _run_max_attempt_no(conn, run_id),
        "latest_step": step,
        "latest_progress": progress,
        "waiting_reason": str(run.get("waiting_reason") or ""),
        "branch_id": run.get("branch_id"),
        "created_at_ms": int(run.get("created_at_ms") or 0),
        "started_at_ms": run.get("started_at_ms"),
        "ended_at_ms": run.get("ended_at_ms"),
        "is_current": bool(is_current),
    }


def _project_run_tree(
    conn: sqlite3.Connection,
    runs: list[dict[str, Any]],
    *,
    root_ids: list[str],
    fallback_roots: bool,
    current_run_id: str = "",
) -> list[dict[str, Any]]:
    """把 run 列表投影成带 ``name``（树内路径）的子森林（按创建顺序 DFS）。"""
    by_id: dict[str, dict[str, Any]] = {str(item["run_id"]): item for item in runs}
    children: dict[str, list[str]] = {}
    for item in runs:
        rid = str(item["run_id"])
        pid = str(item.get("parent_run_id") or "")
        if pid and pid in by_id and pid != rid:
            children.setdefault(pid, []).append(rid)
    roots = [rid for rid in root_ids if rid in by_id]
    if fallback_roots:
        seen_roots = set(roots)
        for item in runs:
            rid = str(item["run_id"])
            pid = str(item.get("parent_run_id") or "")
            if rid in seen_roots or (pid and pid in by_id):
                continue
            roots.append(rid)
            seen_roots.add(rid)
    nodes: list[dict[str, Any]] = []
    visited: set[str] = set()

    def _segments(sibling_ids: list[str]) -> dict[str, str]:
        bases: dict[str, str] = {}
        for rid in sibling_ids:
            role = str(by_id[rid].get("role") or "run") or "run"
            bases[rid] = role
        counts: dict[str, int] = {}
        for base in bases.values():
            counts[base] = counts.get(base, 0) + 1
        used: dict[str, int] = {}
        out: dict[str, str] = {}
        for rid in sibling_ids:
            base = bases[rid]
            if counts[base] <= 1:
                out[rid] = base
                continue
            used[base] = used.get(base, 0) + 1
            out[rid] = base if used[base] == 1 else f"{base}#{used[base]}"
        return out

    def _walk(sibling_ids: list[str], parent_path: str, depth: int) -> None:
        segs = _segments(sibling_ids)
        for rid in sibling_ids:
            if rid in visited:
                continue
            visited.add(rid)
            item = by_id[rid]
            name = f"{parent_path}/{segs[rid]}" if parent_path else segs[rid]
            nodes.append(
                _run_tree_node(
                    conn,
                    item,
                    name=name,
                    depth=depth,
                    is_current=(rid == current_run_id),
                )
            )
            kids = children.get(rid) or []
            if kids:
                _walk(kids, name, depth + 1)

    _walk(roots, "", 0)
    return nodes


# ── /v1/tasks/{taskId}/execution（0.5.0 · #315B）────────────────────────────
#
# 只读执行视图：尝试（task_claims）/ 执行实例（runs）/ 智能体运行（agent_runs）
# 三层派生，**零写 SQL**、不调用 ``_expire_claims``。过期只是读面投影
# （``effective_state`` / ``lease_expired``），数据库原值一字不改。

_TASK_EXECUTION_NONTERMINAL_RUN_STATES = ("running", "blocked", "cancel_requested")
_TASK_EXECUTION_FAILURE_ORDER = {"run": 0, "agent_run": 1, "lease_expired": 2}


def _row_text(row: sqlite3.Row, column: str, default: str = "") -> str:
    """读一列文本；老库缺列 / NULL ⇒ ``default``（不 KeyError、不编造）。"""
    if column not in row.keys():
        return default
    value = row[column]
    return default if value is None else str(value)


def _row_int(row: sqlite3.Row, column: str, default: int = 0) -> int:
    if column not in row.keys():
        return default
    return _int(row[column])


def _row_opt_int(row: sqlite3.Row, column: str) -> int | None:
    if column not in row.keys():
        return None
    value = row[column]
    if value is None:
        return None
    return _int(value)


def _row_opt_text(row: sqlite3.Row, column: str) -> str | None:
    if column not in row.keys():
        return None
    value = row[column]
    return None if value is None else str(value)


def _task_execution_row_by_ref(conn: sqlite3.Connection, task_ref: str) -> sqlite3.Row | None:
    """按内部 id **或** ``task_key`` 解析 Task（与写侧 ``_read_task`` 同一口径）。"""
    ref = str(task_ref or "")
    if not ref:
        return None
    try:
        row = conn.execute("SELECT * FROM flow_tasks WHERE id = ?", (ref,)).fetchone()
        if row is not None:
            return row
        if "task_key" not in guard.table_columns(conn, "flow_tasks"):
            return None
        rows = conn.execute(
            "SELECT * FROM flow_tasks WHERE task_key = ? ORDER BY id LIMIT 2", (ref,)
        ).fetchall()
    except sqlite3.Error:
        return None
    return rows[0] if len(rows) == 1 else None


def _task_execution_visible(
    conn: sqlite3.Connection, task_row: sqlite3.Row, uid: str
) -> tuple[bool, str, str]:
    """与 Task 所属 Issue 的读权限一致（项目成员、``issue:read``）。

    返回 ``(visible, denial_reason, project_id)``；不可见与不存在对调用方同路径。
    """
    issue_id = _row_text(task_row, "issue_id")
    project_id = project_of_story(conn, issue_id) if issue_id else ""
    if not project_id:
        return False, "task_unbound_to_project", ""
    placeholder, roles = _role_placeholders(ACTION_ISSUE_READ)
    row = conn.execute(
        "SELECT 1 FROM project_members WHERE project_id = ? AND uid = ?"
        f" AND revoked_at_ms IS NULL AND role IN ({placeholder}) LIMIT 1",
        (project_id, str(uid or ""), *roles),
    ).fetchone()
    if row is not None:
        return True, "", project_id
    role = role_in_project(conn, str(uid or ""), project_id)
    return False, ("forbidden_role" if role else "forbidden_project"), project_id


def task_execution_access_info(
    conn: sqlite3.Connection, task_ref: str, uid: str
) -> dict[str, Any] | None:
    """任务存在时返回拒绝归因信息（供接口层落拒绝审计）；任务不存在 ⇒ ``None``。"""
    row = _task_execution_row_by_ref(conn, task_ref)
    if row is None:
        return None
    visible, reason, project_id = _task_execution_visible(conn, row, uid)
    return {
        "task_id": _row_text(row, "id"),
        "project_id": project_id,
        "visible": visible,
        "reason": reason,
    }


def _task_execution_claim(
    row: sqlite3.Row, *, now_ms: int, lease_expiry_lazy: bool
) -> dict[str, Any]:
    """claim 行的读面投影。

    🔴 0.6.0 · #408：``effective_state`` / ``lease_expired`` 只在项目
    ``claim_lease_expiry='lazy'`` 时按租约到期投影 ``expired``；``off``（默认）下
    恒等于存储的 ``state``（与写侧 :func:`...claim_lease_expiry.active_claim_where` 同源）。
    """
    state = _row_text(row, "state")
    lease = _row_int(row, "lease_expires_at_ms")
    effective = claim_lease_store.effective_claim_state(
        state, lease, int(now_ms), lazy=bool(lease_expiry_lazy)
    )
    return {
        "claim_id": _row_text(row, "claim_id"),
        "fence": _row_int(row, "fence"),
        "state": state,
        "effective_state": effective,
        "lease_expires_at_ms": lease,
        "lease_expired": effective == "expired",
        "holder_uid": _row_text(row, "uid"),
        "holder_agent_id": _row_text(row, "agent_id"),
        # 0.5.1 · #378：owner 代领时的责任 owner 快照（agent 模式为空串 / 老库缺列 ⇒ 空串）
        "on_behalf_uid": _row_text(row, "on_behalf_uid"),
        "claimed_at_ms": _row_int(row, "created_at_ms"),
        "released_at_ms": _row_opt_int(row, "released_at_ms"),
        "release_reason": _row_text(row, "release_reason"),
    }


def _task_execution_run_outcome(row: sqlite3.Row) -> str:
    outcome = _row_text(row, "outcome", "unknown").strip()
    return outcome or "unknown"


def _task_execution_run(row: sqlite3.Row) -> dict[str, Any]:
    """attempt.runs 的一条 run（含 summary ← ``runs.result_summary``）。"""
    return {
        "run_id": _row_text(row, "run_id"),
        "state": _row_text(row, "state"),
        "outcome": _task_execution_run_outcome(row),
        "summary": _row_text(row, "result_summary"),
        "error_code": _row_text(row, "error_code"),
        "branch": _row_text(row, "branch"),
        "workspace_id": _row_text(row, "workspace_id"),
        "started_at_ms": _row_int(row, "started_at_ms"),
        "heartbeat_at_ms": _row_int(row, "heartbeat_at_ms"),
        "ended_at_ms": _row_opt_int(row, "ended_at_ms"),
    }


def _task_execution_run_failure_ms(row: sqlite3.Row) -> int:
    """run 失败发生时间：ended → stop_confirmed → heartbeat（都是库里的真实时间）。"""
    for column in ("ended_at_ms", "stop_confirmed_at_ms", "heartbeat_at_ms"):
        value = _row_opt_int(row, column)
        if value is not None:
            return value
    return 0


def _task_execution_agent_failure_ms(row: sqlite3.Row) -> int:
    for column in ("ended_at_ms", "last_heartbeat_at_ms", "started_at_ms", "created_at_ms"):
        value = _row_opt_int(row, column)
        if value is not None:
            return value
    return 0


def _task_execution_failure(
    *,
    source: str,
    attempt_no: int | None,
    claim_id: str | None,
    run_id: str | None,
    error_code: str,
    occurred_at_ms: int,
) -> dict[str, Any]:
    return {
        "source": source,
        "attempt_no": attempt_no,
        "claim_id": claim_id,
        "run_id": run_id,
        "error_code": error_code,
        "occurred_at_ms": int(occurred_at_ms),
    }


def _task_execution_pick_failure(candidates: list[dict[str, Any]]) -> dict[str, Any] | None:
    """取时间最新的一条；时间相同按 run → agent_run → lease_expired 固定 tie-break。"""
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda item: (
            int(item["occurred_at_ms"]),
            -_TASK_EXECUTION_FAILURE_ORDER.get(str(item["source"]), 99),
        ),
    )


def _task_execution_run_sort_key(row: sqlite3.Row) -> tuple[int, str]:
    return (_row_int(row, "started_at_ms"), _row_text(row, "run_id"))


def _task_execution_in_clause(task_ids: Iterable[str]) -> tuple[str, tuple[str, ...]]:
    """``IN (?, ?, …)`` 占位与去重后的 id 集合（空集合由调用方挡掉：空 IN 非法）。"""
    ids = tuple(dict.fromkeys(str(task_id) for task_id in task_ids if str(task_id)))
    return ",".join("?" for _ in ids), ids


def _task_execution_claims_by_task(
    conn: sqlite3.Connection, task_ids: Iterable[str]
) -> dict[str, list[sqlite3.Row]]:
    """批量取 claims，按 task 分组（组内 ``fence`` / ``claim_id`` 升序）。

    一条 ``IN`` 查询覆盖整页 Task —— 页面查询次数不随 Task 数增长。组内顺序与
    专用执行读面 ``ORDER BY fence ASC, claim_id ASC`` 同序（``attempt_no`` 与
    「最新 claim」都由这个顺序决定）。
    """
    placeholders, ids = _task_execution_in_clause(task_ids)
    if not ids or not guard.has_table(conn, "task_claims"):
        return {}
    rows = conn.execute(
        f"SELECT * FROM task_claims WHERE task_id IN ({placeholders})"
        " ORDER BY task_id ASC, fence ASC, claim_id ASC",
        ids,
    ).fetchall()
    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(_row_text(row, "task_id"), []).append(row)
    return grouped


def _task_execution_runs_by_task(
    conn: sqlite3.Connection, task_ids: Iterable[str]
) -> dict[str, list[sqlite3.Row]]:
    """批量取 runs（每条 run 的 claim 归属在行里；不按 claim 分组，语义同专用读面）。"""
    placeholders, ids = _task_execution_in_clause(task_ids)
    if not ids or not guard.has_table(conn, "runs"):
        return {}
    rows = conn.execute(
        f"SELECT * FROM runs WHERE task_id IN ({placeholders})", ids
    ).fetchall()
    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(_row_text(row, "task_id"), []).append(row)
    return grouped


def _task_execution_agent_rows_by_task(
    conn: sqlite3.Connection, task_ids: Iterable[str]
) -> dict[str, list[sqlite3.Row]]:
    """批量取 agent_runs：**只按** ``source_task_id`` 关联，按 ``(started_at_ms, run_id)`` 倒序。"""
    placeholders, ids = _task_execution_in_clause(task_ids)
    if not ids:
        return {}
    columns = guard.table_columns(conn, "agent_runs")
    if not columns or "source_task_id" not in columns:
        return {}
    rows = conn.execute(
        f"SELECT * FROM agent_runs WHERE source_task_id IN ({placeholders})", ids
    ).fetchall()
    grouped: dict[str, list[sqlite3.Row]] = {}
    for row in rows:
        grouped.setdefault(_row_text(row, "source_task_id"), []).append(row)
    for items in grouped.values():
        items.sort(
            key=lambda row: (_row_int(row, "started_at_ms", -1), _row_text(row, "run_id")),
            reverse=True,
        )
    return grouped


def _task_execution_components(
    *,
    claims_all: list[sqlite3.Row],
    runs_all: list[sqlite3.Row],
    agent_rows: list[sqlite3.Row],
    now_ms: int,
    lease_expiry_lazy: bool,
) -> dict[str, Any]:
    """单个 Task 的执行投影 —— 专用读面与 Issue 摘要**共用这一套**（避免两套判定漂移）。

    ``claims_all`` 必须按 ``fence`` / ``claim_id`` 升序；``agent_rows`` 必须按
    ``(started_at_ms, run_id)`` 倒序。过期只做投影（``effective_state`` /
    ``lease_expired``）：不写库、不调用 ``_expire_claims``、不发 ``domain_events``。
    ``lease_expiry_lazy``：该 Task 所属项目是否 ``claim_lease_expiry='lazy'``
    （0.6.0 · #408；``off`` ⇒ 不投影 ``expired``，同写侧判据）。
    """
    now = int(now_ms)
    attempt_no_of = {
        _row_text(row, "claim_id"): index + 1 for index, row in enumerate(claims_all)
    }

    # 失败候选：run failed / agent_run failed / 最新 claim lease expired
    run_failures: list[dict[str, Any]] = []
    failures_by_claim: dict[str, list[dict[str, Any]]] = {}
    for row in runs_all:
        if _task_execution_run_outcome(row) != "failed":
            continue
        claim_id = _row_text(row, "claim_id")
        entry = _task_execution_failure(
            source="run",
            attempt_no=attempt_no_of.get(claim_id),
            claim_id=claim_id or None,
            run_id=_row_text(row, "run_id"),
            error_code=_row_text(row, "error_code") or "run_failed",
            occurred_at_ms=_task_execution_run_failure_ms(row),
        )
        run_failures.append(entry)
        failures_by_claim.setdefault(claim_id, []).append(entry)

    agent_failures: list[dict[str, Any]] = []
    for row in agent_rows:
        if _row_text(row, "status") != "failed":
            continue
        agent_failures.append(
            _task_execution_failure(
                source="agent_run",
                attempt_no=None,
                claim_id=None,
                run_id=_row_text(row, "run_id"),
                error_code=_row_text(row, "error_code") or "agent_run_failed",
                occurred_at_ms=_task_execution_agent_failure_ms(row),
            )
        )

    latest_claim = (
        _task_execution_claim(
            claims_all[-1], now_ms=now, lease_expiry_lazy=lease_expiry_lazy
        )
        if claims_all
        else None
    )
    lease_failure: dict[str, Any] | None = None
    if latest_claim is not None and latest_claim["effective_state"] == "expired":
        latest_claim_id = latest_claim["claim_id"]
        lease_failure = _task_execution_failure(
            source="lease_expired",
            attempt_no=attempt_no_of.get(latest_claim_id),
            claim_id=latest_claim_id,
            run_id=None,
            error_code="lease_expired",
            occurred_at_ms=latest_claim["lease_expires_at_ms"],
        )

    current_run: dict[str, Any] | None = None
    active_runs = [
        row
        for row in runs_all
        if _row_text(row, "state") in _TASK_EXECUTION_NONTERMINAL_RUN_STATES
    ]
    if active_runs:
        latest_run = max(active_runs, key=_task_execution_run_sort_key)
        heartbeat = _row_int(latest_run, "heartbeat_at_ms")
        current_run = {
            "run_id": _row_text(latest_run, "run_id"),
            "claim_id": _row_text(latest_run, "claim_id"),
            "branch": _row_text(latest_run, "branch"),
            "workspace_id": _row_text(latest_run, "workspace_id"),
            "state": _row_text(latest_run, "state"),
            "outcome": _task_execution_run_outcome(latest_run),
            "heartbeat_at_ms": heartbeat,
            "heartbeat_age_ms": max(0, now - heartbeat),
        }

    all_failures = list(run_failures) + agent_failures
    if lease_failure is not None:
        all_failures.append(lease_failure)

    return {
        "attempt_no_of": attempt_no_of,
        "attempt_count": len(claims_all),
        "latest_claim": latest_claim,
        "current_run": current_run,
        "failures_by_claim": failures_by_claim,
        "last_failure": _task_execution_pick_failure(all_failures),
    }


def _empty_task_execution_summary() -> dict[str, Any]:
    return {"claim": None, "current_run": None, "attempt_count": 0, "last_failure": None}


def _task_execution_summary(components: dict[str, Any]) -> dict[str, Any]:
    """Issue 详情的轻量执行摘要（只这四个字段；完整 attempts 走专用执行读面）。"""
    return {
        "claim": components["latest_claim"],
        "current_run": components["current_run"],
        "attempt_count": components["attempt_count"],
        "last_failure": components["last_failure"],
    }


def _task_execution_summaries(
    conn: sqlite3.Connection,
    task_ids: Iterable[str],
    *,
    now_ms: int | None = None,
    lease_expiry_lazy: bool | None = None,
) -> dict[str, dict[str, Any]]:
    """Issue 详情每个 Task 的 ``execution`` 摘要（0.5.0 · #315C，**整页批量读**）。

    三类行各一条 ``IN`` 查询（claims / runs / agent_runs），再用与
    :func:`get_task_execution` 同一个 :func:`_task_execution_components` 投影 ——
    页面查询次数不随 Task 数增长，且字段语义与专用读面同源。
    ``now_ms`` 一次请求只取一次（不传时取一次 ``guard.now_ms()``），同页所有 Task
    的过期投影与 ``heartbeat_age_ms`` 用同一个 now。老库缺表 / 缺列 ⇒
    空 ``claim`` / ``0`` / ``null``（不 500）。

    ``lease_expiry_lazy``（0.6.0 · #408）：调用方已知项目模式就直接传（Issue 详情
    传项目级判定，0 额外查询）；不传时用一条 ``IN`` 查询批量判（
    :func:`...claim_lease_expiry.lazy_task_ids`），不制造 N+1。
    """
    ids = list(dict.fromkeys(str(task_id) for task_id in task_ids if str(task_id)))
    now = int(now_ms if now_ms is not None else guard.now_ms())
    if lease_expiry_lazy is None:
        lazy_ids = claim_lease_store.lazy_task_ids(conn, ids)
    else:
        lazy_ids = set(ids) if bool(lease_expiry_lazy) else set()
    claims_by_task = _task_execution_claims_by_task(conn, ids)
    runs_by_task = _task_execution_runs_by_task(conn, ids)
    agents_by_task = _task_execution_agent_rows_by_task(conn, ids)
    return {
        task_id: _task_execution_summary(
            _task_execution_components(
                claims_all=claims_by_task.get(task_id, []),
                runs_all=runs_by_task.get(task_id, []),
                agent_rows=agents_by_task.get(task_id, []),
                now_ms=now,
                lease_expiry_lazy=task_id in lazy_ids,
            )
        )
        for task_id in ids
    }


def get_task_execution(
    conn: sqlite3.Connection,
    task_ref: str,
    uid: str,
    *,
    limit: int = 20,
    before_fence: int | None = None,
    now_ms: int | None = None,
) -> dict[str, Any] | None:
    """``GET /v1/tasks/{taskId}/execution`` —— Task 执行读面（只读）。

    权限与 Task 所属 Issue 的读权限一致；不可见与不存在同返回 ``None``。
    过期只做投影（``effective_state`` / ``lease_expired``），不写库、不发事件。
    老库缺表 / 缺列降级：缺表给空数组 / ``null``，缺 ``runs`` 终态三列按
    ``unknown`` / 空串处理（不 500）。
    """
    task_row = _task_execution_row_by_ref(conn, task_ref)
    if task_row is None:
        return None
    visible, _reason, _project_id = _task_execution_visible(conn, task_row, uid)
    if not visible:
        return None
    now = int(now_ms if now_ms is not None else guard.now_ms())
    task_id = _row_text(task_row, "id")

    # ① claims：attempt_count = 全部行数；attempt_no = 按 fence 升序的绝对序号
    claims_all = _task_execution_claims_by_task(conn, (task_id,)).get(task_id, [])
    attempt_no_of = {
        _row_text(row, "claim_id"): index + 1 for index, row in enumerate(claims_all)
    }
    attempt_count = len(claims_all)

    page_rows: list[sqlite3.Row] = []
    next_before_fence: int | None = None
    if guard.has_table(conn, "task_claims"):
        sql = "SELECT * FROM task_claims WHERE task_id = ?"
        params: list[Any] = [task_id]
        if before_fence is not None:
            sql += " AND fence < ?"
            params.append(int(before_fence))
        sql += " ORDER BY fence DESC, claim_id DESC LIMIT ?"
        params.append(int(limit) + 1)
        rows = conn.execute(sql, tuple(params)).fetchall()
        page_rows = list(rows[: int(limit)])
        if len(rows) > int(limit) and page_rows:
            next_before_fence = _row_int(page_rows[-1], "fence")

    # ② runs（按 task_id 全量取，供 current_run / last_failure / 各 attempt 分组）
    runs_all = _task_execution_runs_by_task(conn, (task_id,)).get(task_id, [])
    runs_by_claim: dict[str, list[sqlite3.Row]] = {}
    for row in runs_all:
        runs_by_claim.setdefault(_row_text(row, "claim_id"), []).append(row)

    # ③ agent_runs：只按 source_task_id 关联，脱敏投影
    agent_rows = _task_execution_agent_rows_by_task(conn, (task_id,)).get(task_id, [])

    # ④ 失败候选 / 当前执行 / 最新 claim：与 Issue 详情的 execution 摘要共用投影
    lease_expiry_lazy = (
        claim_lease_store.project_lease_expires_implicitly(conn, _project_id)
        if _project_id
        else claim_lease_store.task_lease_expires_implicitly(conn, task_id)
    )
    components = _task_execution_components(
        claims_all=claims_all,
        runs_all=runs_all,
        agent_rows=agent_rows,
        now_ms=now,
        lease_expiry_lazy=lease_expiry_lazy,
    )
    failures_by_claim = components["failures_by_claim"]

    attempts: list[dict[str, Any]] = []
    for row in page_rows:
        claim_projection = _task_execution_claim(
            row, now_ms=now, lease_expiry_lazy=lease_expiry_lazy
        )
        claim_id = claim_projection["claim_id"]
        claim_runs = sorted(
            runs_by_claim.get(claim_id, []),
            key=_task_execution_run_sort_key,
            reverse=True,
        )
        candidates = list(failures_by_claim.get(claim_id, []))
        if claim_projection["effective_state"] == "expired":
            candidates.append(
                _task_execution_failure(
                    source="lease_expired",
                    attempt_no=attempt_no_of.get(claim_id),
                    claim_id=claim_id,
                    run_id=None,
                    error_code="lease_expired",
                    occurred_at_ms=claim_projection["lease_expires_at_ms"],
                )
            )
        attempts.append(
            {
                "attempt_no": attempt_no_of.get(claim_id),
                "claim": claim_projection,
                "runs": [_task_execution_run(item) for item in claim_runs],
                "failure": _task_execution_pick_failure(candidates),
            }
        )

    return {
        "task_id": task_id,
        "issue_id": _row_text(task_row, "issue_id"),
        "task_key": _row_text(task_row, "task_key"),
        "status": _row_text(task_row, "status"),
        "assignee": _row_text(task_row, "assignee"),
        # 0.6.0 · #407 M2：Task 角色（老库缺列 ⇒ 空串由前端按 handler 理解；本库恒有值）
        "role_key": _row_text(task_row, "role_key") or "handler",
        "now_ms": now,
        "attempt_count": attempt_count,
        "claim": components["latest_claim"],
        "current_run": components["current_run"],
        "last_failure": components["last_failure"],
        "attempts": attempts,
        "next_before_fence": next_before_fence,
        "agent_runs": [
            {
                "run_id": _row_text(row, "run_id"),
                "status": _row_text(row, "status"),
                "role": _row_text(row, "role"),
                "branch_id": _row_opt_text(row, "branch_id"),
                "error_code": _row_text(row, "error_code"),
                "started_at_ms": _row_opt_int(row, "started_at_ms"),
                "ended_at_ms": _row_opt_int(row, "ended_at_ms"),
            }
            for row in agent_rows
        ],
    }

__all__ = [
    "ACTION_PROJECT_READ",
    "ACTION_STORY_READ",
    "ACTION_ISSUE_READ",
    "ACTION_AUDIT_READ",
    "authorized_project_ids",
    "decode_keyset",
    "get_agent_branch",
    "get_agent_branch_audit",
    "get_agent_branch_tree",
    "get_agent_run",
    "get_agent_run_tree",
    "list_agent_branches",
    "list_agent_runs",
    "get_issue",
    "get_story_flow",
    "get_task_execution",
    "task_execution_access_info",
    "list_projects",
    "list_issues",
    "operation_result",
    "project_of_story",
    "project_events",
    "list_subscriptions",
    "get_subscription",
    "role_in_project",
    "roles_at_least",
    "story_events",
    "issue_exists",
    "issue_field_context",
]


# ── 兼容别名（deprecated，下个大版本删）────────────────────────────────
get_story = get_issue
list_stories = list_issues
story_exists = issue_exists
_issue_row = _issue_row


def issue_field_context(
    conn: sqlite3.Connection, ident: str, uid: str, *, action: str = ACTION_ISSUE_READ
) -> tuple[str, str] | None:
    """自定义字段值读面的轻量可见性判定：返回 ``(issue_id, project_id)`` 或 ``None``。

    与 :func:`get_issue` 同一道门（项目成员 ``issue:read``）；Issue 不存在 / 不可见 /
    无项目归属一律 ``None``（调用方按 404 ``story_not_found`` 拒，不泄露存在性）。
    """
    placeholder, roles = _role_placeholders(action)
    row = conn.execute(
        "SELECT s.id AS id, s.project_id AS project_id FROM issues s"
        " WHERE (s.id = ? OR s.issue_key = ?)"
        "   AND EXISTS (SELECT 1 FROM project_members pm"
        "               WHERE pm.project_id = s.project_id AND pm.uid = ?"
        f"                 AND pm.revoked_at_ms IS NULL AND pm.role IN ({placeholder}))"
        " LIMIT 1",
        (str(ident or ""), str(ident or "").strip().upper(), str(uid or ""), *roles),
    ).fetchone()
    if row is None:
        return None
    return str(row["id"] or ""), str(row["project_id"] or "")
