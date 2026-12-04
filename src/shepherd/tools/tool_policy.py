"""动作级工具策略（工具 × 动作）· Per-action tool policy — the single judgement entry.

设计 · Design: ``docs/design/tool-system.md`` §5.2（策略粒度 = 工具 × 动作）·
§3.4（合并工具是安全的，**前提是策略看得见动作**）。

## 一、为什么是「工具 × 动作」而不是「工具」

合并工具（``process`` / ``skill`` / ``story`` / ``story_flow`` / ``cron``）把**多种动作**
收进一个名字，于是「按工具名判定」的一切都**静默粗化**：

    process  —— 想看进程（list/poll/log/wait）不想被杀进程拖进审批
    story    —— 想读（list/view/owner.view）不想放开写（create/bind/owner.transfer）
    story_flow —— 想放行调度（advance/complete）不想放开 progress（改任务状态）
    skill    —— 想读（view/list）不想放开发布（create/patch/archive）

⇒ 本模块把判定的**输入**从「工具名」升级为「工具 + 动作」，
并把判定的**出口**收敛成一个函数：:

    decide(tool, action, params) -> "allow" | "deny" | "approval"

## 二、一处登记（声明与工具定义放在一起）

每个工具在自己的定义 dict 里带 ``"policy"`` 键，由 :func:`declare` 构造 ——
**同增同减**：新增一个动作，工具定义（``input_schema`` 的 ``enum``）与声明在**同一个字面量**
里改；声明表由各工具模块**导入时**登记（:func:`_register`），没有第二份手抄表。

🔴 **fail-closed（本模块的核心纪律）**：

  - 工具 / 动作**没有声明** ⇒ ``deny``（不许默认放行）+ **大声报错**（stderr + logger）
  - 声明里出现**未注册**的动作名 ⇒ :func:`validate` 报错（守卫，见下）
  - 注册表里出现**没有声明**的动作 ⇒ :func:`validate` 报错（守卫，见下）
  - ``approval_required`` 判不出来 ⇒ **要审批**（不敢说「不用审批」= 最坏的失败方向）
  - 调用级规则（``turn_rules``）取不到 / 抛异常 ⇒ ``deny``

## 三、四个消费者（都读这一个入口，见 §5.2）

  ① **审批引擎**（守卫级别 P0/P1/P2）—— :func:`approval_level` / :func:`approval_required`
  ② **汇总回合白名单** —— :func:`summary_turn_allows` / :func:`summary_turn_allows_any`
  ③ **播报可见性**（``gateway/status.APPROVAL_TOOLS``）—— :func:`approval_tools`
  ④ **风险等级**（``tools/registry`` 审计 / ``security/approval``）—— :func:`declared_risk`

## 四、与「终端命令级闸门」的边界（别混淆）

``self_guard`` 的 ``decision="approval"``（``kill`` / ``pkill`` / ``killall``）是
**命令级**闸门 —— 它管「任意一条命令文本」，不是「工具 × 动作」。终端没有范围限制，
所以它的闸门必须更严（进审批）。本模块管的是**工具动作**，两者不是一回事，
**不互相替代**：``process(kill)`` 走本模块（已在范围限定内），终端里的 ``kill`` 走
``self_guard``。
"""

from __future__ import annotations

import importlib
import logging
import sys
import threading
from dataclasses import dataclass, replace
from typing import Any, Callable, Iterable, Mapping

logger = logging.getLogger(__name__)

# ══════════════════════════════════════════════════════════════════════
# 三态 · The three verdicts
# ══════════════════════════════════════════════════════════════════════

#: ✅ 放行 · Proceed.
ALLOW = "allow"
#: ⛔ 拒绝 · Refuse（不执行、留痕；fail-closed 的落点）.
DENY = "deny"
#: ⏳ 要人点头 · Ask a human（P0/P1 审批；不是拒绝，也不是放行）.
APPROVAL = "approval"

VERDICTS: tuple[str, ...] = (ALLOW, DENY, APPROVAL)

# ══════════════════════════════════════════════════════════════════════
# 风险等级 · Risk levels（取值与 ``security.approval.RiskLevel`` 逐字一致）
# ══════════════════════════════════════════════════════════════════════
#
# ⚠️ 这里用**字符串常量**而不是 import 那个枚举：本模块在工具层，被 ``tools/*`` 与
#    ``gateway/status`` 直接依赖，不该为了四个字面量把整个 ``security`` 包拉进来。
#    「两边取值一致」由 :func:`validate` 的姊妹断言守（tests/test_tool_policy.py）。

RISK_READ_ONLY = "read_only"        # 只读：无副作用，直接执行
RISK_SAFE_WRITE = "safe_write"      # 工作区写：默认放行（smart 模式）
RISK_RISKY_WRITE = "risky_write"    # 外部写 / 状态变更：需审批
RISK_DANGEROUS = "dangerous"        # 破坏性：需审批（最强档）

RISK_VALUES: tuple[str, ...] = (
    RISK_READ_ONLY, RISK_SAFE_WRITE, RISK_RISKY_WRITE, RISK_DANGEROUS,
)

# ══════════════════════════════════════════════════════════════════════
# 汇总回合的类别 · Classes inside a summarise turn
# ══════════════════════════════════════════════════════════════════════

CLASS_READ = "read"          # 读：只读、不改状态、不对外发起
CLASS_REPORT = "report"      # 汇报：产出**信息流**（不是动作流）
CLASS_DISPATCH = "dispatch"  # 调度：给自己拥有的、已存在的 Story 派活
CLASS_EXECUTE = "execute"    # 执行：写盘 / 跑命令 / 改状态 —— 本轮一律不给

CLASSES: tuple[str, ...] = (CLASS_READ, CLASS_REPORT, CLASS_DISPATCH, CLASS_EXECUTE)

#: 单动作工具的声明键（工具只有一个动作 ⇒ 用它，而不是编一个假动作名）
SOLE_ACTION = "*"

# ══════════════════════════════════════════════════════════════════════
# 归因码 · Reason codes（回话文案 / 留痕 / 测试按它筛）
# ══════════════════════════════════════════════════════════════════════

