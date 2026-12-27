"""0.7.0 · #432 M4 · 事件自动化读侧盘点（doctor **F6** 的唯一真源）与 runner 配置体检。

真源：``docs/design/event-automation.md`` §10（失败处理与防护）/ §11（可观测）/
§13（M4 运维与可观测）。

为什么单列这个模块
------------------

写侧校验（``automation_rules.validate_rule_input``）拦不住「写进去之后才坏的东西」：
手工改库 / 半截事务 / 0.6 目录被删后留下的悬空引用 / 规则 JSON 损坏 / 未知动作、
未知 trigger；以及**运行面**的不可见故障：runner 从未启动、游标落后、租约过期残留、
连续失败自动停用、限流、``deployment.automation`` 写错（例如 ``mode`` 拼成
``standalone`` 以外的值 ⇒ 网关悄悄按 embedded 跑）。

``automation_inventory(path, config=...)`` 只读地把这些逐项点名，供 ``scripts/install.sh
doctor``（F6）与 ``shepherd automation status`` 共用 —— **只报告，不改库、不修配置**。
判据口径与 runner 读侧一致（fail-closed）：

- 缺表（067 未迁移）⇒ ``absent``（未启用自动化能力，无规则可查 = OK）；
- 规则 JSON 损坏 / 未知动作 / 无效 trigger / 无效 condition / 无效 actions：
  该规则在 runner 里会被跳过 ⇒ 逐条点名（``rule <id>: ...``）；
- 0.6 引用悬空（状态 / 角色 / 版本 / 成员 / 自定义字段）⇒ 逐条点名（运行时动作会 fail-closed）；
  自定义字段按 **0.7.1 · #260 M4** 口径查全局 ``field_defs`` + 本项目字段选择 + 实体类型
  （``issue.custom_fields.*`` / ``task.custom_fields.*`` 按前缀，动作 ``field_key`` 按触发
  事件资源类型）：未选择 / 已归档 / ``applies_to`` 错配逐条点名；
- 自动停用（``disabled_reason=too_many_failures``）⇒ 点名；
- 限流（最近 60s 内的 ``automation_rate_limited`` run）⇒ 点名；
- runner 游标落后（``max(domain_events.id) - last_event_id``）/ 最近 tick 过旧 /
  ``last_error`` 非空 ⇒ 点名；tick 过旧阈值 = ``max(60s, 2 × poll_interval)``
  （见 :func:`tick_stale_ms`：大间隔配置不被误报）；
- 读侧失败（``automation_runs`` / ``automation_runner_state`` / ``automation_runner_lease``
  / ``domain_events`` 查询异常）⇒ 向 ``problems`` 追加 ``runs: <exc>`` /
  ``runner state: <exc>`` / ``runner lease: <exc>`` / ``events: <exc>``，**不吞成「无数据」**；
- 租约过期残留（``expires_at_ms <= now``）⇒ 点名（上一个 runner 没正常释放）；
- ``deployment.automation`` 配置问题（类型 / 取值 / 未知键 / standalone 但没人持租约）
  ⇒ 点名。

``state`` 取值：``absent``（库 / 表不存在）、``ok``、``warn``（有 ``problems``）、
``unavailable``（只读连接打不开 / 读取异常）。
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Mapping
from typing import Any

from shepherd.flow import _sqlite_guard as guard
from shepherd.flow import automation_actions as action_model
from shepherd.flow import automation_condition as condition_model
from shepherd.flow import automation_errors as auto_errors
from shepherd.flow import automation_refs as refs_model
from shepherd.flow import automation_rules as rule_model
from shepherd.flow import automation_runner as runner_model
from shepherd.flow import field_selection, workflow_config

TABLE_RULES = rule_model.TABLE_RULES
TABLE_RUNS = rule_model.TABLE_RUNS
TABLE_RUNNER_STATE = rule_model.TABLE_RUNNER_STATE
TABLE_RUNNER_LEASE = rule_model.TABLE_RUNNER_LEASE
REQUIRED_TABLES: tuple[str, ...] = (
    TABLE_RULES,
    TABLE_RUNS,
    TABLE_RUNNER_STATE,
    TABLE_RUNNER_LEASE,
)

#: ``deployment.automation`` 允许的键（与 ``config_schema`` 同一份语义）。
CONFIG_KEYS: tuple[str, ...] = ("enabled", "mode", "poll_interval", "batch_size")
#: runner 宿主取值（``mode: off`` 不是合法值；关掉 automation 用 ``enabled: false``）。
VALID_MODES: tuple[str, ...] = ("embedded", "standalone")
#: 轮询间隔下限（与 ``config_schema`` 的 ``min=0.2`` 同源）。
POLL_INTERVAL_MIN = 0.2
#: 游标 / 最近 tick 的「过旧」阈值下限（毫秒）：超过它且仍有启用规则 ⇒ 没有 runner 在跑。
#: ``poll_interval`` 大于 30s 时按 2 个轮询周期放宽（见 :func:`tick_stale_ms`）——
#: 否则合法的大间隔配置（schema 只设 min=0.2、无 max）会被持续误报成「没有 runner」。
TICK_STALE_MS = 60_000
#: ``last_error`` 在问题行里的最大长度（避免 doctor 一行刷屏）。
LAST_ERROR_MAX = 200
#: 限流窗口（与 ``automation_runner.RATE_WINDOW_MS`` 同源）。
RATE_WINDOW_MS = runner_model.RATE_WINDOW_MS


def tick_stale_ms(poll_interval: Any) -> int:
    """最近 tick / 游标的「过旧」阈值（毫秒）。

    下限 :data:`TICK_STALE_MS`（60s，默认 ``poll_interval=2`` ⇒ 2 个周期远小于下限），
    大间隔配置按 ``2 × poll_interval`` 放宽（``poll_interval > 30s`` 起生效）：
    合法配置下健康 runner 的一次 tick 间隔本来就只有 ``poll_interval`` 秒，阈值不变
    就会持续误报「no runner is ticking」。
    """
    try:
        interval = float(poll_interval)
    except (TypeError, ValueError):
        interval = runner_model.DEFAULT_POLL_INTERVAL
    if interval <= 0:
        interval = runner_model.DEFAULT_POLL_INTERVAL
    return max(TICK_STALE_MS, int(interval * 2000))


def _readonly_connect(path: str) -> sqlite3.Connection:
    """**只读**连接：无 ``-wal`` ⇒ ``immutable=1``（零足迹）；有 ⇒ ``mode=ro``。"""
    uri = f"file:{path}?mode=ro"
    if not os.path.exists(f"{path}-wal"):
        uri += "&immutable=1"
    conn = sqlite3.connect(uri, uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=2000")
    return conn


def _iso(now_ms: int) -> str:
    """毫秒时间戳 ⇒ ISO 文本（可观测；与 runner 的 ``_iso`` 同口径）。"""
    from datetime import datetime, timezone

    return (
        datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)
        .astimezone()
        .isoformat(timespec="seconds")
    )


# ══════════════════════════════════════════════════════════════════════════
# runner 配置体检（deployment.automation.*）
# ══════════════════════════════════════════════════════════════════════════


def automation_config_view(config: Mapping[str, Any] | None) -> dict[str, Any]:
    """读 ``deployment.automation``，返回生效值与**配置问题清单**（只读，不抛异常）。

    Returns:
        ``{"present", "enabled", "mode", "poll_interval", "batch_size", "issues"}``
        —— ``issues`` 每项 ``{"code", "message"}``。``config`` 为 ``None`` / 空 ⇒ 不给
        结论（``present=False``，``issues=[]``）—— 不知道就不猜。
    """
    view: dict[str, Any] = {
        "present": False,
        "enabled": True,
        "mode": "embedded",
        "poll_interval": runner_model.DEFAULT_POLL_INTERVAL,
        "batch_size": runner_model.DEFAULT_BATCH_SIZE,
        "issues": [],
    }
    if not isinstance(config, Mapping) or not config:
        return view
    deployment = config.get("deployment")
    if deployment is None:
        return view
    if not isinstance(deployment, Mapping):
        view["present"] = True
        view["issues"].append(
            {"code": "deployment_not_object", "message": "deployment 不是对象"}
        )
        return view
    if "automation" not in deployment:
        return view
    view["present"] = True
    block = deployment.get("automation")
    issues: list[dict[str, str]] = view["issues"]
    if not isinstance(block, Mapping):
        issues.append(
            {
                "code": "automation_block_not_object",
                "message": f"deployment.automation 不是对象（{type(block).__name__}）",
            }
        )
        return view

    unknown = sorted(set(block) - set(CONFIG_KEYS))
    if unknown:
        issues.append(
            {
                "code": "unknown_key",
                "message": "deployment.automation 出现未知键：" + ", ".join(unknown),
            }
        )

    enabled = block.get("enabled", True)
    if not isinstance(enabled, bool):
        issues.append(
            {
                "code": "invalid_enabled",
                "message": f"deployment.automation.enabled 必须是布尔值（得到 {enabled!r}）",
            }
        )
        enabled = True
    view["enabled"] = enabled

    mode = block.get("mode", "embedded")
    if not isinstance(mode, str) or mode not in VALID_MODES:
        issues.append(
            {
                "code": "invalid_mode",
                "message": (
                    f"deployment.automation.mode={mode!r} 非法（只允许 "
                    + " / ".join(VALID_MODES)
                    + "；关闭自动化用 enabled=false）—— 运行期按 embedded 处理"
                ),
            }
        )
        mode = "embedded"
    view["mode"] = mode

    poll_raw = block.get("poll_interval", runner_model.DEFAULT_POLL_INTERVAL)
    poll_ok = (
        isinstance(poll_raw, (int, float))
        and not isinstance(poll_raw, bool)
        and poll_raw >= POLL_INTERVAL_MIN
    )
    if not poll_ok:
        issues.append(
            {
                "code": "invalid_poll_interval",
                "message": (
                    f"deployment.automation.poll_interval={poll_raw!r} 非法"
                    f"（必须是 >= {POLL_INTERVAL_MIN} 的数字）"
                    " —— 运行期起点线程会被静默跳过（embedded 不跑）"
                ),
            }
        )
    else:
        view["poll_interval"] = float(poll_raw)

    batch_raw = block.get("batch_size", runner_model.DEFAULT_BATCH_SIZE)
    batch_ok = isinstance(batch_raw, int) and not isinstance(batch_raw, bool) and batch_raw >= 1
    if not batch_ok:
        issues.append(
            {
                "code": "invalid_batch_size",
                "message": (
                    f"deployment.automation.batch_size={batch_raw!r} 非法（必须是 >= 1 的整数）"
                    " —— 运行期起点线程会被静默跳过（embedded 不跑）"
                ),
            }
        )
    else:
        view["batch_size"] = int(batch_raw)
    return view


# ══════════════════════════════════════════════════════════════════════════
# 规则级读侧盘点（JSON 损坏 / 形状 / 0.6 引用）
# ══════════════════════════════════════════════════════════════════════════


def _parse_json_component(raw: Any, *, kind: type, name: str) -> tuple[Any, str]:
    """严格解析规则 JSON 列；失败 ⇒ ``(None, "corrupt <name> (...)")``。"""
    if not isinstance(raw, str) or not raw.strip():
        return None, f"corrupt {name} (empty)"
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None, f"corrupt {name} (invalid JSON)"
    if not isinstance(value, kind):
        want = "object" if kind is dict else "array"
        return None, f"corrupt {name} (expected {want})"
    return value, ""


def _member_rank(role: str) -> int:
    from shepherd.flow.authz import ROLE_ORDER

    return int(ROLE_ORDER.get(str(role or "").strip().lower(), 0))


def _custom_field_problem_text(reason: str, entity_type: str) -> str:
    """F6 的不可用原因措辞（与 ``field_selection`` 稳定原因串一一对应）。"""
    where = entity_type or "issue/task"
    if reason == field_selection.REASON_FIELD_ARCHIVED:
        return f"field archived (applies_to {where})"
    if reason == field_selection.REASON_APPLIES_TO_MISMATCH:
        return f"applies_to does not cover {where}"
    if reason == field_selection.REASON_NOT_SELECTED:
        return f"not selected in this project ({where})"
    return f"not enabled in this project ({where})"


def _check_rule_references(
    conn: sqlite3.Connection,
    *,
    rule_id: str,
    project_id: str,
    trigger: Any = None,
    condition: Any,
    actions: list[dict[str, Any]],
    problems: list[str],
) -> None:
    """逐项核对规则对 0.6 目录 / 项目资源的引用（悬空即点名，只报告不修）。"""
    checker = refs_model.ProjectReferenceChecker(conn, project_id)
    for status_key in refs_model.referenced_status_keys(condition, actions):
        try:
            exists = workflow_config.status_exists(conn, status_key) is not None
        except sqlite3.Error:
            exists = False
        if not exists:
            problems.append(
                f"rule {rule_id}: dangling status {status_key!r} (not in workflow_statuses or deleted)"
            )
    for role_key in refs_model.referenced_role_keys(condition, actions):
        try:
            exists = workflow_config.role_exists(conn, role_key)
        except sqlite3.Error:
            exists = False
        if not exists:
            problems.append(
                f"rule {rule_id}: dangling role {role_key!r} (not in workflow_roles or deleted)"
            )
    # F6 · 自定义字段（0.7.1 · #260 M4）：全局 ``field_defs`` + 本项目选择 + 实体类型。
    # 条件双前缀（``issue.`` / ``task.custom_fields.<key>``）按前缀推导落点；动作
    # ``field_key``（``set_custom_field``）按触发事件的资源类型推导落点。
    # 未选 / 归档 / applies_to 错配逐条点名；读失败 fail-closed（reason=unknown）。
    action_entity = refs_model.action_entity_type(trigger)
    for ref in refs_model.referenced_custom_field_refs(condition, actions):
        entity_type = ref["entity_type"] or action_entity
        reason = checker.custom_field_reference_reason(project_id, ref["field_key"], entity_type)
        if not reason:
            continue
        surface = "condition" if ref["surface"] == "condition" else "action"
        where = f" ({ref['path']})" if ref["path"] else ""
        problems.append(
            f"rule {rule_id}: dangling custom field {ref['field_key']!r} "
            f"[{surface}{where}] — {_custom_field_problem_text(reason, entity_type)}"
        )
    for index, action in enumerate(actions):
        if not isinstance(action, Mapping):
            continue
        action_type = action.get("type")
        field = f"actions[{index}]"
        if action_type == action_model.ACTION_SET_TARGET_VERSION:
            version_id = str(action.get("version_id") or "")
            state = checker.version_state(version_id)
            if not state:
                problems.append(
                    f"rule {rule_id}: dangling version {version_id!r} ({field}.version_id not in this project)"
                )
            elif state == refs_model.VERSION_STATE_ARCHIVED:
                problems.append(
                    f"rule {rule_id}: archived version {version_id!r} ({field}.version_id is archived)"
                )
        elif action_type in (
            action_model.ACTION_ASSIGN,
            action_model.ACTION_APPEND_TASK,
            action_model.ACTION_NOTIFY,
        ):
            uids: list[str] = []
            if action_type == action_model.ACTION_NOTIFY:
                recipients = action.get("recipient_uids")
                if isinstance(recipients, (list, tuple)):
                    uids.extend(str(uid) for uid in recipients)
            else:
                uid = str(action.get("assignee_uid") or "").strip()
                if uid:
                    uids.append(uid)
            for uid in uids:
                role = checker.member_role(uid)
                if not role:
                    problems.append(
                        f"rule {rule_id}: member {uid!r} is not an active project member ({field})"
                    )
                elif _member_rank(role) < _member_rank("developer"):
                    problems.append(
                        f"rule {rule_id}: member {uid!r} has project role {role!r} "
                        f"(below developer) ({field})"
                    )


def _inspect_rules(
    conn: sqlite3.Connection,
    *,
    counts: dict[str, Any],
    problems: list[str],
) -> int:
    """盘点未软删规则；返回**启用规则**数（供游标 / tick 判据用）。"""
    try:
        rows = conn.execute(
            f"SELECT id, project_id, name, enabled, rule_revision, trigger_json,"
            f" condition_json, actions_json, disabled_reason, consecutive_failures"
            f" FROM {TABLE_RULES} WHERE deleted_at_ms IS NULL"
            f" ORDER BY created_at_ms ASC, id ASC"
        ).fetchall()
    except sqlite3.Error as exc:
        problems.append(f"rules: {exc}")
        return 0

    enabled_count = 0
    for row in rows:
        rule_id = str(row["id"] or "")
        enabled = bool(int(row["enabled"] or 0))
        counts["rules"] += 1
        if enabled:
            counts["enabled_rules"] += 1
            enabled_count += 1
        else:
            counts["disabled_rules"] += 1
        if not enabled and str(row["disabled_reason"] or "") == (
            rule_model.DISABLED_REASON_TOO_MANY_FAILURES
        ):
            counts["auto_disabled_rules"] += 1
            problems.append(
                f"rule {rule_id}: auto-disabled after "
                f"{int(row['consecutive_failures'] or 0)} consecutive failures "
                f"(disabled_reason={rule_model.DISABLED_REASON_TOO_MANY_FAILURES})"
            )

        trigger, trig_err = _parse_json_component(row["trigger_json"], kind=dict, name="trigger_json")
        condition, cond_err = _parse_json_component(
            row["condition_json"], kind=dict, name="condition_json"
        )
        actions, act_err = _parse_json_component(row["actions_json"], kind=list, name="actions_json")

        corrupt = [err for err in (trig_err, cond_err, act_err) if err]
        if corrupt:
            counts["rules_invalid"] += 1
            for err in corrupt:
                problems.append(f"rule {rule_id}: {err}")
            continue  # 损坏规则：其余形状检查无意义（runner 侧同样跳过）

        invalid = ""
        if trigger is not None:
            try:
                rule_model.validate_trigger(trigger)
            except auto_errors.AutomationRuleError as exc:
                invalid = f"invalid trigger ({exc.reason})"
        if not invalid and condition is not None:
            try:
                condition_model.validate_condition(condition)
            except auto_errors.AutomationRuleError as exc:
                invalid = f"invalid condition ({exc.reason})"
        if not invalid and actions is not None:
            try:
                action_model.validate_actions(actions)
            except auto_errors.AutomationRuleError as exc:
                where = f" at {exc.field}" if exc.field else ""
                invalid = f"invalid actions ({exc.reason}{where})"
        if invalid:
            counts["rules_invalid"] += 1
            problems.append(f"rule {rule_id}: {invalid}")
            continue

        _check_rule_references(
            conn,
            rule_id=rule_id,
            project_id=str(row["project_id"] or ""),
            trigger=trigger,
            condition=condition,
            actions=list(actions or []),
            problems=problems,
        )
    return enabled_count


# ══════════════════════════════════════════════════════════════════════════
# runner / 租约 / 限流 读侧盘点
# ══════════════════════════════════════════════════════════════════════════


def _max_event_id(conn: sqlite3.Connection, *, problems: list[str]) -> int:
    if not guard.has_table(conn, "domain_events"):
        return 0
    try:
        row = conn.execute("SELECT COALESCE(MAX(id), 0) FROM domain_events").fetchone()
    except sqlite3.Error as exc:
        # 读失败不静默成「0 条事件」——否则游标落后（lag）会被算成 0 而漏报。
        problems.append(f"events: {exc}")
        return 0
    return int(row[0] or 0) if row is not None else 0


def _inspect_runner(
    conn: sqlite3.Connection,
    *,
    now_ms: int,
    enabled_rules: int,
    poll_interval: Any,
    counts: dict[str, Any],
    report: dict[str, Any],
    problems: list[str],
) -> bool:
    """读 runner 游标 / 租约 / 限流；返回「租约当前是否有持有者」。

    读失败（表损坏 / 查询出错）**不吞成「无数据」**：向 ``problems`` 追加
    ``runner state: <exc>`` / ``runner lease: <exc>``（保持返回结构，不抛异常），
    由调用方统一置 ``state=warn``。
    """
    state = report["runner"]
    stale_ms = tick_stale_ms(poll_interval)
    state["tick_stale_ms"] = stale_ms
    try:
        row = conn.execute(
            f"SELECT last_event_id, last_tick_at_ms, last_error, updated_at_ms"
            f" FROM {TABLE_RUNNER_STATE} WHERE runner_name = ?",
            (rule_model.RUNNER_NAME,),
        ).fetchone()
    except sqlite3.Error as exc:
        problems.append(f"runner state: {exc}")
        row = None
    max_event_id = _max_event_id(conn, problems=problems)
    state["max_event_id"] = max_event_id
    if row is not None:
        state["initialized"] = True
        state["last_event_id"] = int(row["last_event_id"] or 0)
        state["last_tick_at_ms"] = int(row["last_tick_at_ms"] or 0)
        state["last_error"] = str(row["last_error"] or "")
    lag = max(0, max_event_id - int(state["last_event_id"] or 0))
    state["cursor_lag"] = lag
    counts["cursor_lag"] = lag

    lease = report["lease"]
    lease_ok = False
    try:
        lrow = conn.execute(
            f"SELECT owner, expires_at_ms, acquired_at_ms, renewed_at_ms"
            f" FROM {TABLE_RUNNER_LEASE} WHERE lease_name = ?",
            (rule_model.RUNNER_LEASE_NAME,),
        ).fetchone()
    except sqlite3.Error as exc:
        problems.append(f"runner lease: {exc}")
        lrow = None
    if lrow is not None:
        expires = int(lrow["expires_at_ms"] or 0)
        lease["owner"] = str(lrow["owner"] or "")
        lease["expires_at_ms"] = expires
        lease["renewed_at_ms"] = int(lrow["renewed_at_ms"] or 0)
        lease["expired"] = expires <= now_ms
        lease["held"] = not lease["expired"]
        lease_ok = bool(lease["held"])
        if lease["expired"]:
            problems.append(
                f"runner lease expired at {_iso(expires)} (owner={lease['owner'] or '-'})"
                " — the previous runner stopped without releasing it"
            )

    if enabled_rules <= 0:
        return lease_ok

    if not state["initialized"]:
        problems.append(
            "runner cursor not initialized — no automation_runner_state row;"
            " no runner has consumed events yet"
        )
        return lease_ok
    if state["last_error"]:
        problems.append(
            "runner last_error: " + str(state["last_error"])[:LAST_ERROR_MAX]
        )
    if lag > 0:
        problems.append(
            f"runner cursor lag: {lag} event(s) behind "
            f"(last_event_id={state['last_event_id']}, max domain_events.id={max_event_id})"
        )
    last_tick = int(state["last_tick_at_ms"] or 0)
    if last_tick <= 0:
        problems.append("runner has never ticked (last_tick_at_ms=0)")
    elif now_ms - last_tick > stale_ms:
        age_s = int((now_ms - last_tick) / 1000)
        problems.append(
            f"runner last tick {_iso(last_tick)} is {age_s}s old (> {stale_ms // 1000}s)"
            " — no runner is ticking"
        )
    return lease_ok


def _inspect_runs(
    conn: sqlite3.Connection, *, now_ms: int, counts: dict[str, Any], problems: list[str]
) -> None:
    """限流窗口 / 成败计数（只报告不修）。

    两处 ``except sqlite3.Error`` 都向 ``problems`` 追加 ``runs: <exc>``：读失败
    （表损坏 / 查询出错）不得吞成「无数据」——否则 ``automation_runs`` 坏了 doctor
    仍然 ``ok``。
    """
    try:
        rows = conn.execute(
            f"SELECT status, COUNT(*) AS n FROM {TABLE_RUNS} GROUP BY status"
        ).fetchall()
    except sqlite3.Error as exc:
        problems.append(f"runs: {exc}")
        rows = []
    for row in rows:
        status = str(row["status"] or "")
        if status == rule_model.RUN_STATUS_SUCCEEDED:
            counts["runs_succeeded"] = int(row["n"] or 0)
        elif status == rule_model.RUN_STATUS_FAILED:
            counts["runs_failed"] = int(row["n"] or 0)
    try:
        rrow = conn.execute(
            f"SELECT COUNT(*) AS n FROM {TABLE_RUNS} WHERE error_code = ?"
            " AND started_at_ms > ?",
            (auto_errors.CODE_AUTOMATION_RATE_LIMITED, int(now_ms) - RATE_WINDOW_MS),
        ).fetchone()
    except sqlite3.Error as exc:
        problems.append(f"runs: {exc}")
        rrow = None
    limited = int(rrow["n"] or 0) if rrow is not None else 0
    counts["rate_limited_recent"] = limited
    if limited > 0:
        problems.append(
            f"rate limited: {limited} run(s) in the last {RATE_WINDOW_MS // 1000}s "
            f"(error_code={auto_errors.CODE_AUTOMATION_RATE_LIMITED})"
        )


# ══════════════════════════════════════════════════════════════════════════
# 公开入口
# ══════════════════════════════════════════════════════════════════════════


def automation_inventory(
    path: str,
    *,
    now_ms: int | None = None,
    config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """只读盘点 ``flow.db`` 的事件自动化（doctor **F6** / ``automation status`` 真源）。

    Returns:
        ``{"state", "problems", "counts", "runner", "lease", "config", "checked_at_ms"}``
        —— ``state`` ∈ ``absent`` / ``ok`` / ``warn`` / ``unavailable``。
        ``checked_at_ms`` 是本函数据以判断「tick 是否过旧 / 租约是否过期」的同一个
        ``now``（文档 §13 写进返回契约，调用方不必另加时钟）。只读连接，零足迹。
    """
    now = int(now_ms if now_ms is not None else guard.now_ms())
    view = automation_config_view(config)
    stale_ms = tick_stale_ms(view["poll_interval"])
    report: dict[str, Any] = {
        "state": "absent",
        "checked_at_ms": now,
        "problems": [],
        "counts": {
            "rules": 0,
            "enabled_rules": 0,
            "disabled_rules": 0,
            "auto_disabled_rules": 0,
            "rules_invalid": 0,
            "runs_succeeded": 0,
            "runs_failed": 0,
            "rate_limited_recent": 0,
            "cursor_lag": 0,
            "missing_tables": 0,
            "config_issues": len(view["issues"]),
        },
        "runner": {
            "runner_name": rule_model.RUNNER_NAME,
            "initialized": False,
            "last_event_id": 0,
            "last_tick_at_ms": 0,
            "last_error": "",
            "max_event_id": 0,
            "cursor_lag": 0,
            "tick_stale_ms": stale_ms,
        },
        "lease": {
            "owner": "",
            "expires_at_ms": 0,
            "renewed_at_ms": 0,
            "held": False,
            "expired": False,
        },
        "config": view,
    }
    problems: list[str] = report["problems"]
    for issue in view["issues"]:
        problems.append(f"config: {issue['code']} — {issue['message']}")

    if not path or not os.path.exists(path):
        report["state"] = "warn" if problems else "absent"
        return report
    try:
        conn = _readonly_connect(path)
    except sqlite3.Error as exc:
        report["state"] = "unavailable"
        problems.append(f"flow.db: {exc}")
        return report
    try:
        if not guard.has_table(conn, TABLE_RULES):
            # 067 未迁移：自动化能力未启用 ⇒ 无规则 / 无 runner，唯一读面是配置体检。
            report["state"] = "warn" if problems else "absent"
            return report
        report["state"] = "ok"
        counts = report["counts"]
        missing = [name for name in REQUIRED_TABLES if not guard.has_table(conn, name)]
        if missing:
            counts["missing_tables"] = len(missing)
            for name in missing:
                problems.append(f"missing table {name} (067 / ensure_schema)")

        enabled_rules = _inspect_rules(conn, counts=counts, problems=problems)
        if guard.has_table(conn, TABLE_RUNNER_STATE) and guard.has_table(
            conn, TABLE_RUNNER_LEASE
        ):
            lease_held = _inspect_runner(
                conn,
                now_ms=now,
                enabled_rules=enabled_rules,
                poll_interval=view["poll_interval"],
                counts=counts,
                report=report,
                problems=problems,
            )
        else:
            lease_held = False
        if guard.has_table(conn, TABLE_RUNS):
            _inspect_runs(conn, now_ms=now, counts=counts, problems=problems)

        # standalone 模式：网关不起内嵌线程 ⇒ 必须有 `shepherd automation run` 在跑，
        # 否则事件没人消费。判据：没有 runner 持租约 且 仍有启用规则 且（未初始化 /
        # 落后 / tick 过旧）—— 只在真的「没人消费」时才点名，不误报空闲健康态。
        # 「tick 过旧」用与 `_inspect_runner` 同一个阈值（大 poll_interval 已放宽）。
        runner_state = report["runner"]
        if (
            view["present"]
            and view["enabled"]
            and view["mode"] == "standalone"
            and enabled_rules > 0
            and not lease_held
            and (
                not runner_state["initialized"]
                or runner_state["cursor_lag"] > 0
                or (now - int(runner_state["last_tick_at_ms"] or 0)) > stale_ms
            )
        ):
            problems.append(
                "standalone mode: no runner holds the automation lease "
                "(start `shepherd automation run` or set deployment.automation.mode=embedded)"
            )

        if problems:
            report["state"] = "warn"
        return report
    except sqlite3.Error as exc:
        report["state"] = "unavailable"
        problems.append(f"flow.db: {exc}")
        return report
    finally:
        conn.close()


__all__ = [
    "CONFIG_KEYS",
    "POLL_INTERVAL_MIN",
    "REQUIRED_TABLES",
    "RATE_WINDOW_MS",
    "TICK_STALE_MS",
    "VALID_MODES",
    "automation_config_view",
    "automation_inventory",
    "tick_stale_ms",
]
