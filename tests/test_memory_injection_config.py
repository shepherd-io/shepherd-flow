"""记忆注入数量配置 · ``memory.injection.*`` 的可配置性、层叠与校验.

Design: docs/design/memory-write-channel.md §5.1

覆盖：
1. 默认值（唯一真源 = ``config_loader.DEFAULT_CONFIG``）与设计文档一致（own_long_term=8）
2. ``~/.shepherd/shared.yaml``（L2 实例层）覆盖生效
3. ``profile.yaml``（L3）覆盖实例层（profile 覆盖仍能生效）
4. 非法值（0 / 负 / 非整数 / bool）⇒ 解析 raise ValueError，validate_config 报 error
5. 注入器 / GroupAwareInjector 无显式参数时从默认配置读，不再有 3/5 硬编码
6. ContextBuilder 接受一份已解析的 limits 并交给两个注入器
"""

from __future__ import annotations

import copy

import pytest

from shepherd.config_loader import DEFAULT_CONFIG, load_profile_config
from shepherd.config_schema import CONFIG_SCHEMA
from shepherd.config_validator import MEMORY_INJECTION_INVALID_CODE, validate_config
from shepherd.context.builder import ContextBuilder
from shepherd.context.group_aware import GroupAwareInjector
from shepherd.context.injection_config import (
    INJECTION_KEYS,
    MemoryInjectionLimits,
    resolve_injection_limits,
)
from shepherd.context.injector import MemoryInjector
from shepherd.memory_backend import ImprintBackend

AGENT_A = "agent-alpha"

#: 与 ``test_config_dead_keys`` 同口径的最小合法配置。
_BASE: dict = {
    "profile": {"id": "tester", "name": "Tester"},
    "model": {"default": "m1", "api_key_env": "TEST_KEY", "context_length": 128_000},
    "deployment": {"gateway_mode": "shared"},
    "security": {"approval_mode": "smart"},
}


def _write_home(tmp_path, *, shared: dict | None = None, profile: dict | None = None):
    """写一个临时实例目录（shared.yaml + profiles/<AGENT_A>/profile.yaml）."""
    base = tmp_path / "shepherd_home"
    (base / "profiles" / AGENT_A).mkdir(parents=True)
    import yaml

    if shared is not None:
        (base / "shared.yaml").write_text(
            yaml.safe_dump(shared, allow_unicode=True), encoding="utf-8",
        )
    (base / "profiles" / AGENT_A / "profile.yaml").write_text(
        yaml.safe_dump(profile or {}, allow_unicode=True), encoding="utf-8",
    )
    return base


# ── 1. 默认值 ────────────────────────────────────


def test_default_limits_match_design_document():
    assert DEFAULT_CONFIG["memory"]["injection"] == {
        "short_term": 3,
        "decay": 3,
        "shared_long_term": 5,
        "own_long_term": 8,
        "group_user": 3,
        "group_agent": 3,
    }
    assert resolve_injection_limits() == MemoryInjectionLimits(
        short_term=3,
        decay=3,
        shared_long_term=5,
        own_long_term=8,
        group_user=3,
        group_agent=3,
    )


def test_all_injection_keys_registered_in_schema():
    for key in INJECTION_KEYS:
        path = f"memory.injection.{key}"
        spec = CONFIG_SCHEMA[path]
        assert spec.type == "int"
        assert spec.min == 1
        assert spec.reload == "startup"


# ── 2. 实例层 shared.yaml 覆盖 ───────────────────


def test_shared_yaml_override_takes_effect(tmp_path):
    base = _write_home(
        tmp_path,
        shared={"memory": {"injection": {"own_long_term": 12, "short_term": 4}}},
    )
    merged = load_profile_config(AGENT_A, str(base))
    limits = resolve_injection_limits(merged)

    assert limits.own_long_term == 12
    assert limits.short_term == 4
    # 其余键保持 L0 默认
    assert limits.decay == 3
    assert limits.shared_long_term == 5


# ── 3. profile.yaml 覆盖实例层 ───────────────────


def test_profile_override_beats_shared_yaml(tmp_path):
    base = _write_home(
        tmp_path,
        shared={"memory": {"injection": {"own_long_term": 12}}},
        profile={"memory": {"injection": {"own_long_term": 6, "group_agent": 5}}},
    )
    merged = load_profile_config(AGENT_A, str(base))
    limits = resolve_injection_limits(merged)

    assert limits.own_long_term == 6
    assert limits.group_agent == 5
    # shared.yaml 里没被 profile 覆盖的键仍然来自实例层
    assert limits.short_term == 3


