"""0.6.0 · #407 M1b：Issue 状态迁移策略引擎 · Status transition policy engine.

唯一的一份「谁能从哪里走到哪里」判定：

1. 解析 Issue 的 ``workflow_policy_key``（空值回落内置默认策略 ``default``）。
2. 读并**校验**策略（``workflow_policies`` / ``workflow_transitions`` /
   ``workflow_transition_roles`` / ``workflow_statuses`` / ``workflow_roles``）：
   ``from_status`` 存在且未删除、目标状态存在且未删除、``effect`` 合法且与目标
   状态的内核语义一致、角色引用得存在且未删除、``allow_any_developer`` 只认 0/1、
   ``reopen`` 类 ``require_reason`` 必须为 1。
3. Issue 角色解析：``issue_roles`` 优先，回落到旧列（``assignee`` /
   ``reviewer_uid`` / ``qa_uid`` / ``owner``）；``handler`` 额外覆盖活跃 Task claim。
4. 角色矩阵判定：maintainer / owner **永久旁路**（不可配置关闭）；developer 按
   ``allowed_roles`` **OR** 匹配；``allow_any_developer=1`` 时任意 developer 可执行
   该迁移（不绕过完成守卫 / Review / QA / 独立性 / 自审自验）。

坏配置一律 fail closed（:data:`CODE_WORKFLOW_CONFIG_INVALID`，不回落更宽松的默认）；
「没有配置行」才等于内置默认（表不存在 / ``workflow_policy_key`` 空值）。

设计依据：0.6.0 项目状态与权限设计（§5 / §6.3 / §7）。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Any, Mapping

from . import _sqlite_guard as guard
from . import authz, role_selection

# ── 稳定标识 ────────────────────────────────────────────────────────────────

DEFAULT_POLICY_KEY = "default"
BUILTIN_POLICY_KEY = "default"

#: 迁移效果（``workflow_transitions.effect`` 的合法取值）。
EFFECT_START = "start"
EFFECT_RESOLVE = "resolve"
EFFECT_REVIEW_PASS = "review_pass"
EFFECT_QA_PASS = "qa_pass"
EFFECT_CONFIRM = "confirm"
EFFECT_REOPEN = "reopen"
EFFECT_NORMAL = "normal"
VALID_EFFECTS: tuple[str, ...] = (
    EFFECT_START,
    EFFECT_RESOLVE,
    EFFECT_REVIEW_PASS,
    EFFECT_QA_PASS,
    EFFECT_CONFIRM,
    EFFECT_REOPEN,
    EFFECT_NORMAL,
)

#: 内核语义绑定的目标状态（0.6.0 设计 §5.1）。
EFFECT_TARGET_STATUS: dict[str, str] = {
    EFFECT_START: "in_progress",
    EFFECT_RESOLVE: "resolved",
    EFFECT_REVIEW_PASS: "reviewed",
    EFFECT_QA_PASS: "accepted",
    EFFECT_CONFIRM: "done",
    EFFECT_REOPEN: "reopen",
}

#: 0.6.1 · #436：终态的 ``category``（``done`` 是**唯一**终态；自定义状态不得取该
#: category）。终态不可作为任何迁移边的 ``from_status``（所有 effect 都拒）。
TERMINAL_STATUS_CATEGORY = "done"

#: 0.8.2 · #540：**投影边** —— 不是人做的迁移，由唯一投影写手
#: ``flow/commands.py::_project_issue_status`` 按任务聚合写入（有主未开工 ⇒
#: ``open → assigned``）。默认策略**不配** ``open → assigned`` 的人迁移边（策略矩阵
#: 只记「人做的迁移」）；但可达性 / 重绑资格判定必须把投影边算进图里（仅当策略
#: 自身引用了目标状态），否则 ``assigned`` 在默认策略里永远「不可达」。
PROJECTION_EDGES: tuple[tuple[str, str], ...] = (("open", "assigned"),)

#: 内置角色（迁移 062 seed 的 5 个）。
ROLE_HANDLER = "handler"
ROLE_REVIEWER = "reviewer"
ROLE_QA = "qa"
ROLE_PM = "pm"
ROLE_ISSUE_OWNER = "issue_owner"

#: 内置角色 → 旧列（``issue_roles`` 没有该角色行时的兼容回落）。
ROLE_LEGACY_COLUMN: dict[str, str] = {
    ROLE_HANDLER: "assignee",
    ROLE_REVIEWER: "reviewer_uid",
    ROLE_QA: "qa_uid",
    ROLE_ISSUE_OWNER: "owner",
}

#: 稳定错误码。
CODE_WORKFLOW_CONFIG_INVALID = "workflow_config_invalid"
CODE_INVALID_TRANSITION = "invalid_transition"
CODE_FORBIDDEN_ROLE = "forbidden_role"

#: 0.6.0 · #419：迁移的 ``allowed_roles`` 被项目选择 / 业务线适用范围过滤后为空
#: （且 ``allow_any_developer=0``）⇒ 该迁移**不可执行**的稳定拒绝原因（不自动放宽）。
REASON_ALLOWED_ROLES_UNAVAILABLE = "allowed_roles_unavailable"

#: 固定原路径的迁移：``accepted -> reopen`` 不读取配置角色/any_developer（安全边界）。
FIXED_REOPEN_ACCEPTED = "reopen_accepted"

#: 0.8.3 · #510：门禁判定人模式（策略级，按门禁各一个）。
#: - ``independent``（默认，= 今天行为）：门禁生效必须显式槽位，且判定人与经办人不同
#:   责任主体（owner 级）。
#: - ``self_ok``：槽位为空时判定人兜底到当前经办人，并免除「同一责任主体」拒绝；
#:   身份可证明性（``owner_unknown``）与项目角色门槛不变。
DECIDER_GATE_KEYS: tuple[str, ...] = ("review", "qa")
DECIDER_MODE_INDEPENDENT = "independent"
DECIDER_MODE_SELF_OK = "self_ok"
VALID_DECIDER_MODES: tuple[str, ...] = (
    DECIDER_MODE_INDEPENDENT,
    DECIDER_MODE_SELF_OK,
)

#: 门禁 → ``workflow_policies`` 列名（迁移 074 / ``flow/db.py::_RUNTIME_COLUMN_DDL``）。
DECIDER_MODE_COLUMNS: dict[str, str] = {
    "review": "review_decider_mode",
    "qa": "qa_decider_mode",
}

#: 默认 / 回落的判定人模式（两道门禁都 ``independent`` = 今天行为）。
_DEFAULT_DECIDER_MODES: dict[str, str] = {
    gate: DECIDER_MODE_INDEPENDENT for gate in DECIDER_GATE_KEYS
}

#: Issue 级角色 → 门禁：``self_ok`` 槽位兜底只适用于这两个角色
#: （``handler`` / ``owner`` / ``pm`` / 自定义角色不参与兜底）。
DECIDER_ROLE_GATE: dict[str, str] = {
    ROLE_REVIEWER: "review",
    ROLE_QA: "qa",
}


class PolicyError(Exception):
    """策略/配置层的拒绝（稳定错误码 + 机器可读 detail）。"""

    def __init__(self, code: str, message: str = "", **detail: Any) -> None:
        super().__init__(message or code)
        self.code = code
        self.detail: dict[str, Any] = dict(detail)


@dataclass(frozen=True)
class Transition:
    """一条已校验的迁移边。"""

    policy_key: str
    transition_key: str
    from_status: str
    to_status: str
    effect: str
    allow_any_developer: bool = False
    require_reason: bool = False
    roles: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_key": self.policy_key,
            "transition_key": self.transition_key,
            "from_status": self.from_status,
            "to_status": self.to_status,
            "effect": self.effect,
            "allow_any_developer": self.allow_any_developer,
            "require_reason": self.require_reason,
            "roles": list(self.roles),
        }


@dataclass(frozen=True)
class Policy:
    """一份已校验的全局策略（只读快照，按请求读取，不做跨请求缓存）。"""

    policy_key: str
    name: str
    initial_status: str
    builtin: bool
    revision: int
    transitions: tuple[Transition, ...] = ()
    #: 门禁 → 判定人模式（``review`` / ``qa``，默认全 ``independent`` = 今天行为）。
    decider_modes: Mapping[str, str] = field(default_factory=lambda: dict(_DEFAULT_DECIDER_MODES))

    def for_effect(self, effect: str) -> tuple[Transition, ...]:
        return tuple(t for t in self.transitions if t.effect == effect)

    def decider_mode(self, gate_key: str) -> str:
        """某道门禁的判定人模式（未知门禁 / 缺值 ⇒ ``independent``，绝不放宽）。"""
        return self.decider_modes.get(str(gate_key or ""), DECIDER_MODE_INDEPENDENT)


@dataclass(frozen=True)
class AccessDecision:
    """角色矩阵判定结果（不含门禁 / 独立性 / 完成策略等业务守卫）。"""

    allowed: bool
    authz_action: str = ""
    role_key: str = ""
    via: str = ""  # maintainer | role | any_developer | ""
    code: str = ""
    message: str = ""
    detail: dict[str, Any] = field(default_factory=dict)


# ── 内置默认策略（表不存在时的等价回落；与迁移 062 的 seed 逐行一致）──────────

#: (transition_key, from_status, to_status, effect, allow_any_developer,
#:  require_reason, roles)
_BUILTIN_DEFAULT_TRANSITIONS: tuple[
    tuple[str, str, str, str, int, int, tuple[str, ...]], ...
] = (
    ("start_open", "open", "in_progress", EFFECT_START, 0, 0, (ROLE_HANDLER,)),
    ("start_assigned", "assigned", "in_progress", EFFECT_START, 0, 0, (ROLE_HANDLER,)),
    ("resolve_open", "open", "resolved", EFFECT_RESOLVE, 0, 0, (ROLE_HANDLER,)),
    ("resolve_assigned", "assigned", "resolved", EFFECT_RESOLVE, 0, 0, (ROLE_HANDLER,)),
    ("resolve_in_progress", "in_progress", "resolved", EFFECT_RESOLVE, 0, 0, (ROLE_HANDLER,)),
    ("start_reopen", "reopen", "in_progress", EFFECT_START, 0, 0, (ROLE_HANDLER,)),
    ("resolve_reopen", "reopen", "resolved", EFFECT_RESOLVE, 0, 0, (ROLE_HANDLER,)),
    ("review_resolved", "resolved", "reviewed", EFFECT_REVIEW_PASS, 0, 0, (ROLE_REVIEWER,)),
    ("qa_resolved", "resolved", "accepted", EFFECT_QA_PASS, 0, 0, (ROLE_QA,)),
    ("confirm_resolved", "resolved", "done", EFFECT_CONFIRM, 0, 0, (ROLE_ISSUE_OWNER, ROLE_PM)),
    ("reopen_resolved", "resolved", "reopen", EFFECT_REOPEN, 0, 1, (ROLE_REVIEWER,)),
    ("qa_reviewed", "reviewed", "accepted", EFFECT_QA_PASS, 0, 0, (ROLE_QA,)),
    ("confirm_reviewed", "reviewed", "done", EFFECT_CONFIRM, 0, 0, (ROLE_ISSUE_OWNER, ROLE_PM)),
    ("reopen_reviewed", "reviewed", "reopen", EFFECT_REOPEN, 0, 1, (ROLE_QA,)),
    ("confirm_accepted", "accepted", "done", EFFECT_CONFIRM, 0, 0, (ROLE_ISSUE_OWNER, ROLE_PM)),
    ("reopen_accepted", "accepted", "reopen", EFFECT_REOPEN, 0, 1, ()),
)


def _builtin_policy() -> Policy:
    transitions = tuple(
        Transition(
            policy_key=DEFAULT_POLICY_KEY,
            transition_key=key,
            from_status=from_status,
            to_status=to_status,
            effect=effect,
            allow_any_developer=bool(any_dev),
            require_reason=bool(require_reason),
            roles=roles,
        )
        for key, from_status, to_status, effect, any_dev, require_reason, roles
        in _BUILTIN_DEFAULT_TRANSITIONS
    )
    return Policy(
        policy_key=DEFAULT_POLICY_KEY,
        name="Default",
        initial_status="open",
        builtin=True,
        revision=1,
        transitions=transitions,
        decider_modes=dict(_DEFAULT_DECIDER_MODES),
    )


# ── 小工具 ─────────────────────────────────────────────────────────────────


def _keys(row: Any) -> set[str]:
    try:
        return set(row.keys())
    except AttributeError:
        return set()


def _text(row: Any, name: str) -> str:
    try:
        return str(row[name] or "").strip()
    except (IndexError, KeyError, TypeError):
        return ""


def _int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _policy_tables(conn: sqlite3.Connection | None) -> bool:
    return (
        conn is not None
        and guard.has_table(conn, "workflow_policies")
        and guard.has_table(conn, "workflow_transitions")
        and guard.has_table(conn, "workflow_transition_roles")
    )


def policy_key_of(row: Any) -> str:
    """Issue 行上的策略 key；空值 / 缺列 ⇒ 内置默认策略 ``default``。"""
    key = _text(row, "workflow_policy_key")
    return key or DEFAULT_POLICY_KEY


def _config_invalid(reason: str, message: str, **detail: Any) -> PolicyError:
    return PolicyError(
        CODE_WORKFLOW_CONFIG_INVALID,
        message,
        reason=reason,
        **detail,
    )


# ── 策略读取与校验 ─────────────────────────────────────────────────────────


def _load_transitions(
    conn: sqlite3.Connection,
    policy_key: str,
    statuses: dict[str, dict[str, Any]],
    roles: dict[str, dict[str, Any]],
) -> tuple[Transition, ...]:
    """读一份策略的迁移边 + 角色引用，并逐行校验（坏行 ⇒ fail closed）。"""
    try:
        rows = conn.execute(
            "SELECT transition_key, from_status, to_status, effect,"
            " allow_any_developer, require_reason"
            " FROM workflow_transitions WHERE policy_key = ? ORDER BY rowid",
            (policy_key,),
        ).fetchall()
    except sqlite3.Error as exc:  # 表结构异常 ⇒ 坏配置（不当作空策略）
        raise _config_invalid(
            "transitions_unreadable",
            f"读取策略迁移边失败：{exc}",
            policy_key=policy_key,
        ) from exc

    role_rows: dict[str, list[str]] = {}
    try:
        links = conn.execute(
            "SELECT transition_key, role_key FROM workflow_transition_roles"
            " WHERE policy_key = ? ORDER BY rowid",
            (policy_key,),
        ).fetchall()
    except sqlite3.Error as exc:
        raise _config_invalid(
            "transition_roles_unreadable",
            f"读取迁移角色矩阵失败：{exc}",
            policy_key=policy_key,
        ) from exc
    for link in links:
        role_rows.setdefault(str(link[0] or ""), []).append(str(link[1] or ""))

    transitions: list[Transition] = []
    seen_from_effect: set[tuple[str, str]] = set()
    known_keys: set[str] = set()
    for raw in rows:
        key = str(raw[0] or "").strip()
        from_status = str(raw[1] or "").strip().lower()
        to_status = str(raw[2] or "").strip().lower()
        effect = str(raw[3] or "").strip().lower()
        try:
            allow_any = int(raw[4] or 0)
            require_reason = int(raw[5] or 0)
        except (TypeError, ValueError) as exc:
            raise _config_invalid(
                "invalid_flag",
                f"迁移 {key or '?'} 的开关不是 0/1",
                policy_key=policy_key,
                transition_key=key,
            ) from exc

        if not key:
            raise _config_invalid(
                "empty_transition_key",
                "迁移缺少 transition_key",
                policy_key=policy_key,
            )
        known_keys.add(key)
        if effect not in VALID_EFFECTS:
            raise _config_invalid(
                "unknown_effect",
                f"迁移 {key} 的 effect 非法：{effect!r}",
                policy_key=policy_key,
                transition_key=key,
                effect=effect,
                allowed=list(VALID_EFFECTS),
            )
        if allow_any not in (0, 1):
            raise _config_invalid(
                "invalid_allow_any_developer",
                f"迁移 {key} 的 allow_any_developer 只能是 0/1",
                policy_key=policy_key,
                transition_key=key,
                allow_any_developer=raw[4],
            )
        if require_reason not in (0, 1):
            raise _config_invalid(
                "invalid_require_reason",
                f"迁移 {key} 的 require_reason 只能是 0/1",
                policy_key=policy_key,
                transition_key=key,
                require_reason=raw[5],
            )

        from_info = statuses.get(from_status)
        if from_info is None or from_info["deleted"]:
            raise _config_invalid(
                "unknown_from_status",
                f"迁移 {key} 的 from_status 不存在或已删除：{from_status!r}",
                policy_key=policy_key,
                transition_key=key,
                from_status=from_status,
            )
        # 0.6.1 · #436：终态（category=done，即 done）**不可作为迁移源** —— 所有
        # effect 都拒（设计《工作项状态与角色》§3.2）。写侧（workflow_config 校验）
        # 同一条规则；这里在读侧再判一次（存量坏边手工改库塞进来的，fail closed）。
        if from_info["category"] == TERMINAL_STATUS_CATEGORY:
            raise _config_invalid(
                "terminal_from_status",
                f"迁移 {key} 的 from_status 是终态：{from_status!r}"
                "（终态不可作为迁移源，回归请新建工作项）",
                policy_key=policy_key,
                transition_key=key,
                from_status=from_status,
                to_status=to_status,
                effect=effect,
            )
        to_info = statuses.get(to_status)
        if to_info is None or to_info["deleted"]:
            raise _config_invalid(
                "unknown_to_status",
                f"迁移 {key} 的 to_status 不存在或已删除：{to_status!r}",
                policy_key=policy_key,
                transition_key=key,
                to_status=to_status,
            )

        expected_target = EFFECT_TARGET_STATUS.get(effect)
        if expected_target is not None:
            if to_status != expected_target:
                raise _config_invalid(
                    "effect_target_mismatch",
                    f"迁移 {key}（effect={effect}）的目标必须是 {expected_target}，收到 {to_status}",
                    policy_key=policy_key,
                    transition_key=key,
                    effect=effect,
                    to_status=to_status,
                    expected=expected_target,
                )
        else:
            # effect=normal：只能落到**自定义中间态**；不得成为 done 目标，
            # 也不能顶替内置状态的内核语义。
            if to_info["builtin"] or to_status in set(EFFECT_TARGET_STATUS.values()):
                raise _config_invalid(
                    "normal_target_builtin",
                    f"迁移 {key}（effect=normal）的目标必须是自定义中间状态，收到内置状态 {to_status}",
                    policy_key=policy_key,
                    transition_key=key,
                    to_status=to_status,
                )
            if to_info["category"] not in ("todo", "in_progress"):
                raise _config_invalid(
                    "normal_target_category",
                    f"迁移 {key}（effect=normal）的目标状态 category 非法：{to_info['category']!r}",
                    policy_key=policy_key,
                    transition_key=key,
                    to_status=to_status,
                )

        if effect == EFFECT_REOPEN and require_reason != 1:
            raise _config_invalid(
                "reopen_require_reason",
                f"迁移 {key}（effect=reopen）的 require_reason 必须为 1",
                policy_key=policy_key,
                transition_key=key,
                require_reason=require_reason,
            )

        if effect != EFFECT_NORMAL:
            pair = (from_status, effect)
            if pair in seen_from_effect:
                raise _config_invalid(
                    "duplicate_transition",
                    f"策略 {policy_key} 在 {from_status} 上有重复的 effect={effect}",
                    policy_key=policy_key,
                    from_status=from_status,
                    effect=effect,
                )
            seen_from_effect.add(pair)

        linked_roles: list[str] = []
        for role_key in role_rows.get(key, ()):
            role_key = role_key.strip()
            if not role_key:
                continue
            role_info = roles.get(role_key)
            if role_info is None or role_info["deleted"]:
                raise _config_invalid(
                    "dangling_role",
                    f"迁移 {key} 引用了不存在或已删除的角色：{role_key!r}",
                    policy_key=policy_key,
                    transition_key=key,
                    role_key=role_key,
                )
            linked_roles.append(role_key)

        transitions.append(
            Transition(
                policy_key=policy_key,
                transition_key=key,
                from_status=from_status,
                to_status=to_status,
                effect=effect,
                allow_any_developer=bool(allow_any),
                require_reason=bool(require_reason),
                roles=tuple(linked_roles),
            )
        )

    for dangling_key in role_rows:
        if dangling_key not in known_keys:
            raise _config_invalid(
                "dangling_transition_role",
                f"角色矩阵引用了不存在的迁移：{dangling_key!r}",
                policy_key=policy_key,
                transition_key=dangling_key,
            )
    return tuple(transitions)


def _decider_modes_from_row(
    row: Any, columns: set[str], policy_key: str
) -> dict[str, str]:
    """从策略行读两道门禁的判定人模式并校验（缺列 / 缺值 ⇒ independent；脏值 fail closed）。"""
    modes: dict[str, str] = {}
    for offset, gate in enumerate(DECIDER_GATE_KEYS):
        column = DECIDER_MODE_COLUMNS[gate]
        if column not in columns:
            modes[gate] = DECIDER_MODE_INDEPENDENT
            continue
        # SELECT 列表固定把两列追加在 5 / 6 位（policy_key..revision 之后）⇒ 按位置取，
        # 不依赖传入连接的 row_factory（tuple 行 / Row 行都能读）。
        index = 5 + offset
        raw = str(row[index] or "").strip() if index < len(row) else ""
        if not raw:
            modes[gate] = DECIDER_MODE_INDEPENDENT
            continue
        if raw not in VALID_DECIDER_MODES:
            raise _config_invalid(
                "invalid_decider_mode",
                f"策略 {policy_key} 的 {column} 非法：{raw!r}",
                policy_key=policy_key,
                gate_key=gate,
                field=f"gate_deciders.{gate}.mode",
                value=raw,
                allowed=list(VALID_DECIDER_MODES),
            )
        modes[gate] = raw
    return modes


def load_policy(conn: sqlite3.Connection | None, policy_key: str) -> Policy:
    """读并校验一份策略。坏配置 ⇒ :class:`PolicyError`（fail closed）。

    策略表不存在（未迁移的老库）⇒ 只有 ``default`` 可回落内置默认；显式指定其他
    key 仍按「策略不存在」拒绝。
    """
    key = str(policy_key or "").strip() or DEFAULT_POLICY_KEY
    if not _policy_tables(conn):
        if key == DEFAULT_POLICY_KEY:
            return _builtin_policy()
        raise _config_invalid(
            "policy_not_found",
            f"策略不存在：{key}",
            policy_key=key,
        )
    assert conn is not None
    try:
        # 列集合走 guard.table_columns（#353 的静态 schema 缓存）：``load_policy`` 在读
        # 热路径上（``/v1/issues/{id}`` 每次调用），现跑 ``PRAGMA table_info`` 会被
        # ``test_api_read_concurrency`` 的「热路径零 schema introspection」判据拦住。
        # 不可缓存（内存库 / 事务中 / 假连接）时 guard 自行回退直接查询，语义不变。
        policy_columns = guard.table_columns(conn, "workflow_policies")
        select_columns = ["policy_key", "name", "initial_status", "builtin", "revision"]
        for gate in DECIDER_GATE_KEYS:
            column = DECIDER_MODE_COLUMNS[gate]
            # 老库缺列（074 之前）⇒ 空值 = 内置默认 independent（今天行为）。
            select_columns.append(column if column in policy_columns else f"'' AS {column}")
        policy_row = conn.execute(
            "SELECT " + ", ".join(select_columns) + " FROM workflow_policies WHERE policy_key = ?",
            (key,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise _config_invalid(
            "policy_unreadable", f"读取策略失败：{exc}", policy_key=key
        ) from exc
    if policy_row is None:
        raise _config_invalid("policy_not_found", f"策略不存在：{key}", policy_key=key)

    status_rows = conn.execute(
        "SELECT key, category, semantic, builtin, deleted_at_ms FROM workflow_statuses"
    ).fetchall()
    statuses = {
        str(r[0] or "").strip(): {
            "category": str(r[1] or "").strip().lower(),
            "semantic": str(r[2] or "").strip().lower(),
            "builtin": bool(r[3]),
            "deleted": r[4] is not None,
        }
        for r in status_rows
    }
    role_rows = conn.execute(
        "SELECT key, deleted_at_ms FROM workflow_roles"
    ).fetchall()
    roles = {
        str(r[0] or "").strip(): {"deleted": r[1] is not None}
        for r in role_rows
    }

    initial_status = str(policy_row[2] or "").strip().lower()
    initial_info = statuses.get(initial_status)
    if initial_info is None or initial_info["deleted"]:
        raise _config_invalid(
            "unknown_initial_status",
            f"策略 {key} 的 initial_status 不存在或已删除：{initial_status!r}",
            policy_key=key,
            initial_status=initial_status,
        )

    transitions = _load_transitions(conn, key, statuses, roles)
    if not transitions:
        raise _config_invalid(
            "empty_policy",
            f"策略 {key} 没有任何迁移边",
            policy_key=key,
        )
    if not any(t.from_status == initial_status for t in transitions):
        raise _config_invalid(
            "workflow_policy_unreachable",
            f"策略 {key} 从 initial_status={initial_status} 没有可达路径",
            policy_key=key,
            initial_status=initial_status,
        )

    return Policy(
        policy_key=key,
        name=str(policy_row[1] or ""),
        initial_status=initial_status,
        builtin=bool(policy_row[3]),
        revision=_int(policy_row[4]),
        transitions=transitions,
        decider_modes=_decider_modes_from_row(policy_row, policy_columns, key),
    )


def load_policy_for_row(conn: sqlite3.Connection | None, row: Any) -> Policy:
    """按 Issue 行解析策略（``workflow_policy_key`` 无值回落 default）。"""
    return load_policy(conn, policy_key_of(row))


def decider_mode_for_row(
    conn: sqlite3.Connection | None,
    row: Any,
    gate_key: str,
    *,
    policy: Policy | None = None,
) -> str:
    """该 Issue 绑定的策略在某道门禁上的判定人模式（0.8.3 · #510）。

    给了 ``policy``（调用方已 :func:`load_policy_for_row`）就直接复用，不再重复读库；
    未给时按 Issue 行的 ``workflow_policy_key`` 加载（坏配置抛 :class:`PolicyError`，
    fail closed —— 与 ``load_policy`` 同一口径）。未知门禁 / 不认识的值一律
    ``independent``（唯一的保守默认：读不出绝不放宽成 ``self_ok``）。
    """
    gate = str(gate_key or "").strip().lower()
    if gate not in DECIDER_GATE_KEYS:
        return DECIDER_MODE_INDEPENDENT
    if policy is None:
        policy = load_policy_for_row(conn, row)
    mode = str(policy.decider_mode(gate) or "").strip()
    return mode if mode in VALID_DECIDER_MODES else DECIDER_MODE_INDEPENDENT


# ── 迁移查找 ────────────────────────────────────────────────────────────────


def find_transition(
    conn: sqlite3.Connection | None,
    row: Any,
    *,
    effect: str,
    to_status: str = "",
    from_status: str = "",
    transition_key: str = "",
) -> Transition | None:
    """从 Issue 当前状态（或给定 ``from_status``）查一条迁移边；没有 ⇒ ``None``。

    坏配置（引用了未知/删除状态、effect 非法、角色悬空等）⇒ :class:`PolicyError`
    （``workflow_config_invalid``）—— 绝不回落更宽松的默认。
    """
    policy = load_policy_for_row(conn, row)
    return _find_in_policy(
        policy,
        effect=effect,
        from_status=str(from_status or _text(row, "status")).strip().lower(),
        to_status=str(to_status or "").strip().lower(),
        transition_key=str(transition_key or "").strip(),
    )


def _find_in_policy(
    policy: Policy,
    *,
    effect: str,
    from_status: str,
    to_status: str = "",
    transition_key: str = "",
) -> Transition | None:
    candidates = [
        t
        for t in policy.transitions
        if t.from_status == from_status
        and t.effect == effect
        and (not to_status or t.to_status == to_status)
        and (not transition_key or t.transition_key == transition_key)
    ]
    if len(candidates) > 1:
        raise _config_invalid(
            "ambiguous_transition",
            f"策略 {policy.policy_key} 在 {from_status} 上有多条匹配的迁移（effect={effect}）",
            policy_key=policy.policy_key,
            from_status=from_status,
            effect=effect,
            candidates=[t.transition_key for t in candidates],
        )
    return candidates[0] if candidates else None


def require_transition(
    conn: sqlite3.Connection | None,
    row: Any,
    *,
    effect: str,
    to_status: str = "",
    from_status: str = "",
) -> Transition:
    """同 :func:`find_transition`，但没有可用迁移 ⇒ ``invalid_transition``。"""
    current = str(from_status or _text(row, "status")).strip().lower()
    transition = find_transition(conn, row, effect=effect, to_status=to_status, from_status=current)
    if transition is not None:
        return transition
    policy = load_policy_for_row(conn, row)
    allowed = [
        t.to_status
        for t in policy.transitions
        if t.effect == effect and (not to_status or t.to_status == to_status)
    ]
    allowed_from = [
        t.from_status
        for t in policy.transitions
        if t.effect == effect and (not to_status or t.to_status == to_status)
    ]
    raise PolicyError(
        CODE_INVALID_TRANSITION,
        f"当前状态 {current or '-'} 不允许 effect={effect}"
        f"（策略 {policy.policy_key} 只允许从 {'/'.join(dict.fromkeys(allowed_from)) or '-'} 出发）",
        policy_key=policy.policy_key,
        from_status=current,
        effect=effect,
        to_status=to_status,
        allowed_from=list(dict.fromkeys(allowed_from)),
        allowed_to=list(dict.fromkeys(allowed)),
    )


def transitions_for_effect(
    conn: sqlite3.Connection | None, row: Any, effect: str
) -> tuple[Transition, ...]:
    """该策略下某一 effect 的全部迁移边（已校验）。"""
    return load_policy_for_row(conn, row).for_effect(effect)


def transition_by_key(
    conn: sqlite3.Connection | None, row: Any, transition_key: str
) -> Transition | None:
    """按稳定 ``transition_key`` 查迁移（自定义迁移入口 / 测试用）。"""
    key = str(transition_key or "").strip()
    if not key:
        return None
    policy = load_policy_for_row(conn, row)
    for transition in policy.transitions:
        if transition.transition_key == key:
            return transition
    return None


# ── Issue 角色解析（issue_roles 优先；兼容旧列 / 活跃 claim）──────────────────


def _issue_id_of(row: Any, issue_id: str = "") -> str:
    if issue_id:
        return str(issue_id).strip()
    return _text(row, "id")


def explicit_role_assignee(
    conn: sqlite3.Connection | None, row: Any, role_key: str, *, issue_id: str = ""
) -> str:
    """该 Issue 上某角色的**显式**负责人（``issue_roles`` 优先，回落旧列；不兜底）。

    - ``issue_roles`` 有该角色且 ``assignee_uid`` 非空 ⇒ 用它（优先）；
    - 否则回落到旧列：handler→``assignee``、reviewer→``reviewer_uid``、
      qa→``qa_uid``、issue_owner→``owner``；``pm`` 没有旧列 ⇒ 空串；
    - 读不到 / 表缺失 ⇒ 空串（fail closed，不猜谁在角色上）。
    """
    key = str(role_key or "").strip()
    if not key:
        return ""
    iid = _issue_id_of(row, issue_id)
    if conn is not None and iid and guard.has_table(conn, "issue_roles"):
        try:
            found = conn.execute(
                "SELECT assignee_uid FROM issue_roles WHERE issue_id = ? AND role_key = ?",
                (iid, key),
            ).fetchone()
        except sqlite3.Error:
            found = None
        if found is not None and _text(found, "assignee_uid") or (
            found is not None and str(found[0] or "").strip()
        ):
            return str(found[0] or "").strip()
    column = ROLE_LEGACY_COLUMN.get(key)
    if not column:
        return ""
    return _text(row, column)


def role_assignee(
    conn: sqlite3.Connection | None,
    row: Any,
    role_key: str,
    *,
    issue_id: str = "",
    policy: Policy | None = None,
) -> str:
    """该 Issue 上某个角色的人员（``issue_roles`` 优先，回落旧列；``self_ok`` 兜底）。

    - ``issue_roles`` 有该角色且 ``assignee_uid`` 非空 ⇒ 用它（优先）；
    - 否则回落到旧列：handler→``assignee``、reviewer→``reviewer_uid``、
      qa→``qa_uid``、issue_owner→``owner``；``pm`` 没有旧列 ⇒ 空串；
    - 0.8.3 · #510：``reviewer`` / ``qa`` 的显式槽位为空、且该 Issue 绑定的策略对应
      门禁 ``mode == self_ok`` ⇒ 兜底到当前经办人（``issues.assignee``）；``independent``
      ⇒ 空串。``handler`` / ``owner`` / ``pm`` / 自定义角色**不**参与兜底
      （``issue_roles`` 显式行永远优先；兜底只发生在解析时，**不**落库）；
    - ``policy``（关键字可选）：调用方已加载 / 校验过策略时直接传入，避免每次重新
      ``load_policy``（``evaluate_transition`` 会把同一份策略透传给 ``holds_role``）；
      不给 ⇒ 按 Issue 行策略懒加载（坏配置 fail closed 抛 :class:`PolicyError`）；
    - 读不到 / 表缺失 ⇒ 空串（fail closed，不猜谁在角色上）。
    """
    key = str(role_key or "").strip()
    if not key:
        return ""
    found_uid = explicit_role_assignee(conn, row, key, issue_id=issue_id)
    if found_uid:
        return found_uid
    gate = DECIDER_ROLE_GATE.get(key)
    if not gate:
        return ""
    if decider_mode_for_row(conn, row, gate, policy=policy) != DECIDER_MODE_SELF_OK:
        return ""
    return _text(row, "assignee")


def holds_role(
    conn: sqlite3.Connection | None,
    row: Any,
    role_key: str,
    uid: str,
    *,
    now_ms: int | None = None,
    issue_id: str = "",
    policy: Policy | None = None,
) -> bool:
    """``uid`` 是否持有该 Issue 的 ``role_key``。

    ``handler`` 额外覆盖「持有该 Issue 下任一活跃 Task claim」的人（0.5.4 的经办人
    语义延续）；其余角色只看单负责人槽位。0.8.3 · #510：``policy``（关键字可选）原样
    透传给 :func:`role_assignee`，已加载的策略不重复读库（签名向后兼容）。
    """
    target = str(uid or "").strip()
    key = str(role_key or "").strip()
    if not target or not key:
        return False
    if role_assignee(conn, row, key, issue_id=issue_id, policy=policy) == target:
        return True
    if key == ROLE_HANDLER:
        iid = _issue_id_of(row, issue_id)
        now = int(now_ms if now_ms is not None else guard.now_ms())
        return bool(authz.holds_active_claim(conn, iid, target, now))
    return False


def set_role(
    conn: sqlite3.Connection,
    issue_id: str,
    role_key: str,
    uid: str,
    *,
    source: str = "explicit",
    assigned_by: str = "",
    assigned_at_ms: int | None = None,
) -> None:
    """双写 Issue 角色（``issue_roles``）：空 uid ⇒ 清角色行。

    不提交事务（调用方事务边界）；表 / 角色不存在 ⇒ 静默跳过（老库兼容）。
    """
    iid = str(issue_id or "").strip()
    key = str(role_key or "").strip()
    target = str(uid or "").strip()
    if not iid or not key or not guard.has_table(conn, "issue_roles"):
        return
    try:
        role_row = conn.execute(
            "SELECT 1 FROM workflow_roles WHERE key = ? AND deleted_at_ms IS NULL",
            (key,),
        ).fetchone()
    except sqlite3.Error:
        return
    if role_row is None:
        return
    try:
        if not target:
            conn.execute(
                "DELETE FROM issue_roles WHERE issue_id = ? AND role_key = ?",
                (iid, key),
            )
            return
        when = int(assigned_at_ms if assigned_at_ms is not None else guard.now_ms())
        conn.execute(
            "INSERT INTO issue_roles"
            " (issue_id, role_key, assignee_uid, source, assigned_by, assigned_at_ms)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(issue_id, role_key) DO UPDATE SET"
            " assignee_uid = excluded.assignee_uid,"
            " source = excluded.source,"
            " assigned_by = excluded.assigned_by,"
            " assigned_at_ms = excluded.assigned_at_ms",
            (iid, key, target, str(source or "explicit"), str(assigned_by or ""), when),
        )
    except sqlite3.Error:
        # 双写失败不能把主写路径打挂（老库缺表 / 外键异常）—— 读侧回落到旧列仍一致。
        return


def sync_created_issue_roles(
    conn: sqlite3.Connection,
    issue_id: str,
    *,
    assignee: str = "",
    owner: str = "",
    reviewer: str = "",
    qa: str = "",
    assigned_by: str = "",
    assigned_at_ms: int | None = None,
) -> None:
    """Issue 创建时双写 ``issue_roles``（handler/reviewer/qa/issue_owner）。"""
    for role_key, uid in (
        (ROLE_HANDLER, assignee),
        (ROLE_REVIEWER, reviewer),
        (ROLE_QA, qa),
        (ROLE_ISSUE_OWNER, owner),
    ):
        set_role(
            conn,
            issue_id,
            role_key,
            uid,
            source="explicit",
            assigned_by=assigned_by,
            assigned_at_ms=assigned_at_ms,
        )


# ── 角色矩阵判定 ────────────────────────────────────────────────────────────


def _role_rank(role: str) -> int:
    return authz.ROLE_ORDER.get(str(role or "").strip().lower(), 0)


def _maintainer_action(effect: str) -> str:
    if effect in (EFFECT_START, EFFECT_RESOLVE, EFFECT_NORMAL):
        return "task:update_status"
    if effect in (EFFECT_REVIEW_PASS, EFFECT_QA_PASS):
        return "issue:gate_decide"
    if effect == EFFECT_CONFIRM:
        return "issue:confirm_maintainer"
    if effect == EFFECT_REOPEN:
        return "issue:reopen_maintainer"
    return "task:update_status"


def _role_action(transition: Transition, role_key: str) -> str:
    """角色命中时的审计动作名：默认矩阵逐项沿用 0.5.4 的名字，自定义角色走通用名。"""
    if transition.effect == EFFECT_START and role_key == ROLE_HANDLER:
        return "issue:start_own"
    if transition.effect == EFFECT_RESOLVE and role_key == ROLE_HANDLER:
        return "issue:resolve_own"
    if transition.effect == EFFECT_REVIEW_PASS and role_key == ROLE_REVIEWER:
        return "issue:review_own"
    if transition.effect == EFFECT_QA_PASS and role_key == ROLE_QA:
        return "issue:qa_own"
    if transition.effect == EFFECT_CONFIRM:
        if role_key == ROLE_ISSUE_OWNER:
            return "issue:confirm_owner"
        if role_key == ROLE_PM:
            return "issue:confirm_pm"
    if transition.effect == EFFECT_REOPEN:
        if transition.transition_key == "reopen_resolved" and role_key == ROLE_REVIEWER:
            return "issue:reopen_reviewer"
        if transition.transition_key == "reopen_reviewed" and role_key == ROLE_QA:
            return "issue:reopen_qa"
    return f"workflow:{transition.effect}:{role_key}"


def _any_developer_action(transition: Transition) -> str:
    return f"workflow:{transition.effect}:any_developer"


def _transition_effective_roles(
    conn: sqlite3.Connection | None, row: Any, transition: Transition
) -> tuple[list[str], list[dict[str, str]]]:
    """#419 · 迁移的**有效角色**：``allowed_roles`` ∩ 项目可用角色 ∩ 业务线适用范围。

    可用角色真源是 :mod:`shepherd.flow.role_selection`（项目选择只是过滤器，
    不是授权）。降级口径：老库没有选择表 / row 上没有 ``project_id``（生命周期
    服务的老调用点）⇒ 不裁剪（等价于「未启用选择」= 全部角色可用，升级兼容）。
    """
    raw = [str(item or "").strip() for item in transition.roles if str(item or "").strip()]
    if not raw:
        return [], []
    project_id = _text(row, "project_id")
    if not project_id or not role_selection.tables_present(conn):
        return raw, []
    business_line_key = _text(row, "business_line_key")
    return role_selection.split_transition_roles(
        conn, project_id, business_line_key, raw
    )


def evaluate_transition(
    conn: sqlite3.Connection | None,
    row: Any,
    transition: Transition,
    *,
    effective_uid: str,
    project_role: str,
    now_ms: int | None = None,
    policy: Policy | None = None,
) -> AccessDecision:
    """角色矩阵判定（只判「谁可以做这条迁移」，不判门禁/独立性/完成策略）。

    1. ``maintainer`` / ``owner`` 项目角色 ⇒ 永久旁路（不可配置关闭）。
    2. 角色门槛必须 ≥ developer；``project_role`` 为空（生命周期服务的老调用点，
       拿不到角色上下文）⇒ 不按角色矩阵放行（调用方保留各自的槽位 / Verifier 路径）。
    3. ``transition.roles`` 按 **OR** 匹配当前 Issue 角色（``issue_roles`` 优先，
       兼容旧列 / 活跃 claim）。
    4. ``allow_any_developer=1`` 且 developer ⇒ 放行（不继承任何跨门禁豁免）。

    ``policy``（关键字可选，0.8.3 · #510）：调用方已加载策略时传入，``holds_role``
    直接复用（``self_ok`` 的 ``reviewer`` / ``qa`` 槽位兜底要看该策略的
    ``gate_deciders``）；不给 ⇒ 仅在需要兜底时懒加载一次（同一次调用内复用）。
    """
    role = str(project_role or "").strip().lower()
    if _role_rank(role) >= authz.ROLE_ORDER["maintainer"]:
        return AccessDecision(
            True,
            authz_action=_maintainer_action(transition.effect),
            via="maintainer",
            detail={"policy_key": transition.policy_key, "transition_key": transition.transition_key},
        )
    if not role or _role_rank(role) < authz.ROLE_ORDER["developer"]:
        return AccessDecision(
            False,
            code=CODE_FORBIDDEN_ROLE,
            message="项目角色不足 developer，不能成为有效 Issue 角色",
            detail={
                "policy_key": transition.policy_key,
                "transition_key": transition.transition_key,
                "project_role": role,
            },
        )
    target = str(effective_uid or "").strip()
    if not target:
        return AccessDecision(
            False,
            code=CODE_FORBIDDEN_ROLE,
            message="缺少生效身份，无法匹配 Issue 角色",
            detail={
                "policy_key": transition.policy_key,
                "transition_key": transition.transition_key,
            },
        )
    # 0.6.0 · #419：有效迁移角色 = 策略 allowed_roles ∩ 项目可用角色 ∩ 业务线适用范围。
    # 选择只做过滤：被剔掉的角色不自动放宽、也不静默忽略（拒绝细节带原因）。
    effective_roles, unavailable_roles = _transition_effective_roles(conn, row, transition)
    loaded_policy = policy
    for role_key in effective_roles:
        # 0.8.3 · #510：``reviewer`` / ``qa`` 槽位为空时要看策略的 ``self_ok`` 兜底 ⇒
        # 同一轮循环内懒加载一次并复用（显式槽位存在 / 非门禁角色不读策略）。
        if (
            loaded_policy is None
            and role_key in DECIDER_ROLE_GATE
            and not explicit_role_assignee(conn, row, role_key)
        ):
            loaded_policy = load_policy_for_row(conn, row)
        if holds_role(conn, row, role_key, target, now_ms=now_ms, policy=loaded_policy):
            return AccessDecision(
                True,
                authz_action=_role_action(transition, role_key),
                role_key=role_key,
                via="role",
                detail={
                    "policy_key": transition.policy_key,
                    "transition_key": transition.transition_key,
                    "role_key": role_key,
                },
            )
    if transition.allow_any_developer:
        return AccessDecision(
            True,
            authz_action=_any_developer_action(transition),
            via="any_developer",
            detail={
                "policy_key": transition.policy_key,
                "transition_key": transition.transition_key,
                "allow_any_developer": True,
            },
        )
    if unavailable_roles and not effective_roles:
        # 过滤后为空 ⇒ 迁移**不可执行**（稳定拒绝），绝不自动放宽成 any_developer。
        return AccessDecision(
            False,
            code=CODE_FORBIDDEN_ROLE,
            message=(
                f"迁移 {transition.transition_key} 的允许角色在本项目均不可用"
                "（未选中或业务线不适用）："
                + "/".join(str(item["role_key"]) for item in unavailable_roles)
            ),
            detail={
                "policy_key": transition.policy_key,
                "transition_key": transition.transition_key,
                "allowed_roles": list(transition.roles),
                "effective_allowed_roles": [],
                "unavailable_roles": unavailable_roles,
                "allow_any_developer": transition.allow_any_developer,
                "reason": REASON_ALLOWED_ROLES_UNAVAILABLE,
            },
        )
    detail: dict[str, Any] = {
        "policy_key": transition.policy_key,
        "transition_key": transition.transition_key,
        "allowed_roles": list(transition.roles),
        "allow_any_developer": transition.allow_any_developer,
    }
    if unavailable_roles:
        detail["effective_allowed_roles"] = list(effective_roles)
        detail["unavailable_roles"] = unavailable_roles
    return AccessDecision(
        False,
        code=CODE_FORBIDDEN_ROLE,
        message=(
            f"当前 Issue 角色不匹配迁移 {transition.transition_key} 允许的角色"
            f"（{'/'.join(effective_roles) or ('无可用角色' if unavailable_roles else '无配置角色')}）"
        ),
        detail=detail,
    )


def decide_developer(
    conn: sqlite3.Connection | None,
    row: Any,
    *,
    effect: str,
    effective_uid: str,
    project_role: str,
    to_status: str = "",
    now_ms: int | None = None,
    union_on_missing: bool = False,
) -> AccessDecision:
    """命令层 developer 通道：按当前状态对应的迁移边判角色矩阵。

    ``union_on_missing=True``：当前状态上没有该 effect 的迁移边时（例如已 in_progress
    上重复 start 的幂等分支 / 状态不允许的迁移），退而按**该 effect 的其余迁移边**
    的角色并集判 —— 放行后由生命周期服务按 ``invalid_transition`` 或幂等分支收口，
    与 0.5.4「先判责任人，再判状态」的拒绝顺序一致。
    """
    policy = load_policy_for_row(conn, row)
    current = _text(row, "status").lower()
    transition = _find_in_policy(
        policy,
        effect=effect,
        from_status=current,
        to_status=to_status,
    )
    if transition is not None:
        return evaluate_transition(
            conn,
            row,
            transition,
            effective_uid=effective_uid,
            project_role=project_role,
            now_ms=now_ms,
            policy=policy,
        )
    if not union_on_missing:
        raise PolicyError(
            CODE_INVALID_TRANSITION,
            f"当前状态 {current or '-'} 不允许 effect={effect}",
            policy_key=policy.policy_key,
            from_status=current,
            effect=effect,
            to_status=to_status,
        )
    candidates = [
        t
        for t in policy.transitions
        if t.effect == effect and (not to_status or t.to_status == to_status)
    ]
    role = str(project_role or "").strip().lower()
    if _role_rank(role) >= authz.ROLE_ORDER["maintainer"]:
        return AccessDecision(True, authz_action="task:update_status", via="maintainer")
    for candidate in candidates:
        decision = evaluate_transition(
            conn,
            row,
            candidate,
            effective_uid=effective_uid,
            project_role=project_role,
            now_ms=now_ms,
            policy=policy,
        )
        if decision.allowed:
            return decision
    return AccessDecision(
        False,
        code=CODE_FORBIDDEN_ROLE,
        message=f"当前 Issue 角色不允许 effect={effect} 的迁移",
        detail={
            "policy_key": policy.policy_key,
            "from_status": current,
            "effect": effect,
            "allowed_roles": sorted({r for t in candidates for r in t.roles}),
        },
    )


# ── 读面：当前状态可用的动作（状态级，与 lifecycle_vocabulary 同形状）────────

#: effect → 读面 ``actionKey``（``normal`` 没有对应写入口 ⇒ 读面**不承诺**）。
ACTION_BY_EFFECT: dict[str, str] = {
    EFFECT_START: "start",
    EFFECT_RESOLVE: "resolve",
    EFFECT_REVIEW_PASS: "review",
    EFFECT_QA_PASS: "qa",
    EFFECT_CONFIRM: "confirm",
    EFFECT_REOPEN: "reopen",
}


def actions_for_policy(policy: Policy, row: Any) -> list[dict[str, Any]]:
    """按**已加载**策略计算该行可用动作（不查库：批量读面一次加载策略跨行复用）。

    形状与 :mod:`shepherd.flow.lifecycle_vocabulary` 一致（``action`` / ``to_status`` /
    ``requires_reason`` / ``requires_evidence``），默认策略下逐项等于词表。
    """
    current = _text(row, "status").lower()
    out: list[dict[str, Any]] = []
    for transition in policy.transitions:
        if transition.from_status != current:
            continue
        action = ACTION_BY_EFFECT.get(transition.effect)
        if action:
            out.append(
                {
                    "action": action,
                    "to_status": transition.to_status,
                    "requires_reason": bool(transition.require_reason),
                    "requires_evidence": False,
                }
            )
            continue
        if transition.effect == EFFECT_NORMAL:
            # 0.6.0 · #407 M1c：``effect=normal`` 的自定义中间态迁移以**稳定
            # ``transition_key`` 作为可执行 action 暴露（写入口：
            # ``POST /v1/issues/{issueId}/transitions/{transition_key}``）。
            # 默认策略没有 normal 边 ⇒ 读面仍逐项等于 ``lifecycle_vocabulary``。
            out.append(
                {
                    "action": transition.transition_key,
                    "to_status": transition.to_status,
                    "requires_reason": bool(transition.require_reason),
                    "requires_evidence": False,
                    "effect": EFFECT_NORMAL,
                    "custom": True,
                }
            )
    return out


def actions_for_row(conn: sqlite3.Connection | None, row: Any) -> list[dict[str, Any]]:
    """该 Issue 当前状态在当前策略下允许的动作（读面 ``available_actions`` 的唯一来源）。

    坏配置 ⇒ :class:`PolicyError`（fail closed：读面不猜、不退回静态词表）。
    """
    policy = load_policy_for_row(conn, row)
    return actions_for_policy(policy, row)


__all__ = [
    "ACTION_BY_EFFECT",
    "BUILTIN_POLICY_KEY",
    "CODE_FORBIDDEN_ROLE",
    "CODE_INVALID_TRANSITION",
    "CODE_WORKFLOW_CONFIG_INVALID",
    "DECIDER_GATE_KEYS",
    "DECIDER_MODE_COLUMNS",
    "DECIDER_MODE_INDEPENDENT",
    "DECIDER_MODE_SELF_OK",
    "DECIDER_ROLE_GATE",
    "DEFAULT_POLICY_KEY",
    "EFFECT_CONFIRM",
    "EFFECT_NORMAL",
    "EFFECT_QA_PASS",
    "EFFECT_REOPEN",
    "EFFECT_RESOLVE",
    "EFFECT_REVIEW_PASS",
    "EFFECT_START",
    "EFFECT_TARGET_STATUS",
    "FIXED_REOPEN_ACCEPTED",
    "ROLE_HANDLER",
    "ROLE_ISSUE_OWNER",
    "ROLE_LEGACY_COLUMN",
    "ROLE_PM",
    "ROLE_QA",
    "ROLE_REVIEWER",
    "TERMINAL_STATUS_CATEGORY",
    "VALID_DECIDER_MODES",
    "VALID_EFFECTS",
    "AccessDecision",
    "Policy",
    "PolicyError",
    "Transition",
    "actions_for_row",
    "actions_for_policy",
    "decide_developer",
    "decider_mode_for_row",
    "evaluate_transition",
    "explicit_role_assignee",
    "find_transition",
    "holds_role",
    "load_policy",
    "load_policy_for_row",
    "policy_key_of",
    "require_transition",
    "role_assignee",
    "set_role",
    "sync_created_issue_roles",
    "transition_by_key",
    "transitions_for_effect",
]