#: 工具根本没声明（新增工具忘了登记）· No declaration for this tool.
REASON_UNDECLARED_TOOL = "undeclared-tool"
#: 动作没声明 / 声明与注册表漂移 · No declaration for this action.
REASON_UNDECLARED_ACTION = "undeclared-action"
#: 该动作在汇总回合内不给（声明 ``summary_turn=False``）· Not granted this turn.
REASON_TURN_ACTION = "summary-turn-action"
#: 汇总回合内动作判不出来（缺 ``action`` 这类选动作的参数）· Unresolvable action.
REASON_TURN_UNRESOLVED = "summary-turn-action-unresolved"
#: 调用级规则没满足（出站目标通道 / 调度绑定）· Call-level rule not satisfied.
REASON_TURN_RULE = "summary-turn-call-rule"

#: 声明里允许出现的属性键（多一个 ⇒ 拼错，declare 直接报错）
_ATTR_KEYS: frozenset[str] = frozenset({
    "risk", "approval", "summary_turn", "class", "hint", "turn_rules",
})

#: 审批守卫级别 · Guard levels（与 ``approval.guard`` / ``approval.engine`` 同一套）
APPROVAL_LEVELS: tuple[str, ...] = ("P0", "P1", "P2")
#: 声明为「免审批」时走的守卫级别（P2 = 仅审计、不阻塞、立刻放行）
APPROVAL_FREE = "P2"
#: 判不出来时的兜底级别（**要人点头** —— 不敢替人类说「不用审批」）
APPROVAL_FALLBACK = "P0"

#: 调用级规则（**只在汇总回合内**生效）的名字 → ``"模块:函数"``。
#: 🔴 懒解析：工具层不 import ``flow``（规则住在收窄回合那一侧），避免 tools ↔ flow 的导入环。
_RULE_PROVIDERS: dict[str, tuple[str, str]] = {
    "outbound_target": ("shepherd.flow.summary_mode", "outbound_target_rule"),
    "dispatch_binding": ("shepherd.flow.summary_mode", "dispatch_binding_rule"),
}

# ══════════════════════════════════════════════════════════════════════
# 声明表 · The declaration registry
# ══════════════════════════════════════════════════════════════════════

_DECLARATIONS: dict[str, dict] = {}

#: 工具改名后的兼容别名 · Compatibility aliases after the story → issue rename.
#: 判定时统一折算到声明里的旧名（声明仍只有一份，避免两套动作表漂移）。
TOOL_ALIASES: dict[str, str] = {
    "issue": "story",
    "issue_flow": "story_flow",
    "issue_approval": "story_approval",
    "issue_delete": "story_delete",
    "issue_archive": "story_archive",
}


def canonical_tool(name: str) -> str:
    """把工具别名折算成声明里的规范名 · Resolve a tool alias to its declaration name."""
    key = str(name or "")
    return TOOL_ALIASES.get(key, key)


def declare_alias(alias: str, base_tool: str) -> dict | None:
    """为改名后的工具复制一份声明（动作表同源，避免两套手抄表）."""
    _ensure_loaded()
    with _LOCK:
        base = _DECLARATIONS.get(canonical_tool(base_tool))
        if base is None:
            return None
        clone = {
            **base,
            "tool": str(alias),
            "actions": {k: dict(v) for k, v in (base.get("actions") or {}).items()},
        }
        _DECLARATIONS[str(alias)] = clone
        return clone
_LOCK = threading.RLock()
#: ``_ensure_loaded`` 只尝试一次（防「空表 ⇒ 反复 import」的抖动）
_LOAD_ATTEMPTED = False


def declare(
    *,
    tool: str,
    sole: Mapping[str, Any] | None = None,
    actions: Mapping[str, Mapping[str, Any]] | None = None,
    action_param: str = "action",
    sub_actions: Mapping[str, Mapping[str, Any]] | None = None,
    hint: str = "",
    conditional: bool = False,
) -> dict[str, Any]:
    """造一份**逐动作策略声明**，并登记（工具模块导入时调用）· Declare + register.

    放在工具定义 dict 的 ``"policy"`` 键里 —— 与 ``input_schema`` **同处**，
    于是「加一个动作」与「给这个动作声明策略」在同一处改（同增同减）。

    Args:
        tool: 工具名（**注册名**，与 ``input_schema`` / registry 逐字一致）。
        sole: 单动作工具的策略属性（只读 / 写 / 执行 —— 这个工具只有一个动作）。
        actions: 多动作工具：动作取值 → 策略属性。
        action_param: 选动作的参数名（单动作工具不用给）。
        sub_actions: **二级动作**：外层动作取值 → 它自己的声明
            （如 ``{"owner": {"action_param": "owner_action", "actions": {...}}}``）。
            ⚠️ 二级动作不是洁癖：``owner.view``（读）与 ``owner.transfer``（写）风险不同，
            只按外层 ``owner`` 判 ⇒ ``transfer`` 会被**静默放行** —— 正是本模块要治的病。
        hint: 拒绝文案的归因（如 ``"write-to-disk"``）；比一个笼统的类名更能让模型改道。
        conditional: **条件工具** —— 只在 Profile 的 ``capabilities.allowed_tools``
            显式点名时才装进注册表（``core/loop.py::_apply_allowed_tools``）。
            🔴 它的声明可能在进程里存在、而基座注册表里没有它 —— 那是**设计**，
            不是漂移，故防漂移守卫对这类工具的「声明存在但未注册」不作违规判定。

    Returns:
        写进工具定义的那个声明 dict。

    Raises:
        ValueError: 声明形状/取值不合法（拼错的键、不认识的风险等级、缺 ``summary_turn``）。
            🔴 **导入期就炸**是刻意的：策略写错而**静默生效**是这里最坏的失败方向。
    """
    name = str(tool or "").strip()
    if not name:
        raise ValueError("declare(): tool 不能为空 · tool name is required")

    decl: dict[str, Any] = {
        "tool": name,
        "hint": str(hint or ""),
        "action_param": "" if sole is not None else str(action_param or "action"),
        "actions": {},
        "sub_actions": {},
    }
    if conditional:
        # 条件工具标记（见 validate() 判据 ④）：按 Profile 授予，缺席基座注册表是设计。
        decl["conditional"] = True

    if sole is not None:
        if actions:
            raise ValueError(f"{name}: 单动作工具（sole=）与多动作（actions=）不能同时给")
        decl["actions"][SOLE_ACTION] = _clean_attrs(name, SOLE_ACTION, sole)
    elif actions:
        for act, attrs in actions.items():
            key = str(act or "").strip()
            if not key:
                raise ValueError(f"{name}: 动作名不能为空 · empty action name")
            decl["actions"][key] = _clean_attrs(name, key, attrs)
    else:
        raise ValueError(f"{name}: 必须给 sole= 或 actions=（不允许「没有动作」）")

    for outer, sub in (sub_actions or {}).items():
        outer_key = str(outer or "").strip()
        if outer_key not in decl["actions"]:
            raise ValueError(f"{name}: sub_actions[{outer_key!r}] 的外层动作没有声明")
        if not isinstance(sub, Mapping):
            raise ValueError(f"{name}.{outer_key}: sub_actions 的取值必须是声明 dict")
        sub_param = str(sub.get("action_param") or "").strip()
        sub_map = sub.get("actions") or {}
        if not sub_param or not sub_map:
            raise ValueError(f"{name}.{outer_key}: 二级动作需要 action_param 与 actions")
        decl["sub_actions"][outer_key] = {
            "action_param": sub_param,
            "default": str(sub.get("default") or ""),
            "actions": {
                str(v or "").strip(): _clean_attrs(name, f"{outer_key}.{v}", a)
                for v, a in sub_map.items()
            },
        }

    _register(decl)
    return decl