# ── 4. 非法值：解析与校验都明确报错 ─────────────


@pytest.mark.parametrize("bad", [0, -3, True, False, "3", 2.5, None])
def test_resolve_rejects_invalid_values(bad):
    raw = copy.deepcopy(DEFAULT_CONFIG)
    raw["memory"]["injection"]["own_long_term"] = bad

    with pytest.raises(ValueError, match="memory.injection.own_long_term"):
        resolve_injection_limits(raw)


def test_resolve_rejects_every_invalid_key():
    for key in INJECTION_KEYS:
        raw = copy.deepcopy(DEFAULT_CONFIG)
        raw["memory"]["injection"][key] = 0
        with pytest.raises(ValueError, match=f"memory.injection.{key}"):
            resolve_injection_limits(raw)


def test_validate_config_reports_invalid_value_as_error():
    config = {**_BASE, "memory": {"injection": {"short_term": 0, "own_long_term": 8}}}
    issues = [
        issue
        for issue in validate_config(config)
        if issue.code == MEMORY_INJECTION_INVALID_CODE
    ]

    assert len(issues) == 1
    assert issues[0].path == "memory.injection.short_term"
    assert issues[0].severity == "error"


def test_validate_config_accepts_positive_values():
    config = {
        **_BASE,
        "memory": {"injection": {key: 2 for key in INJECTION_KEYS}},
    }
    issues = [
        issue
        for issue in validate_config(config)
        if issue.code == MEMORY_INJECTION_INVALID_CODE
    ]
    assert issues == []


# ── 5. 注入器不再硬编码 ─────────────────────────


def test_memory_injector_without_args_reads_default_config(tmp_path):
    backend = ImprintBackend(str(tmp_path / "memory.db"))
    injector = MemoryInjector(backend)

    assert injector.limits == resolve_injection_limits()
    assert injector.limits.own_long_term == 8


def test_group_aware_injector_without_args_reads_default_config(tmp_path):
    backend = ImprintBackend(str(tmp_path / "memory.db"))
    injector = GroupAwareInjector(backend)

    assert injector.user_memory_limit == 3
    assert injector.agent_memory_limit == 3


def test_group_aware_injector_uses_resolved_limits_and_explicit_override(tmp_path):
    backend = ImprintBackend(str(tmp_path / "memory.db"))
    limits = MemoryInjectionLimits(
        short_term=1, decay=1, shared_long_term=1, own_long_term=1,
        group_user=7, group_agent=9,
    )

    from_limits = GroupAwareInjector(backend, limits=limits)
    assert from_limits.user_memory_limit == 7
    assert from_limits.agent_memory_limit == 9

    overridden = GroupAwareInjector(backend, user_memory_limit=2, limits=limits)
    assert overridden.user_memory_limit == 2
    assert overridden.agent_memory_limit == 9

    with pytest.raises(ValueError, match="group_user"):
        GroupAwareInjector(backend, user_memory_limit=0)


# ── 6. ContextBuilder 接线 ──────────────────────


def test_context_builder_accepts_resolved_limits(tmp_path):
    backend = ImprintBackend(str(tmp_path / "memory.db"))
    limits = MemoryInjectionLimits(
        short_term=4, decay=5, shared_long_term=6, own_long_term=7,
        group_user=8, group_agent=9,
    )
    builder = ContextBuilder(backend, injection_limits=limits)

    assert builder.injection_limits == limits
    assert builder.injector.limits == limits
    assert builder.group_injector.user_memory_limit == 8
    assert builder.group_injector.agent_memory_limit == 9


def test_context_builder_without_limits_uses_default_config(tmp_path):
    backend = ImprintBackend(str(tmp_path / "memory.db"))
    builder = ContextBuilder(backend)

    assert builder.injection_limits == resolve_injection_limits()
    assert builder.injector.limits.own_long_term == 8
    assert builder.group_injector.user_memory_limit == 3


def test_context_builder_applies_profile_scoped_limits(tmp_path):
    """profile 覆盖经 loaders → resolve → ContextBuilder 全程生效。"""
    base = _write_home(
        tmp_path,
        shared={"memory": {"injection": {"own_long_term": 12}}},
        profile={"memory": {"injection": {"own_long_term": 6}}},
    )
    merged = load_profile_config(AGENT_A, str(base))
    backend = ImprintBackend(str(tmp_path / "memory.db"))
    builder = ContextBuilder(
        backend, injection_limits=resolve_injection_limits(merged),
    )

    assert builder.injector.limits.own_long_term == 6
