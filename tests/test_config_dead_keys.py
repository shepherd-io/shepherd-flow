"""死键校验 · ``validate`` 的第二档 ``DEAD_CONFIG``（本卡 6b）.

钉住四件事：

1. **四个确认的真死键各报一条**：``context.prompt_caching.enabled`` /
   ``context.prompt_caching.cache_ttl`` / ``capabilities.toolsets`` /
   ``capabilities.disabled_tools`` —— schema 认、代码里零读取点。
2. **已接线的键不被误报**：``context.compression.*`` 有读取点（``context/window.py``），
   报它就是把「好好的键」说成死的 —— 与 ``UNKNOWN_KEY`` 把拼错键说成好的同价。
3. **判据只有一处**：``validate`` 的结论必须与 ``config_consumers.is_dead``
   （``profile get`` 的 ``dead`` 字段用的同一个函数）逐键一致；手写 ``dead: true``
   那种第二份真源已被 ADR 否决。
4. **只看「人写了」的键**：``declared_keys is None`` ⇒ 不判（分不清「人写了」与
   ``DEFAULT_CONFIG`` 默认值）；否则每份 Profile 都会多出十来条与它无关的警告。

不测的东西：扫描器本身认不认各种读取形态（``tests/test_config_consumers.py`` 的活儿）、
``profile get`` 的输出契约（``tests/test_profile_get.py`` 的活儿）。
"""

from __future__ import annotations

import yaml

from shepherd.config_consumers import is_dead, scan_consumers
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.config_validator import DEAD_CONFIG_CODE, validate_config
from shepherd.profile_cli import validate as validate_cmd

#: 与 ``profile validate`` 同口径的最小合法配置（必需键齐全）。
_BASE: dict = {
    "profile": {"id": "tester", "name": "Tester"},
    "model": {"default": "m1", "api_key_env": "TEST_KEY", "context_length": 128_000},
    "deployment": {"gateway_mode": "shared"},
    "security": {"approval_mode": "smart"},
}

#: 本卡确认的真死键 · The confirmed dead keys（``capabilities.disabled_tools`` 已在
#: 「工具可见性」那张卡接线 ⇒ 移出本表，见 ``test_wired_tool_visibility_keys``）。
CONFIRMED_DEAD = (
    "context.prompt_caching.enabled",
    "context.prompt_caching.cache_ttl",
    "capabilities.toolsets",
)

#: 已经接线的压缩键（``context/window.py::compression_policy``）· Wired keys.
#: ``context.compression.target_ratio`` 已退役（#616）：没有消费者，不再是接线键。
COMPRESSION_KEYS = (
    "context.compression.enabled",
    "context.compression.threshold",
    "context.compression.protect_last_n",
)


#: 已经接线的工具可见性三键（``core/loop.py::_apply_tool_visibility``）· Wired keys.
TOOL_VISIBILITY_KEYS = (
    "capabilities.disabled_tools",
    "capabilities.enabled_tools",
    "capabilities.allowed_tools",
)


def test_wired_tool_visibility_keys_are_not_dead():
    """可见性三键现在都有读取点 ⇒ 判据必须说「活的」（活键被报成死键同价）。"""
    scan = scan_consumers()
    for key in TOOL_VISIBILITY_KEYS:
        assert not is_dead(key, scan), key
        assert scan.refs_for(key), key


def _config_with_dead_keys() -> dict:
    return {
        **_BASE,
        "context": {
            "prompt_caching": {"enabled": True, "cache_ttl": "5m"},
            "compression": {
                "enabled": True,
                "threshold": 0.5,
                "target_ratio": 0.2,
                "protect_last_n": 20,
            },
        },
        "capabilities": {"toolsets": ["file"], "disabled_tools": []},
    }


def _dead_issues(config: dict, declared_keys=None):
    """只取 ``DEAD_CONFIG`` 这一档（其它规则的本事由各自用例负责）。"""
    return [
        issue
        for issue in validate_config(config, declared_keys=declared_keys)
        if issue.code == DEAD_CONFIG_CODE
    ]


# ── 1. 四个真死键各报一条 ───────────────────────────────────────────


def test_four_confirmed_dead_keys_each_warn():
    """四个键各报**一条** warning，且不重复（一码一路径）。"""
    issues = _dead_issues(_config_with_dead_keys(), declared_keys=set(CONFIRMED_DEAD))

    paths = [issue.path for issue in issues]
    assert sorted(paths) == sorted(CONFIRMED_DEAD), paths
    assert all(issue.severity == "warning" for issue in issues)
    assert all("没有任何读取点" in issue.message for issue in issues)


def test_dead_key_message_says_how_to_verify():
    """文案要给出复核路径（``profile get <profile> <key>``）—— 否则只能信这一行。"""
    issues = _dead_issues(_config_with_dead_keys(), declared_keys={"capabilities.toolsets"})

    assert len(issues) == 1
    assert "shepherd profile get" in issues[0].message
    assert "capabilities.toolsets" in issues[0].message