def _clean_attrs(tool: str, action: str, attrs: Mapping[str, Any]) -> dict[str, Any]:
    """校验并归一化一个动作的属性 · Validate + normalise one action's attributes."""
    if not isinstance(attrs, Mapping):
        raise ValueError(f"{tool}.{action}: 属性必须是 dict")
    unknown = sorted(set(attrs) - _ATTR_KEYS)
    if unknown:
        raise ValueError(
            f"{tool}.{action}: 不认识的属性 {unknown}（可用：{sorted(_ATTR_KEYS)}）"
        )
    risk = str(attrs.get("risk") or "").strip()
    if risk not in RISK_VALUES:
        raise ValueError(f"{tool}.{action}: risk 必须是 {RISK_VALUES} 之一，得到 {risk!r}")
    if "summary_turn" not in attrs:
        # 不给默认值：默认值是「静默放行/静默拒绝」的来源，必须显式写出来
        raise ValueError(f"{tool}.{action}: 必须显式声明 summary_turn（True/False）")
    approval = attrs.get("approval")
    if approval is not None:
        approval = str(approval).strip()
        if approval not in APPROVAL_LEVELS:
            raise ValueError(
                f"{tool}.{action}: approval 必须是 {APPROVAL_LEVELS} 之一或 None，"
                f"得到 {approval!r}"
            )
    cls = str(attrs.get("class") or CLASS_EXECUTE).strip()
    if cls not in CLASSES:
        raise ValueError(f"{tool}.{action}: class 必须是 {CLASSES} 之一，得到 {cls!r}")
    rules = attrs.get("turn_rules") or ()
    if isinstance(rules, str):
        rules = (rules,)
    rules = tuple(str(r) for r in rules)
    for rule in rules:
        if rule not in _RULE_PROVIDERS:
            raise ValueError(
                f"{tool}.{action}: 未登记的调用级规则 {rule!r}"
                f"（可用：{sorted(_RULE_PROVIDERS)}）"
            )
    return {
        "risk": risk,
        "approval": approval,
        "summary_turn": bool(attrs["summary_turn"]),
        "class": cls,
        "hint": str(attrs.get("hint") or "").strip(),
        "turn_rules": rules,
    }


def _register(decl: dict[str, Any]) -> None:
    """把声明写进表（同一工具重复声明 ⇒ 后者覆盖，便于测试注入）· Register."""
    with _LOCK:
        _DECLARATIONS[decl["tool"]] = decl


def _ensure_loaded() -> None:
    """表还是空的 ⇒ 把工具模块导进来（声明在各工具模块导入时登记）.

    ⚠️ 为什么需要它：``gateway/status`` 在**模块导入期**就要用声明算
    ``APPROVAL_TOOLS``，而那时 ``tools`` 包可能还没被导入。这里做一次性补救，
    让「谁先 import 谁后 import」不影响判定结果（判定绝不依赖导入顺序）。
    """
    global _LOAD_ATTEMPTED
    if _DECLARATIONS or _LOAD_ATTEMPTED:
        return
    _LOAD_ATTEMPTED = True
    try:
        importlib.import_module("shepherd.tools")
    except Exception as exc:  # noqa: BLE001 - 导入失败 ⇒ 保持空表（判定一律 fail-closed）
        logger.error("工具策略声明表装载失败（判定将 fail-closed）: %s", exc)
        print(f"[tool-policy] ⚠️ declaration load failed: {exc}", file=sys.stderr, flush=True)


def declaration(tool: str) -> dict | None:
    """取某个工具的声明（没有 ⇒ ``None``）· The declaration for one tool."""
    _ensure_loaded()
    with _LOCK:
        return _DECLARATIONS.get(str(tool or "")) or _DECLARATIONS.get(canonical_tool(tool))


def declarations() -> dict[str, dict]:
    """全部声明（只读快照）· All declarations."""
    _ensure_loaded()
    with _LOCK:
        return dict(_DECLARATIONS)


def clear_declarations() -> None:
    """清空声明表（**只为测试**：注入假声明后复位）· Reset（tests only）."""
    with _LOCK:
        _DECLARATIONS.clear()


# ══════════════════════════════════════════════════════════════════════
# 判定 · The judgement
# ══════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class Decision:
    """一次「工具 × 动作」判定的完整结果 · One judgement, with attribution."""

    verdict: str
    tool: str = ""
    action: str = ""
    path: str = ""
    reason: str = ""
    risk: str = ""
    approval: str | None = None
    summary_turn: bool | None = None

    def allowed(self) -> bool:
        return self.verdict == ALLOW

    def denied(self) -> bool:
        return self.verdict == DENY


