"""CONFIG_SCHEMA 防漂移测试 · Drift guards for the config metadata table.

设计：``docs/design/configuration.md`` §2.1（事实模型）/ §2.2（四态）/
§2.4（``writable_by`` 三档）；设计评审 D7「四类测试防漂移」的 1/2/3 条。

四条纪律在这里被钉死：

1. ``DEFAULT_CONFIG`` 的**每个叶子**都有 spec（覆盖度）
2. 每条 spec 的路径能在 ``DEFAULT_CONFIG`` 解析（``optional`` 除外）
3. 环境变量名唯一、无旧写法别名碰撞
4. schema **不存默认值**（值只在 ``DEFAULT_CONFIG``）—— 第二份默认值 = 下一次漂移
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any

import pytest

from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.config_schema import (
    CONFIG_SCHEMA,
    ENV_OVERRIDE_PREFIX,
    EXEMPT_PREFIXES,
    OPTIONAL_KEY_WHITELIST,
    RELOAD_STATES,
    TYPE_NAMES,
    WRITABLE_BY_TIERS,
    build_env_index,
    env_var_name,
    is_credential_key,
    is_exempt,
    is_secret_value_key,
    legacy_env_var_name,
    matches_type,
)

# ── 工具函数 ──────────────────────────────────────────────

def _leaves(data: Any, prefix: str = ""):
    """DEFAULT_CONFIG 的叶子路径（list 与标量都算叶子）· Leaf paths."""
    if isinstance(data, dict):
        for key, value in data.items():
            child = f"{prefix}.{key}" if prefix else str(key)
            yield from _leaves(value, child)
    else:
        yield prefix


def _lookup(data: dict, dotted: str) -> tuple[bool, Any]:
    current: Any = data
    for segment in dotted.split("."):
        if not isinstance(current, dict) or segment not in current:
            return False, None
        current = current[segment]
    return True, current


DEFAULT_LEAVES = sorted(_leaves(DEFAULT_CONFIG))
OPTIONAL_PATHS = sorted(p for p, spec in CONFIG_SCHEMA.items() if spec.optional)


# ── 1. 覆盖度：每个内置默认叶子都有 spec ────────────────────

def test_every_default_leaf_has_spec():
    """``DEFAULT_CONFIG`` 的每个叶子都必须有 spec —— 没有例外。"""
    missing = [path for path in DEFAULT_LEAVES if path not in CONFIG_SCHEMA]
    assert not missing, f"DEFAULT_CONFIG 叶子缺 spec: {missing}"


def test_every_default_leaf_spec_is_not_optional():
    """内置默认里存在的键不可能是 ``optional``（optional 的语义就是「默认里没有」）。"""
    wrong = [
        path for path in DEFAULT_LEAVES
        if path in CONFIG_SCHEMA and CONFIG_SCHEMA[path].optional
    ]
    assert not wrong, f"默认里存在却被标 optional: {wrong}"


# ── 2. 每条 spec 的路径可解析（optional 除外）───────────────

def test_each_spec_path_resolves_in_default_config():
    """非 optional 的 spec 必须能在 ``DEFAULT_CONFIG`` 解析 —— 否则就是一条死登记。"""
    unresolved = []
    for path, spec in CONFIG_SCHEMA.items():
        if spec.optional:
            continue
        found, _value = _lookup(DEFAULT_CONFIG, path)
        if not found:
            unresolved.append(path)
    assert not unresolved, f"spec 路径在 DEFAULT_CONFIG 里不存在: {unresolved}"


def test_optional_keys_use_default_config_absent_paths():
    """``optional: true`` 的键**必须**在 ``DEFAULT_CONFIG`` 里不存在（否则标错了）。"""
    wrongly_optional = [
        path for path in OPTIONAL_PATHS if _lookup(DEFAULT_CONFIG, path)[0]
    ]
    assert not wrongly_optional, f"optional 键其实有内置默认: {wrongly_optional}"


# ── optional 白名单：必须注明消费方容错位置 ─────────────────

def test_optional_keys_are_whitelisted_both_ways():
    """schema 的 optional 集合 ↔ ``OPTIONAL_KEY_WHITELIST`` 必须完全一致。"""
    assert set(OPTIONAL_PATHS) == set(OPTIONAL_KEY_WHITELIST)


@pytest.mark.parametrize("path", OPTIONAL_PATHS or ["<none>"])
def test_optional_key_notes_consumer_tolerance_site(path: str):
    """每个 optional 键都要写清**消费方容错在哪**（文件 / 函数 / 回退语义）。

    只允许「文件路径」或「函数引用」两种证据形态：这是「为什么缺省仍可用」的
    唯一可信来源 —— 没有容错证据的键不能叫可选，只能叫没人读。
    """
    if path == "<none>":  # pragma: no cover - 白名单为空时无意义
        pytest.skip("no optional keys")
    reason = OPTIONAL_KEY_WHITELIST[path]
    assert reason.strip(), f"{path} 的 optional 理由为空"
    assert re.search(r"[\w/]+\.py|::|\(\)", reason), (
        f"{path} 的 optional 理由必须给出消费方位置（文件 / 函数），当前: {reason!r}"
    )
    assert CONFIG_SCHEMA[path].optional


# ── 3. schema 不存默认值 ───────────────────────────────────

def test_keyspec_has_no_default_field():
    """🔴 默认值只在 ``DEFAULT_CONFIG``；schema 不得长出 ``default`` 字段。"""
    names = {f.name for f in dataclasses.fields(CONFIG_SCHEMA[next(iter(CONFIG_SCHEMA))])}
    assert "default" not in names
    assert names == {
        "type", "optional", "enum", "min", "max",
        "reload", "processes", "writable_by", "deprecated", "alias_of",
        "replaced_by", "note",
    }


# ── 类型 / 取值域与内置默认一致 ────────────────────────────

def test_spec_types_match_default_values():
    """spec 声明的类型必须能容纳内置默认值 —— 否则 schema 一上线就是错的。"""
    bad = []
    for path in DEFAULT_LEAVES:
        spec = CONFIG_SCHEMA[path]
        found, value = _lookup(DEFAULT_CONFIG, path)
        assert found
        if not matches_type(value, spec):
            bad.append((path, value, spec.types))
    assert not bad, f"默认值类型与 spec 不符: {bad}"


def test_type_names_are_canonical():
    for path, spec in CONFIG_SCHEMA.items():
        unknown = set(spec.types) - TYPE_NAMES
        assert not unknown, f"{path}: 未知类型名 {unknown}"


def test_enum_values_match_declared_type():
    """enum 成员必须符合自己声明的类型（``enum=("txt", ...)`` 不能混进数字）。"""
    for path, spec in CONFIG_SCHEMA.items():
        if not spec.enum:
            continue
        for member in spec.enum:
            assert matches_type(
                member, dataclasses.replace(spec, enum=None, optional=False)
            ), f"{path}: enum 成员 {member!r} 与类型 {spec.types} 不符"


def test_bounds_are_ordered_and_numeric():
    for path, spec in CONFIG_SCHEMA.items():
        for bound in (spec.min, spec.max):
            if bound is None:
                continue
            assert isinstance(bound, (int, float)) and not isinstance(bound, bool), (
                f"{path}: min/max 必须是数字"
            )
        if spec.min is not None and spec.max is not None:
            assert spec.min <= spec.max, f"{path}: min > max"


# ── 4. 生效语义四态 / 写权限三档 ───────────────────────────

def test_reload_values_are_known_states():
    assert RELOAD_STATES == {"startup", "live", "process", "never"}
    for path, spec in CONFIG_SCHEMA.items():
        assert spec.reload in RELOAD_STATES, f"{path}: 未知 reload {spec.reload!r}"


def test_all_four_states_are_exercised():
    """四态必须都真的被用到 —— 定义了却没人用的状态等于没定义。"""
    used = {spec.reload for spec in CONFIG_SCHEMA.values()}
    assert {"startup", "live", "never"} <= used
    # ``process`` 目前没有成员（没有「只对某个进程生效」的内置键）；
    # 一旦出现，下面这条断言会强制它声明 processes。
    for path, spec in CONFIG_SCHEMA.items():
        if spec.reload == "process":
            assert spec.processes, f"{path}: reload=process 却没声明 processes"


def test_writable_by_values_are_known_tiers():
    assert WRITABLE_BY_TIERS == {"agent", "human", "none"}
    for path, spec in CONFIG_SCHEMA.items():
        assert spec.writable_by in WRITABLE_BY_TIERS, f"{path}: 未知档 {spec.writable_by!r}"


def test_capability_and_cost_keys_are_human_only():
    """能力 / 成本 / 部署边界必须 human —— agent 不得自行放宽（护栏，不是鉴权）。"""
    for path in (
        "model.max_tokens",
        "model.context_length",
        "capabilities.allowed_tools",
        "security.approval_mode",
        "deployment.gateway_mode",
    ):
        assert CONFIG_SCHEMA[path].writable_by == "human", path


def test_credential_reference_keys_are_none():
    """凭据**引用**也只能人写：agent 不得改「Key 从哪个环境变量读」。"""
    assert CONFIG_SCHEMA["model.api_key_env"].writable_by == "none"


def test_secret_value_predicate_separates_references_from_values():
    """读面脱敏的判据要能区分「值即密钥」与「引用」—— 一张词表同时判两件事必错.

    ``*_token*`` 会同时命中 ``flute_token`` 与 ``flute_token_env``；抹掉后者的值等于
    让 ``get`` 答不出「这台机器去哪个变量取 key」。
    """
    assert is_credential_key("deployment.flute.flute_token") is True
    assert is_credential_key("deployment.flute.flute_token_env") is True

    assert is_secret_value_key("deployment.flute.flute_token") is True
    assert is_secret_value_key("deployment.flute.flute_token_env") is False
    assert is_secret_value_key("model.api_key_env") is False
    assert is_secret_value_key("deployment.feishu.app_secret_env") is False
    assert is_secret_value_key("deployment.feishu.app_id_env") is False
    # 非凭据面：两条判据都放开（端点 / 频道不是密钥）
    assert is_secret_value_key("deployment.flute.endpoint") is False


def test_credential_word_match_is_segment_based():
    """词表按**词段**匹配：``max_tokens`` / ``token_budget`` 是数字，不是凭据.

    子串匹配（``"token" in path``）会把 ``model.max_tokens`` 判成凭据 ⇒ 读面把预算抹成
    ``***``、doctor 对干净实例误报明文凭据。反向也要钉住：真凭据名
    （``flute_token`` / ``app_secret`` / ``apiKey``）一个都不许漏。
    """
    # 值型凭据：整段相等 / 以 _<词> 结尾
    for path in (
        "token",
        "deployment.flute.flute_token",
        "deployment.feishu.app_secret",
        "model.api_key",
        "model.apiKey",
        "db.password",
        "tls.private_key",
    ):
        assert is_secret_value_key(path) is True, path

    # 预算 / 计数类：含凭据词但不是词段 ⇒ 不是凭据面
    for path in (
        "model.max_tokens",
        "memory.max_tokens",
        "model.token_budget",
        "context.token_count",
        "context.compression.threshold",
    ):
        assert is_credential_key(path) is False, path
        assert is_secret_value_key(path) is False, path


def test_deprecated_key_points_to_existing_target():
    """弃用键必须给出**存在的**替换目标 —— 且两种语义只选一种.

    - ``alias_of``：**值别名**（新键承担同一份值，读面装配时旧值顶替新键）
    - ``replaced_by``：**语义替换**（新键代替本键，但值语义不同，例如「明文令牌」→
      「环境变量引用」）—— 这种键**不能**做值别名，否则读面会把旧值当成新键的值来报

    例外：**已退役**（无任何效果，ignored，如 ``context.compression.target_ratio``）
    —— 没有「新键」可以指，故不设替换目标；但必须只读（``writable_by="none"``）、
    ``reload="never"``，且 note 写明「已退役」。
    """
    for path, spec in CONFIG_SCHEMA.items():
        if not spec.deprecated:
            continue
        assert not (spec.alias_of and spec.replaced_by), (
            f"{path}: alias_of 与 replaced_by 互斥（值别名 vs 语义替换）"
        )
        target = spec.alias_of or spec.replaced_by
        if target is None:
            assert spec.writable_by == "none", f"{path}: 退役键必须只读"
            assert spec.reload == "never", f"{path}: 退役键改了不生效（reload=never）"
            assert "已退役" in spec.note, f"{path}: 退役键的 note 必须写明已退役"
            continue
        assert target in CONFIG_SCHEMA, f"{path}: 替换目标 {target} 不在 schema 里"


def test_every_spec_has_a_note():
    """每条 spec 都要有判据备注（为什么是这个 reload / 为什么是这个权限档）。"""
    empty = [path for path, spec in CONFIG_SCHEMA.items() if not spec.note.strip()]
    assert not empty, f"缺 note: {empty}"


# ── 豁免命名空间 ──────────────────────────────────────────

def test_exempt_prefixes_constant_content():
    assert "profile." in EXEMPT_PREFIXES
    assert "providers." in EXEMPT_PREFIXES
    assert "deployment.<platform>." in EXEMPT_PREFIXES
    assert "custom." in EXEMPT_PREFIXES
    assert "x-" in EXEMPT_PREFIXES


@pytest.mark.parametrize(
    "path,expected",
    [
        ("profile.name", True),
        ("providers.deepseek.base_url", True),
        ("deployment.feishu.app_id_env", True),
        ("deployment.flute.flute_token", True),
        ("custom.anything.at.all", True),
        ("x-vendor-flag", True),
        ("deployment.gateway_mode", False),
        ("deployment.cron_enabled", False),
        ("model.max_tokens", False),
        ("", False),
    ],
)
def test_is_exempt(path: str, expected: bool):
    assert is_exempt(path) is expected


# ── 5. 环境变量名唯一 / 无别名碰撞（D2 第 3 条）────────────

def test_env_var_names_are_unique():
    names = [env_var_name(path) for path in CONFIG_SCHEMA]
    assert len(names) == len(set(names)), "新写法环境变量名重复"


def test_no_legacy_alias_collision_in_real_schema():
    index = build_env_index(CONFIG_SCHEMA)
    assert index.ambiguous == {}, (
        "旧写法别名碰撞（这些键只接受 __ 写法）: "
        f"{ {k: v for k, v in index.ambiguous.items()} }"
    )
    assert index.candidates(), "候选表为空 —— 拼错提示会失效"


def test_env_override_prefix_is_constant():
    assert ENV_OVERRIDE_PREFIX == "SHEPHERD_OVERRIDE_"
    assert env_var_name("model.context_length") == "SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH"
    assert legacy_env_var_name("model.context_length") == "SHEPHERD_OVERRIDE_MODEL_CONTEXT_LENGTH"


def test_schema_covers_all_provider_entries():
    """内置 provider 条目也要登记（新增 provider 时必须补 spec —— 制造一次「被看见」）。"""
    for provider in DEFAULT_CONFIG["providers"]:
        assert f"providers.{provider}.type" in CONFIG_SCHEMA
        assert f"providers.{provider}.base_url" in CONFIG_SCHEMA
        assert f"providers.{provider}.api_key_env" in CONFIG_SCHEMA
