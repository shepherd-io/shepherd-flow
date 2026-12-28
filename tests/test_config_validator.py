"""config_validator 单测 — 轮次边界与「过高」告警阈值。

这些断言固定「默认轮次 120」相关的假设，防止默认值调整后阈值/边界漂移：
- 合法区间边界 [MAX_TURNS_MIN, MAX_TURNS_MAX] = [1, 200]
- 越界 / 类型非法 → error（VALUE_INVALID）
- 「轮次过高」告警由内置默认推导：默认值本身不告警，高于默认才告警
"""

from __future__ import annotations

from shepherd.config_loader import DEFAULT_CONFIG, DEFAULT_MAX_TURNS
from shepherd.config_validator import (
    CAPABILITY_DOMAINS_INVALID_CODE,
    MAX_TURNS_MAX,
    MAX_TURNS_MIN,
    MAX_TURNS_WARN_ABOVE,
    validate_config,
)


def _cfg(max_turns=None, with_runtime: bool = True) -> dict:
    """构造一份「除 max_turns 外全部合法」的配置。"""
    cfg: dict = {
        "profile": {"id": "tester", "name": "Tester"},
        "model": {"default": "m1", "api_key_env": "TEST_KEY"},
        "deployment": {"gateway_mode": "shared"},
        "security": {"approval_mode": "smart"},
    }
    if with_runtime:
        cfg["runtime"] = {}
        if max_turns is not None:
            cfg["runtime"]["max_turns"] = max_turns
    return cfg


def _max_turns_issues(cfg: dict) -> list:
    """只取 runtime.max_turns 相关条目（其它字段的告警不干扰本用例）。"""
    return [e for e in validate_config(cfg) if e.path == "runtime.max_turns"]


# ── 常量与内置默认的关系 ──────────────────────────────────

def test_warn_threshold_tracks_builtin_default():
    """告警阈值必须由内置默认推导 —— 默认 60 时阈值即 60。

    旧实现固定 >50：默认值放宽到 60 后会把默认配置本身判为「较高」，
    导致所有未显式配置的 Profile 误报。
    """
    assert MAX_TURNS_WARN_ABOVE == DEFAULT_MAX_TURNS
    assert DEFAULT_MAX_TURNS == DEFAULT_CONFIG["runtime"]["max_turns"]
    assert MAX_TURNS_MIN < DEFAULT_MAX_TURNS <= MAX_TURNS_MAX
    assert DEFAULT_MAX_TURNS <= MAX_TURNS_WARN_ABOVE


# ── 边界：合法区间 ────────────────────────────────────────

def test_min_and_max_bounds_are_valid():
    """1 与 100 都是合法值（无 error）。"""
    for value in (MAX_TURNS_MIN, MAX_TURNS_MAX):
        issues = _max_turns_issues(_cfg(value))
        assert [e for e in issues if e.severity == "error"] == [], value


def test_below_min_and_above_max_rejected():
    """越界值仍报错（0 与 101）。"""
    for value in (MAX_TURNS_MIN - 1, MAX_TURNS_MAX + 1):
        issues = _max_turns_issues(_cfg(value))
        errors = [e for e in issues if e.severity == "error"]
        assert errors, value
        assert errors[0].code == "VALUE_INVALID"


def test_non_int_rejected():
    """类型非法（字符串 / 浮点）仍报错。

    注：布尔不在用例内 —— Python 里 ``bool`` 是 ``int`` 子类，``isinstance(True, int)``
    为真，故 ``max_turns: true`` 会被当作 1 接受。这是既有行为，本次不改（不属本任务范围）。
    """
    for value in ("sixty", 6.5):
        issues = _max_turns_issues(_cfg(value))
        assert [e for e in issues if e.severity == "error"], value


def test_absent_max_turns_is_not_an_error():
    """未配置 max_turns 不属于校验错误（由内置默认兜底）。"""
    assert [e for e in _max_turns_issues(_cfg()) if e.severity == "error"] == []
    assert _max_turns_issues(_cfg(with_runtime=False)) == []


# ── 告警：高于内置默认才提示 ──────────────────────────────

def test_default_value_does_not_warn():
    """默认值本身不是异常配置 —— 不产生 RESOURCE_WARNING。"""
    assert _max_turns_issues(_cfg(DEFAULT_MAX_TURNS)) == []


def test_above_default_warns():
    """显式高于默认才提示 token 风险。"""
    issues = _max_turns_issues(_cfg(DEFAULT_MAX_TURNS + 1))
    assert len(issues) == 1
    assert issues[0].severity == "warning"
    assert issues[0].code == "RESOURCE_WARNING"
    assert str(DEFAULT_MAX_TURNS) in issues[0].message


# ── 工具空转守卫阈值（runtime.tool_loop_guardrails）────────────────────

#: 守卫阈值这一档自己的错误码。
#: ``runtime.tool_loop_guardrails.*`` **尚未登记进 ``CONFIG_SCHEMA``**（框架侧的
#: schema 覆盖缺口，已记进未知键 baseline，另有跟进卡），所以这里只取守卫规则
#: 自己报的码 —— 未知键那一档由 ``tests/test_config_unknown_keys.py`` 单独守，
#: 两档互不冒充（否则「守卫取值合法」与「schema 认不认得这组键」会被混成一条断言）。
_GUARD_RULE_CODES = {"VALUE_INVALID", "TYPE_INVALID"}