@dataclass(frozen=True)
class _Resolved:
    """解析出来的动作 · A resolved action."""

    attrs: dict[str, Any]
    action: str          # 外层动作（单动作工具 ⇒ SOLE_ACTION）
    path: str            # 带二级动作的可读路径（如 ``story.owner.transfer``）
    sub: str = ""
    unresolved: str = ""  # 非空 ⇒ 判不出来（fail-closed 的归因）


def _actions_of(decl: Mapping[str, Any]) -> dict[str, dict]:
    return dict(decl.get("actions") or {})


def _sub_of(decl: Mapping[str, Any], outer: str) -> Mapping[str, Any]:
    return dict(decl.get("sub_actions") or {}).get(str(outer or "")) or {}


def resolve(tool: str, action: Any = None, params: Any = None) -> _Resolved | None:
    """把（工具 + 动作 + 参数）解析成**声明里的那个动作** · Resolve the action.

    ``action`` 省略时从 ``params`` 里按声明登记的 ``action_param`` 取（与工具自己的
    选动作方式同源）；二级动作同理（``story`` 的 ``owner_action``）。

    Returns:
        ``None`` = 工具没有声明；``_Resolved.unresolved`` 非空 = 动作判不出来。
    """
    decl = declaration(tool)
    if decl is None:
        return None
    actions = _actions_of(decl)
    param = str(decl.get("action_param") or "")

    if param:
        value = action if action is not None else (params or {}).get(param)
        value = str(value or "").strip()
        if not value:
            return _Resolved(
                attrs={}, action="", path=str(tool or ""),
                unresolved=REASON_TURN_UNRESOLVED,
            )
        attrs = actions.get(value)
        if attrs is None:
            return _Resolved(
                attrs={}, action=value, path=f"{tool}.{value}",
                unresolved=REASON_UNDECLARED_ACTION,
            )
    else:
        value = SOLE_ACTION
        attrs = actions.get(SOLE_ACTION)
        if attrs is None:  # pragma: no cover - declare() 保证存在
            return _Resolved(
                attrs={}, action="", path=str(tool or ""),
                unresolved=REASON_UNDECLARED_ACTION,
            )

    path = str(tool or "") if value == SOLE_ACTION else f"{tool}.{value}"
    sub_decl = _sub_of(decl, value)
    if sub_decl:
        sub_param = str(sub_decl.get("action_param") or "")
        sub_value = (params or {}).get(sub_param)
        if sub_value is None:
            sub_value = sub_decl.get("default") or ""
        sub_value = str(sub_value or "").strip()
        sub_actions = dict(sub_decl.get("actions") or {})
        if not sub_value:
            return _Resolved(
                attrs={}, action=value, path=path, unresolved=REASON_TURN_UNRESOLVED,
            )
        sub_attrs = sub_actions.get(sub_value)
        if sub_attrs is None:
            return _Resolved(
                attrs={}, action=value, path=f"{path}.{sub_value}",
                sub=sub_value, unresolved=REASON_UNDECLARED_ACTION,
            )
        return _Resolved(
            attrs=dict(sub_attrs), action=value, path=f"{path}.{sub_value}", sub=sub_value,
        )
    return _Resolved(attrs=dict(attrs), action=value, path=path)


def _call_rule(name: str) -> Callable[[str, Any], tuple[bool, str]] | None:
    """取一条调用级规则（懒解析 ``"模块:函数"``）· Get a call-level rule, lazily."""
    spec = _RULE_PROVIDERS.get(str(name or ""))
    if spec is None:
        return None
    try:
        module = importlib.import_module(spec[0])
        return getattr(module, spec[1])
    except Exception as exc:  # noqa: BLE001 - 取不到 ⇒ 调用方按 fail-closed 处理
        logger.error("调用级规则取不到（%s）: %s", name, exc)
        return None


def _warn(text: str) -> None:
    """策略层的告警（**绝不静默**）· Policy-layer warning, never silent."""
    logger.error("%s", text)
    print(f"[tool-policy] ⚠️ {text}", file=sys.stderr, flush=True)


def judge(
    tool: str,
    action: Any = None,
    params: Any = None,
    *,
    summary_turn: bool = False,
) -> Decision:
    """三态判定的**完整形态**（带归因）· The full judgement → :class:`Decision`.

    判定顺序（**不可换**）：

      ① 工具/动作**没有声明** ⇒ ``deny`` + 报错（fail-closed）
      ② 汇总回合内：动作声明 ``summary_turn=False`` ⇒ ``deny``（:data:`REASON_TURN_ACTION`）
      ③ 汇总回合内：动作挂的调用级规则没满足 ⇒ ``deny``（规则自己的归因码）
      ④ 声明要审批（``approval`` 非空）⇒ ``approval``
      ⑤ 其余 ⇒ ``allow``
    """
    name = str(tool or "")
    resolved = resolve(name, action, params)
    if resolved is None:
        _warn(
            f"工具 {name!r} 没有声明策略（fail-closed ⇒ 拒绝）· "
            f"no policy declaration for tool {name!r}"
        )
        return Decision(
            verdict=DENY, tool=name, action=str(action or ""), path=name,
            reason=REASON_UNDECLARED_TOOL,
        )
    if resolved.unresolved:
        reason = resolved.unresolved
        if reason == REASON_UNDECLARED_ACTION:
            _warn(
                f"工具 {name!r} 的动作 {resolved.path!r} 没有声明"
                f"（fail-closed ⇒ 拒绝）· undeclared action"
            )
        return Decision(
            verdict=DENY, tool=name, action=resolved.action, path=resolved.path,
            reason=reason,
        )

    attrs = resolved.attrs
    base = Decision(
        verdict=ALLOW, tool=name, action=resolved.action, path=resolved.path,
        risk=str(attrs.get("risk") or ""), approval=attrs.get("approval"),
        summary_turn=bool(attrs.get("summary_turn")),
    )

    if summary_turn:
        if not attrs.get("summary_turn"):
            return replace(base, verdict=DENY, reason=REASON_TURN_ACTION)
        for rule_name in tuple(attrs.get("turn_rules") or ()):
            rule = _call_rule(rule_name)
            if rule is None:
                return replace(base, verdict=DENY, reason=REASON_TURN_RULE)
            try:
                ok, reason = rule(name, params)
            except Exception as exc:  # noqa: BLE001 - 规则坏掉 ⇒ 拒（fail-closed）
                _warn(f"调用级规则 {rule_name} 在 {resolved.path!r} 上炸了: {exc}")
                ok, reason = False, REASON_TURN_RULE
            if not ok:
                return replace(
                    base, verdict=DENY, reason=str(reason or REASON_TURN_RULE),
                )

    if attrs.get("approval"):
        return replace(base, verdict=APPROVAL, reason=str(attrs["approval"]))
    return base