def test_dead_key_is_warning_not_error():
    """存量配置可能有历史遗留死键 ⇒ 本版只开 warning（``--strict`` 才按失败算）。"""
    issues = _dead_issues(_config_with_dead_keys(), declared_keys=set(CONFIRMED_DEAD))

    assert issues and all(issue.severity == "warning" for issue in issues)


# ── 2. 已接线的键不误报 ─────────────────────────────────────────────


def test_wired_compression_keys_are_not_reported():
    """``context.compression.*`` 有读取点（窗口/压缩真源）⇒ 一条都不能报。"""
    issues = _dead_issues(_config_with_dead_keys(), declared_keys=set(COMPRESSION_KEYS))

    assert issues == [], [issue.path for issue in issues]


def test_dynamic_block_keys_are_not_judged_dead():
    """块被变量键整体读取（``tools.file_read``）⇒ 静态扫描无法证明没人读，不判死。"""
    config = {
        **_BASE,
        "tools": {"file_read": {"direct_max_bytes": 200_000}},
    }
    issues = _dead_issues(config, declared_keys={"tools.file_read.direct_max_bytes"})

    assert issues == [], [issue.path for issue in issues]


def test_exempt_namespace_keys_are_not_judged_dead():
    """``providers.*`` 按动态键查找，扫描看不见消费者 ⇒ 判死就是错告。"""
    config = {**_BASE, "providers": {"deepseek": {"type": "anthropic"}}}
    declared = {"providers.deepseek.type"}

    assert declared <= set(CONFIG_SCHEMA)  # 前提：它在 schema 里（否则测的是未知键那档）
    assert _dead_issues(config, declared_keys=declared) == []


# ── 3. 判据只有一处（与 profile get 的 dead 字段一致）───────────────


def test_judgement_matches_consumer_scan_one_to_one():
    """``validate`` 与 ``is_dead`` 对**全部** schema 键的结论逐键一致。"""
    scan = scan_consumers()
    expected = {key for key in CONFIG_SCHEMA if is_dead(key, scan)}

    issues = _dead_issues(
        _config_with_dead_keys(),
        declared_keys=set(CONFIG_SCHEMA),  # 全量声明 = 让两档覆盖同一集合
    )

    reported = {issue.path for issue in issues}
    assert reported == expected, {
        "missing": sorted(expected - reported),
        "extra": sorted(reported - expected),
    }
    # 本卡的四个键必须在这个集合里（判据不退化）
    assert set(CONFIRMED_DEAD) <= expected


# ── 4. 只看「人写了」的键 ───────────────────────────────────────────


def test_no_declared_keys_means_no_judgement():
    """``declared_keys=None`` ⇒ 不判：分不清「人写了」与 ``DEFAULT_CONFIG`` 默认值."""
    assert _dead_issues(_config_with_dead_keys()) == []


def test_empty_declared_keys_means_no_judgement():
    """空集合同理（一份没写任何键的配置没有「写了不生效」可喊）。"""
    assert _dead_issues(_config_with_dead_keys(), declared_keys=set()) == []


def test_unknown_key_tier_and_dead_tier_do_not_overlap():
    """两档互补不重叠：未知键归 ``UNKNOWN_KEY``，死键归 ``DEAD_CONFIG``。"""
    config = {**_BASE, "context": {"prompt_caching": {"enabled": True}}}
    issues = validate_config(
        config,
        declared_keys={"context.prompt_caching.enabled", "context.prompt_cachng.enabled"},
    )
    dead = {issue.path for issue in issues if issue.code == DEAD_CONFIG_CODE}
    unknown = {issue.path for issue in issues if issue.code != DEAD_CONFIG_CODE}

    assert dead == {"context.prompt_caching.enabled"}
    assert not (dead & unknown)


# ── 5. 命令面：真跑一遍 profile validate ────────────────────────────


def _write_profile(home, profile_id: str, config: dict) -> None:
    path = home / "profiles" / profile_id / "profile.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")


def test_validate_profile_reports_dead_keys_from_file(tmp_path):
    """写进 ``profile.yaml`` 的死键，``profile validate`` 必须喊出来（默认不失败）。"""
    home = tmp_path / "inst"
    config = {
        "profile": {"id": "dead-demo", "name": "死键演示"},
        "model": _BASE["model"],
        "deployment": _BASE["deployment"],
        "security": _BASE["security"],
        "capabilities": {"toolsets": ["file", "terminal"]},
    }
    _write_profile(home, "dead-demo", config)

    result = validate_cmd.validate_profile("dead-demo", str(home))

    dead = [item for item in result.issues if item.code == DEAD_CONFIG_CODE]
    assert [item.path for item in dead] == ["capabilities.toolsets"]
    assert result.failed(strict=False) is False   # warning 不阻断
    assert result.failed(strict=True) is True     # --strict 才按失败算