def _guard_issues(guard: dict) -> list:
    cfg = _cfg()
    cfg["runtime"]["tool_loop_guardrails"] = guard
    return [e for e in validate_config(cfg)
            if e.path.startswith("runtime.tool_loop_guardrails")
            and e.code in _GUARD_RULE_CODES]


def test_guard_defaults_absent_ok():
    assert _guard_issues({}) == []


def test_guard_valid_block_ok():
    assert _guard_issues({
        "remind_at": [3, 5],
        "block_after_consecutive": 8,
        "halt_after_consecutive": 12,
    }) == []


def test_guard_wrong_type_rejected():
    issues = _guard_issues({"remind_at": "3,5"})
    assert any(e.severity == "error" for e in issues)


def test_guard_order_violation_rejected():
    issues = _guard_issues({"block_after_total": 14, "halt_after_total": 10})
    assert any(e.severity == "error" for e in issues)


# ── 工具可见性：两张例外表的一致性 ────────────────────────────

def _visibility_issues(**capabilities) -> list:
    cfg = _cfg()
    cfg["capabilities"] = capabilities
    return [
        e for e in validate_config(cfg)
        if e.path.startswith("capabilities.") and e.code in {
            "TOOL_VISIBILITY_CONFLICT", "TOOL_ALIAS_SPLIT", "DEPRECATED_KEY",
        }
    ]


def test_disabled_and_enabled_conflict_is_an_error():
    """「同一个工具既是禁又是许」没有合理语义 ⇒ error（不许装配期替人猜方向）。"""
    issues = _visibility_issues(disabled_tools=["terminal"], enabled_tools=["terminal"])

    errors = [e for e in issues if e.severity == "error"]
    assert errors, issues
    assert errors[0].code == "TOOL_VISIBILITY_CONFLICT"
    assert "terminal" in errors[0].message


def test_clean_lists_have_no_findings():
    assert _visibility_issues(
        disabled_tools=["terminal"], enabled_tools=["cron"]
    ) == []


def test_alias_split_is_a_warning():
    """别名拆半（禁了一个名字、留下同一个能力的另一半）⇒ warning。"""
    issues = _visibility_issues(disabled_tools=["issue_delete"])

    splits = [e for e in issues if e.code == "TOOL_ALIAS_SPLIT"]
    assert splits and splits[0].severity == "warning"
    assert "story_delete" in splits[0].message


def test_alias_pairs_written_together_have_no_warning():
    assert _visibility_issues(
        disabled_tools=["issue_delete", "story_delete"]
    ) == []


def test_allowed_tools_is_reported_as_deprecated_info():
    """DEPRECATED 不得静默：写了就出 info，并给出换算式（不得静默改语义）。"""
    cfg = _cfg()
    cfg["capabilities"] = {"allowed_tools": ["read_file"]}
    issues = validate_config(cfg, declared_keys=["capabilities.allowed_tools"])

    dep = [e for e in issues if e.code == "DEPRECATED_KEY"]
    assert dep, [e.code for e in issues]
    assert dep[0].severity == "info"
    assert "disabled_tools" in dep[0].message and "enabled_tools" in dep[0].message


def test_deprecated_report_needs_the_key_to_be_written():
    """只看**真的写了**的键：内置默认里的弃用键不该让每份 Profile 都多一条 info。"""
    cfg = _cfg()
    cfg["capabilities"] = {"allowed_tools": []}
    assert [e for e in validate_config(cfg, declared_keys=[]) if e.code == "DEPRECATED_KEY"] == []


# ── capabilities.capability_domains 形态（warning，不阻断）──────────

def _capability_domains_issues(value) -> list:
    """只取 capabilities.capability_domains 这一档的条目."""
    cfg = _cfg()
    cfg["capabilities"] = {"capability_domains": value}
    return [e for e in validate_config(cfg) if e.path == "capabilities.capability_domains"]


def test_capability_domains_valid_list_is_silent():
    assert _capability_domains_issues(["devops", "code-review"]) == []
    assert _capability_domains_issues([]) == []


def test_capability_domains_non_list_is_warning():
    """非 list ⇒ warning（不阻断：读侧按无声明处理，投影记 NULL）."""
    issues = _capability_domains_issues("devops")
    assert [e.code for e in issues] == [CAPABILITY_DOMAINS_INVALID_CODE]
    assert issues[0].severity == "warning"


def test_capability_domains_non_string_member_is_warning():
    issues = _capability_domains_issues(["devops", 7])
    assert [e.code for e in issues] == [CAPABILITY_DOMAINS_INVALID_CODE]
    assert issues[0].severity == "warning"
    assert "7" in issues[0].message


def test_capability_domains_null_is_warning():
    issues = _capability_domains_issues(None)
    assert [e.severity for e in issues] == ["warning"]