def decide(
    tool: str, action: Any = None, params: Any = None, *, summary_turn: bool = False,
) -> str:
    """**统一判定入口**：吃「工具 + 动作（+ 参数）」吐三态 · The single entry.

    Returns:
        :data:`ALLOW` / :data:`DENY` / :data:`APPROVAL` 之一。
    """
    return judge(tool, action, params, summary_turn=summary_turn).verdict


# ══════════════════════════════════════════════════════════════════════
# 消费者用的访问器 · Accessors for the four consumers
# ══════════════════════════════════════════════════════════════════════


def _iter_actions(decl: Mapping[str, Any]) -> Iterable[tuple[str, str, dict[str, Any]]]:
    """遍历声明的全部动作（含二级动作）· Yield ``(action, path, attrs)``."""
    tool = str(decl.get("tool") or "")
    param = str(decl.get("action_param") or "")
    for act, attrs in _actions_of(decl).items():
        yield act, (tool if not param else f"{tool}.{act}"), attrs
        for sub_value, sub_attrs in (dict(_sub_of(decl, act).get("actions") or {})).items():
            yield act, f"{tool}.{act}.{sub_value}", sub_attrs


def _matches(decl: Mapping[str, Any], action: Any = None) -> list[tuple[str, str, dict]]:
    """声明的动作集合（给了 ``action`` ⇒ 只看这个动作及其二级动作）."""
    rows = list(_iter_actions(decl))
    want = str(action or "").strip()
    if not want:
        return rows
    return [row for row in rows if row[0] == want]


def _first_allowed(decl: Mapping[str, Any], action: Any = None) -> dict[str, Any] | None:
    rows = _matches(decl, action)
    for _act, _path, attrs in rows:
        if attrs.get("summary_turn"):
            return attrs
    return None


def summary_turn_allows(tool: str, action: Any = None, params: Any = None) -> bool:
    """汇总回合内**这个动作**是否放行（名字级 / 动作级都能问）· Granted this turn?

    🔴 **必须吃 ``params``**：二级动作（如 ``story.owner.transfer``）的风险与
    「本轮给不给」都挂在**内层** ``owner_action`` 上 —— 只看外层 ``owner`` 就答
    「能用」，等于把 transfer **静默放行**（正是本模块要治的病）。
    """
    decl = declaration(tool)
    if decl is None:
        return False  # fail-closed：没声明 ⇒ 不给
    if action is None and params is None:
        # 名字级问法（无动作）：只要**有任一动作**在本轮可用，工具就该可见
        return _first_allowed(decl) is not None
    resolved = resolve(tool, action, params)
    if resolved is None or resolved.unresolved:
        # 动作判不出来 ⇒ **不给**（fail-closed）；这里绝不回落到「有任一动作可用」
        #   —— 那会把「判不出来」变成「挑一个能用的放行」。
        return False
    return bool(resolved.attrs.get("summary_turn"))


def summary_turn_allows_any(tool: str) -> bool:
    """名字级：这个工具**还有动作**能在汇总回合里用吗 · Any action granted?"""
    return summary_turn_allows(tool)


def summary_turn_denies(tool: str, action: Any = None, params: Any = None) -> bool:
    """名字级 / 动作级的否定问法（读起来更像判据本身）· Denied this turn?"""
    return not summary_turn_allows(tool, action, params)


def _tools_matching(pred: Callable[[dict[str, Any]], bool]) -> frozenset[str]:
    return frozenset(
        name for name, decl in declarations().items() if pred(dict(decl))
    )


def summary_allowed_tools() -> frozenset[str]:
    """**部分或全部**动作在汇总回合可用的工具 · Tools visible in a summarise turn."""
    return _tools_matching(lambda decl: _first_allowed(decl) is not None)


def execution_tools() -> frozenset[str]:
    """**全部**动作在汇总回合都不可用的工具 · Tools fully narrowed in the turn."""
    return _tools_matching(lambda decl: _first_allowed(decl) is None)


def tools_with_class(cls: str) -> frozenset[str]:
    """哪些工具**有**这个类别的动作（读 / 汇报 / 调度 / 执行）· Tools with a class."""
    want = str(cls or "")
    return _tools_matching(
        lambda decl: any(a.get("class") == want for _act, _p, a in _iter_actions(decl))
    )


def dispatch_tools() -> frozenset[str]:
    """调度类工具 · Dispatch-class tools（本体的活，但必须绑定自有 Story）."""
    return tools_with_class(CLASS_DISPATCH)


def tool_category(tool: str, action: Any = None, params: Any = None) -> str:
    """拒绝文案的归因 · Category for the refusal message.

    优先级：① 解析出的动作是**读 / 汇报 / 调度**且本轮放行 ⇒ 用类别名
    （``read`` / ``report`` / ``dispatch``）② 声明登记的具体归因（``hint``，如
    ``write-to-disk`` —— 比笼统的类名更能让模型改道）③ 动作的类别名 ④ ``narrowed``
    （没声明 / 认不出 —— fail-closed 的未知类）。

    ⚠️ **名字级问法**（没给动作 / 动作判不出来）走另一条链：先看「本轮还有什么动作
    可用」，用**那个动作的类别**答（那才是这条工具在本轮里的角色 —— 例如
    ``story_flow`` 名字级问法的答案是 ``dispatch``，因为本轮放行的是 advance /
    complete），再看工具级 ``hint``。顺序不能反：反了就会把「本轮放行调度」的工具
    报成一句笼统的 ``report-or-dispatch``，模型据此改道的方向就模糊了。
    """
    decl = declaration(tool)
    if decl is None:
        return "narrowed"
    resolved = resolve(tool, action, params)
    if resolved is not None and not resolved.unresolved:
        attrs = resolved.attrs
        cls = str(attrs.get("class") or CLASS_EXECUTE)
        if cls in (CLASS_READ, CLASS_REPORT, CLASS_DISPATCH) and attrs.get("summary_turn"):
            return cls
        if attrs.get("hint"):
            return str(attrs["hint"])
        if cls in (CLASS_READ, CLASS_REPORT, CLASS_DISPATCH):
            return cls
        # ② 已知但本轮被禁的动作（如 ``story_flow.progress``）：归因落到**工具级 hint**
        #    （``report-or-dispatch``）—— 它比「execute」更准确地告诉模型「这条工具
        #    本轮还剩什么能用」，也不会错报成调度类。
        if decl.get("hint"):
            return str(decl["hint"])
        return cls
    # ── 名字级 / 判不出动作：先答「本轮的角色」，再答「工具级归因」──────
    allowed_attrs = _first_allowed(decl)
    if allowed_attrs is not None:
        cls = str(allowed_attrs.get("class") or CLASS_EXECUTE)
        if cls in (CLASS_READ, CLASS_REPORT, CLASS_DISPATCH):
            return cls
    if decl.get("hint"):
        return str(decl["hint"])
    if allowed_attrs is not None:
        return str(allowed_attrs.get("class") or CLASS_EXECUTE)
    return "execute"


def declared_not_registered(registered: Iterable[str]) -> set[str]:
    """声明里的工具名**在注册表里不存在** · Declared but not registered.

    🔴 与「白名单漂移」同一类事故：声明（人写）与注册表（代码）一旦漂移，失败方向
    是**静默**的 —— 声明里的名字永远不会被调用，而真工具可能因为漏声明被 fail-closed
    挡在门外。⇒ 把它变成**可断言的事实**（测试 / 取证脚本直接调）。
    """
    known = {str(n) for n in registered}
    return {name for name in declarations() if name not in known}


def declared_actions(tool: str) -> dict[str, dict[str, Any]]:
    """某工具声明的动作集合（含二级动作的可读路径）· Declared actions by path."""
    decl = declaration(tool)
    if decl is None:
        return {}
    return {path: attrs for _act, path, attrs in _iter_actions(decl)}


def declared_risk(tool: str, action: Any = None, params: Any = None) -> str | None:
    """风险等级（声明驱动）· Risk level from the declaration（``None`` = 没声明）."""
    resolved = resolve(tool, action, params)
    if resolved is None or resolved.unresolved:
        return None
    return str(resolved.attrs.get("risk") or "") or None


def audit_risk(tool: str, action: Any = None, params: Any = None) -> str:
    """审计用风险等级：声明说了算，判不出来 ⇒ ``unknown``（**不是**「安全」）."""
    return declared_risk(tool, action, params) or "unknown"


def approval_required(tool: str, action: Any = None, params: Any = None) -> bool:
    """这个动作要不要**人点头** · Does this action need a human?

    🔴 fail-closed：判不出来（工具/动作没声明）⇒ ``True``（**要审批**）——
       在审批这条线上，「不知道」必须落到「问人」，绝不能落到「不问」。
    """
    resolved = resolve(tool, action, params)
    if resolved is None or resolved.unresolved:
        _warn(
            f"审批判定：{tool!r} 的动作 {str(action or SOLE_ACTION)!r} 没有声明 ⇒ "
            f"按「需要审批」处理（fail-closed）"
        )
        return True
    return bool(resolved.attrs.get("approval"))


def approval_level(
    tool: str,
    action: Any = None,
    params: Any = None,
    *,
    free: str = APPROVAL_FREE,
) -> str:
    """审批守卫级别 · The guard level for this action（P0/P1/P2）.

    声明给了 ``approval`` ⇒ 用声明的那一档（``P0`` / ``P1``）；
    声明说免审批（``approval=None``）⇒ :data:`APPROVAL_FREE`（``P2`` = 仅审计、不阻塞）；
    **判不出来 ⇒** :data:`APPROVAL_FALLBACK`（``P0`` = 发卡等人）。
    """
    resolved = resolve(tool, action, params)
    if resolved is None or resolved.unresolved:
        _warn(
            f"审批级别判定：{tool!r} 没有声明 ⇒ 按 {APPROVAL_FALLBACK} 处理（fail-closed）"
        )
        return APPROVAL_FALLBACK
    declared = resolved.attrs.get("approval")
    return str(declared) if declared else str(free)


def approval_level_any(
    tool: str, *, free: str = APPROVAL_FREE, fallback: str = APPROVAL_FALLBACK,
) -> str:
    """**工具级**审批级别（给「闸门在工具层、当时分不出动作」的调用点）· Tool-level level.

    适用场景：``story_archive`` 的 archive / reopen **共用同一条申请路径**，
    申请时手里没有「这一次是哪个动作」这个值。此时按**全部动作**投影：

      · 全部动作都要审批 ⇒ 用它们那一档（不一致时取**最严**的一档 —— ``P0`` 最严）
      · 全部动作都不要审批 ⇒ :data:`APPROVAL_FREE`（``P2``：仅审计、不阻塞）
      · **混合**（一部分要、一部分不要）⇒ 分不出 ⇒ :data:`APPROVAL_FALLBACK`
        （``P0``：要人点头 —— fail-closed；同时报错，提醒改用动作级问法）
      · 工具没声明 / 没有动作 ⇒ ``P0``（fail-closed）
    """
    decl = declaration(tool)
    if decl is None or not _iter_actions(decl):
        _warn(f"审批级别判定：{tool!r} 没有声明 ⇒ 按 {fallback} 处理（fail-closed）")
        return str(fallback)
    levels = [a.get("approval") for _act, _p, a in _iter_actions(decl)]
    if all(levels):
        return sorted({str(lv) for lv in levels})[0]  # P0 < P1 < P2：字典序 = 严度序
    if not any(levels):
        return str(free)
    _warn(
        f"审批级别判定：{tool!r} 各动作的审批档不一致（混合）⇒ 按 {fallback} 处理；"
        f"混合工具请改用动作级问法 approval_level(tool, action=…)"
    )
    return str(fallback)


def approval_tools() -> frozenset[str]:
    """**每个动作都要审批**的工具 · Tools whose every action needs a human.

    ⚠️ 这是**工具级**投影（播报可见性用它）：混合工具（如 ``cron`` —— 只有
    ``remove`` 要审批）**不进**这个集合。「哪些动作要审批」一律问
    :func:`approval_required`（动作级真源），别用这个集合代替。
    """
    return _tools_matching(
        lambda decl: bool(_iter_actions(decl))
        and all(bool(a.get("approval")) for _act, _p, a in _iter_actions(decl))
    )


# ══════════════════════════════════════════════════════════════════════
# 防漂移守卫 · The drift guard（必须会咬人）
# ══════════════════════════════════════════════════════════════════════


def schema_actions(tool_def: Mapping[str, Any], decl: Mapping[str, Any]) -> set[str]:
    """从工具定义（``input_schema``）里**现场解析**出它真实暴露的动作集合.

    与声明**互不为源**：声明是人写的，动作面是 schema 里的 ``enum``（模型能看见的那个）。
    两边一比对才知道有没有漂移。

    ⚠️ 历史事故（``flow/summary_mode.py`` 的血泪教训）：白名单里曾写着 ``story_phase``
    —— 那是**文件名**，注册名是 ``story_advance`` / ``story_compile``。字面量写错 ⇒
    失败方向**静默**（该放行的被挡在门外，而拒绝文案还把它当「可用」列给模型）。
    ⇒ 本函数把「漂移」变成可断言的失败。
    """
    schema = (tool_def or {}).get("input_schema") or {}
    props = schema.get("properties") or {}
    name = canonical_tool(str((tool_def or {}).get("name") or decl.get("tool") or ""))
    param = str(decl.get("action_param") or "")
    out: set[str] = set()
    if not param:
        # 单动作工具：路径就是**工具名本身**（没有假动作名 —— 与声明同形）
        return {name}
    for act in _enum_of(props.get(param)):
        out.add(f"{name}.{act}")
        sub_param = str(_sub_of(decl, act).get("action_param") or "")
        if sub_param:
            for sub_value in _enum_of(props.get(sub_param)):
                out.add(f"{name}.{act}.{sub_value}")
    return out


def _enum_of(prop: Any) -> list[str]:
    if not isinstance(prop, Mapping):
        return []
    return [str(v).strip() for v in (prop.get("enum") or []) if str(v).strip()]


def _schema_default(tool_def: Mapping[str, Any], param: str) -> str:
    """工具 schema 里某个选动作参数的默认值（没有 ⇒ 空串）· Schema default."""
    props = ((tool_def or {}).get("input_schema") or {}).get("properties") or {}
    prop = props.get(str(param or ""))
    if not isinstance(prop, Mapping):
        return ""
    return str(prop.get("default") or "").strip()


# ══════════════════════════════════════════════════════════════════════
# 注册期硬校验 + 默认可见性 · Registration gate & default visibility
# ══════════════════════════════════════════════════════════════════════


def _risk_of(attrs: Any) -> str:
    """一个动作声明里的风险档（读不出来 ⇒ ``""``）· Risk of one action, if readable."""
    if not isinstance(attrs, Mapping):
        return ""
    return str(attrs.get("risk") or "").strip()


def declared_risks(decl: Any) -> list[tuple[str, str]]:
    """声明里的全部 ``(动作路径, risk)``（含二级动作）· All declared risks.

    读不出来（不是 dict / 形状坏）⇒ 返回空列表 —— 调用方按 fail-closed 处理。
    """
    if not isinstance(decl, Mapping):
        return []
    try:
        return [(path, _risk_of(attrs)) for _act, path, attrs in _iter_actions(decl)]
    except Exception:  # noqa: BLE001 - 坏声明按「读不出来」处理，绝不猜
        return []


def registration_problem(tool_def: Any) -> str | None:
    """注册期硬校验：这个工具**能不能**进注册表 · Registration gate → problem or None.

    🔴 **fail closed**：工具必须带 ``policy`` 声明，且每个动作（含二级动作）的
       ``risk`` ∈ :data:`RISK_VALUES`。缺失 / 非法 ⇒ 调用方**拒绝注册并抛错**。

    为什么这一条比任何名单都重要：名单可以腐坏（写完那天起就不再收录新工具），
    注册入口不能放水。改动前的失败方向是**静默扩权** —— 一个忘了写风险的写盘工具
    照样被装进注册表，而「它是只读的」这件事没有任何人说过；判不出来的调用在
    执行期只会被当成「没风险」。注册期就炸，是唯一能让缺口**在装配时**暴露的位置。

    Args:
        tool_def: 待注册的工具定义（``name`` / ``description`` / ``input_schema`` /
            ``handler`` / ``policy``）。

    Returns:
        ``None`` = 可以注册；否则是一句给人看的问题描述（含工具名与缺失项）。
    """
    if not isinstance(tool_def, Mapping):
        return f"工具定义必须是 dict（拿到 {type(tool_def).__name__}）"
    name = str(tool_def.get("name") or "").strip()
    if not name:
        return "工具定义没有 name"
    decl = tool_def.get("policy")
    if not isinstance(decl, Mapping):
        return (
            f"{name}: 没有 ``policy`` 策略声明"
            "（新增工具必须用 tool_policy.declare() 声明每个动作的 risk）"
        )
    risks = declared_risks(decl)
    if not risks:
        return f"{name}: 策略声明里没有任何可读的动作（声明形状坏了）"
    bad = [(path, risk) for path, risk in risks if risk not in RISK_VALUES]
    if bad:
        detail = ", ".join(f"{path}={risk or '(空)'}" for path, risk in bad)
        return f"{name}: 动作风险档位非法（必须是 {RISK_VALUES} 之一）：{detail}"
    return None


def default_hidden(tool_def: Mapping[str, Any]) -> bool:
    """这个工具**默认**可见吗（按风险档）· Visible by default? — decided by risk.

    判据（唯一真源 = 工具自己的声明，**不是**任何 Profile 名单）：

      - 含任一 ``read_only`` / ``safe_write`` / ``risky_write`` 动作 ⇒ **默认可见**
        （可见 ≠ 可执行：risky / dangerous 仍走动作级审批）
      - **全部动作都是 ``dangerous``** ⇒ **默认不可见**，要 Profile 显式
        ``capabilities.enabled_tools`` 点名才给

    🔴 读不出来（没有声明 / 形状坏 / 零动作）⇒ 也判「不可见」：注册入口已经
       fail-closed 拒掉这类工具，真走到这里说明有代码绕过了注册入口 —— 宁可少给，
       也不替它说「没风险」。
    """
    risks = [risk for _path, risk in declared_risks((tool_def or {}).get("policy"))]
    if not risks:
        return True
    return all(risk == RISK_DANGEROUS for risk in risks)


def validate(tool_defs: Iterable[Mapping[str, Any]]) -> list[str]:
    """防漂移守卫 · The drift guard → 违规清单（空 = 一致）.

    五条判据（**两个方向都查**）：

      ① 工具**没有声明**策略 ⇒ 违规（它的调用会被 fail-closed 拒掉，且没人知道为什么）
      ② 声明里的动作**不是真动作**（schema 的 enum 里没有）⇒ 违规
      ③ schema 里的动作**没有声明** ⇒ 违规（新增动作必须当批声明 —— 这就是「同增同减」）
      ④ 声明里的工具**根本没注册** ⇒ 违规（例外：``conditional=True`` 的**条件工具**
         —— 见 :func:`declare`，它们按 Profile 白名单授予，缺席基座注册表是设计）
      ⑤ 二级动作的 ``default`` 与 schema 的 ``default`` 不一致 ⇒ 违规
         （**同源**：判据与实现各写一份默认值，差一个字符就是「静默判错动作」）

    ⚠️ 守卫是**事实**，不是注释：测试与取证脚本都调它（``tests/test_tool_policy.py``
    里有一条「人为造错必须被检出」的判据）。

    Args:
        tool_defs: 工具定义（含 ``policy`` 键）。多注册表的仓库把**全部**注册表的
            定义一起传进来 —— 否则「声明存在但注册表里没有」那一档会误报。
    """
    problems: list[str] = []
    seen: set[str] = set()
    for tool_def in tool_defs or ():
        name = str((tool_def or {}).get("name") or "")
        if not name:
            problems.append("<无名工具>: 注册表里有一条没有 name 的工具定义")
            continue
        seen.add(name)
        alias_of = str((tool_def or {}).get("alias_of") or "").strip()
        if alias_of:
            # 别名工具只复用规范工具的动作面，不重复声明策略。
            if declaration(alias_of) is None:
                problems.append(f"{name}: 别名指向未声明的工具 {alias_of!r}")
            continue
        decl = (tool_def or {}).get("policy")
        if not isinstance(decl, Mapping):
            problems.append(f"{name}: 没有声明策略（fail-closed ⇒ 该工具的调用一律被拒）")
            continue
        declared = {path for _act, path, _attrs in _iter_actions(decl)}
        actual = set(schema_actions(tool_def, decl))
        for extra in sorted(declared - actual):
            problems.append(f"{name}: 声明了**未注册**的动作 {extra!r}（schema 里没有）")
        for missing in sorted(actual - declared):
            problems.append(f"{name}: 动作 {missing!r} **没有声明**（新增动作必须当批声明）")
        for outer, sub in (decl.get("sub_actions") or {}).items():
            sub_param = str((sub or {}).get("action_param") or "")
            want = str((sub or {}).get("default") or "").strip()
            have = _schema_default(tool_def, sub_param)
            if have and want != have:
                problems.append(
                    f"{name}.{outer}: 二级动作默认值 {want!r} 与 schema 的 {have!r} 不一致"
                    "（判据必须与实现同源）"
                )
    decls = declarations()
    for name in sorted(decls):
        if name in seen:
            continue
        if (decls.get(name) or {}).get("conditional"):
            # ④ 的例外：**条件工具**（``declare(conditional=True)``）只在 Profile 白名单
            # 点名时才注册（``core/loop.py::_apply_allowed_tools``）⇒ 它的声明先于注册
            # 出现在进程里是**设计**。这里静默跳过不算放水：它的调用与否由装配决定，
            # 「忘了注册」表现为「该 Profile 没有这个工具」，而不是一条被放行的漂移。
            continue
        problems.append(f"{name}: 声明存在，但注册表里没有这个工具")
    return problems


def report_drift(tool_defs: Iterable[Mapping[str, Any]]) -> list[str]:
    """跑守卫并把违规**大声报出来** · Run the guard and shout about violations.

    守卫**只在测试里跑**等于没跑：漂移的失败方向是**静默的**（真工具被 fail-closed
    挡在门外，没人知道为什么；拒绝文案还会把一个不存在的名字当「本轮可用」列给模型）。
    ⇒ 生产路径也在装配注册表时跑一遍（``core.loop._build_registry``）。

    🔴 两条纪律：

      - **不静默**：每一处违规都走 :func:`_warn`（``logger.error`` + ``stderr``）。
      - **不抛异常**：一个漏声明的工具应当**被拒**，而不是让整个网关起不来
        （fail-closed 的落点已经在那条调用上，没必要升级成全局故障）。

    Returns:
        违规清单（空 = 一致）。调用方若要「咬人」，拿它断言即可。
    """
    problems = validate(tool_defs)
    for problem in problems:
        _warn(f"策略声明漂移: {problem}")
    if problems:
        _warn(
            f"策略声明与注册表漂移 {len(problems)} 处 —— 漂移方向的调用一律 fail-closed"
            f"（拒绝），请补齐 tools/*.py 的 \"policy\" 声明 · "
            f"{len(problems)} policy drift(s); drifted calls are denied"
        )
    return problems
