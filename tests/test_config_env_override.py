"""L4 环境变量覆盖的语法与失败语义 · Environment-override (L4) behaviour.

设计：设计评审 D2（``docs/design/configuration.md`` §2.1 / §4 L4 一节）

钉死的四条：

- 新写法 ``__`` 分隔路径 ⇒ 生效
- 旧写法按 ``path.replace(".", "_").upper()`` 的**精确别名**匹配 ⇒ 生效；
  ``MODEL_CONTEXT_LENGTH`` 不会再被切成 ``model.context.length``
- 未命中 ⇒ ``ENV_OVERRIDE_UNMATCHED``，severity=error（**启动失败**）+ 最近似 3 个候选
- coerce 之后类型不符 ⇒ error；别名碰撞 ⇒ 只接受 ``__``（``AMBIGUOUS_ENV_ALIAS``）

当前实现之前 L4 **零覆盖**（旧的「按 _ 切分」把键切碎后静默丢弃 —— 本设计的事故根因）。
"""

from __future__ import annotations

import os

import pytest
import yaml

from shepherd.config_loader import (
    CONFIG_SCHEMA,
    DEFAULT_CONFIG,
    EnvOverrideError,
    _apply_env_overrides,
    _EnvPathError,
    _set_nested_scalar,
    env_override_issues,
    load_profile_config,
    load_profile_config_with_origin,
)
from shepherd.config_schema import KeySpec, build_env_index, env_var_name, legacy_env_var_name
from shepherd.config_validator import validate_config

PREFIX = "SHEPHERD_OVERRIDE_"


# ── fixtures ──────────────────────────────────────────────

@pytest.fixture(autouse=True)
def clean_overrides(monkeypatch):
    """测试进程里的 ``SHEPHERD_OVERRIDE_*`` 一律清空（每条用例自己设置）."""
    for key in list(os.environ):
        if key.startswith(PREFIX):
            monkeypatch.delenv(key, raising=False)
    yield


@pytest.fixture
def home(tmp_path):
    """最小 SHEPHERD_HOME（一个 profile）· Minimal on-disk instance."""
    profile_dir = tmp_path / "profiles" / "alpha"
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(
        yaml.safe_dump({"profile": {"name": "alpha"}, "model": {"default": "m1"}}),
        encoding="utf-8",
    )
    return str(tmp_path)


def _base_config() -> dict:
    return {
        "model": {"context_length": 131072, "max_tokens": 4096, "api_key_env": "OLD"},
        "context": {"compression": {"threshold": 0.5}},
        "flow": {"avatar": {"enabled": True}},
        "runtime": {"max_turns": 60},
    }


# ── 新写法 · New syntax ───────────────────────────────────

def test_new_syntax_applies_int(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH", "99999")
    cfg = load_profile_config("alpha", home)
    assert cfg["model"]["context_length"] == 99999
    assert isinstance(cfg["model"]["context_length"], int)


def test_new_syntax_applies_float(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_OVERRIDE_CONTEXT__COMPRESSION__THRESHOLD", "0.6")
    cfg = load_profile_config("alpha", home)
    assert cfg["context"]["compression"]["threshold"] == pytest.approx(0.6)


def test_new_syntax_applies_bool(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_OVERRIDE_FLOW__AVATAR__ENABLED", "false")
    cfg = load_profile_config("alpha", home)
    assert cfg["flow"]["avatar"]["enabled"] is False


# ── 旧写法 · Legacy exact alias ───────────────────────────

def test_legacy_alias_applies(home, monkeypatch):
    """``SHEPHERD_OVERRIDE_MODEL_CONTEXT_LENGTH`` 仍生效（精确别名，读兼容）。"""
    monkeypatch.setenv("SHEPHERD_OVERRIDE_MODEL_CONTEXT_LENGTH", "99999")
    cfg = load_profile_config("alpha", home)
    assert cfg["model"]["context_length"] == 99999


def test_legacy_alias_is_not_split_into_segments(home, monkeypatch):
    """🔴 旧写法**不切分**：不会再出现 ``model.context.length`` 这种碎块。"""
    monkeypatch.setenv("SHEPHERD_OVERRIDE_MODEL_CONTEXT_LENGTH", "99999")
    cfg = load_profile_config("alpha", home)
    assert "context_length" in cfg["model"]
    assert "context" not in cfg["model"]


# ── 未命中 / 拼错 · Unmatched ─────────────────────────────

def test_unmatched_variable_raises_with_candidates(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_OVERRIDE_MODEL_CONTEXT_LENGTHX", "1")
    with pytest.raises(EnvOverrideError) as excinfo:
        load_profile_config("alpha", home)

    issues = excinfo.value.issues
    assert [i.code for i in issues] == ["ENV_OVERRIDE_UNMATCHED"]
    assert issues[0].severity == "error"  # error ⇒ 启动失败，不是告警
    candidates = issues[0].candidates
    assert 1 <= len(candidates) <= 3
    assert any("CONTEXT_LENGTH" in c for c in candidates)


def test_unmatched_is_reported_by_validate_too(home, monkeypatch):
    """``profile validate`` 不启动网关也要能看见同一个问题。"""
    monkeypatch.setenv("SHEPHERD_OVERRIDE_MODEL_CONTEXT_LENGTHX", "1")
    monkeypatch.setenv("SHEPHERD_OVERRIDE_ZZZ__NOPE", "1")
    errors = validate_config(
        {"profile": {"id": "alpha", "name": "alpha"}, "model": {"default": "m1"}},
        environ=os.environ,
    )
    codes = sorted(e.code for e in errors if e.code.startswith("ENV_OVERRIDE"))
    assert codes == ["ENV_OVERRIDE_UNMATCHED", "ENV_OVERRIDE_UNMATCHED"]
    assert all(e.severity == "error" for e in errors if e.code.startswith("ENV_OVERRIDE"))


def test_empty_value_is_treated_as_unset(home, monkeypatch):
    """``FOO=``（空串）= 未设置：不报错也不覆盖。"""
    monkeypatch.setenv("SHEPHERD_OVERRIDE_MODEL__MAX_TOKENS", "")
    cfg = load_profile_config("alpha", home)
    assert cfg["model"]["max_tokens"] == DEFAULT_CONFIG["model"]["max_tokens"]


# ── 类型不符 · Type mismatch ──────────────────────────────

def test_type_mismatch_fails(home, monkeypatch):
    """``enabled=yes`` 不许存成字符串 ``"yes"``（静默换状态是本设计要消灭的失败）。"""
    monkeypatch.setenv("SHEPHERD_OVERRIDE_FLOW__AVATAR__ENABLED", "yes")
    with pytest.raises(EnvOverrideError) as excinfo:
        load_profile_config("alpha", home)
    assert excinfo.value.issues[0].code == "ENV_OVERRIDE_TYPE_INVALID"


def test_list_target_rejected(home, monkeypatch):
    """list 键不能被环境变量覆盖（env 无法表达列表 ⇒ 明确失败，而不是存成字符串）。"""
    monkeypatch.setenv("SHEPHERD_OVERRIDE_GATEWAY__SILENT_EVENTS__TYPES", "a,b")
    with pytest.raises(EnvOverrideError) as excinfo:
        load_profile_config("alpha", home)
    assert excinfo.value.issues[0].code == "ENV_OVERRIDE_TYPE_INVALID"


def test_float_for_int_key_rejected(monkeypatch):
    monkeypatch.setenv("SHEPHERD_OVERRIDE_RUNTIME__MAX_TURNS", "1.5")
    with pytest.raises(EnvOverrideError):
        _apply_env_overrides(_base_config())


# ── 别名碰撞 · Alias collision ────────────────────────────

_COLLIDING_SCHEMA = {
    "a.b_c": KeySpec(type="str", note="test"),
    "a_b.c": KeySpec(type="str", note="test"),
}


def test_colliding_legacy_alias_is_rejected():
    """两个路径映射到同一旧名 ⇒ 旧写法不被接受，且提示改用 ``__``。"""
    legacy = legacy_env_var_name("a.b_c")
    assert legacy == legacy_env_var_name("a_b.c")  # 碰撞确实存在

    cfg = {"a": {"b_c": "x"}, "a_b": {"c": "y"}}
    with pytest.raises(EnvOverrideError) as excinfo:
        _apply_env_overrides(cfg, environ={legacy: "boom"}, schema=_COLLIDING_SCHEMA)
    issue = excinfo.value.issues[0]
    assert issue.code == "AMBIGUOUS_ENV_ALIAS"
    assert env_var_name("a.b_c") in issue.candidates


def test_colliding_paths_still_accept_new_syntax():
    cfg = {"a": {"b_c": "x"}, "a_b": {"c": "y"}}
    out = _apply_env_overrides(
        cfg, environ={env_var_name("a.b_c"): "ok"}, schema=_COLLIDING_SCHEMA
    )
    assert out["a"]["b_c"] == "ok"
    assert out["a_b"]["c"] == "y"


def test_schema_level_collision_visible_without_env():
    """表本身的缺陷不必等「恰好设了那个变量的人」才被发现。"""
    from shepherd.config_loader import schema_alias_issues

    issues = schema_alias_issues(_COLLIDING_SCHEMA)
    assert [i.code for i in issues] == ["AMBIGUOUS_ENV_ALIAS"]


# ── 「末段不存在就新建」已删除 ────────────────────────────

def test_set_nested_scalar_refuses_unknown_leaf():
    """拼错的键不再变成一条永远没人读的死键。"""
    data = {"model": {"context_length": 1}}
    with pytest.raises(_EnvPathError):
        _set_nested_scalar(data, ["model", "context_lengthx"], 2)
    assert "context_lengthx" not in data["model"]


def test_set_nested_scalar_refuses_missing_parent():
    data = {"model": {}}
    with pytest.raises(_EnvPathError):
        _set_nested_scalar(data, ["nope", "child"], 1)


def test_optional_key_may_be_created():
    """``optional`` 键（内置默认里没有）允许被创建 —— 它本来就在白名单里。"""
    data = {"model": {"context_length": 1}}
    _set_nested_scalar(
        data, ["model", "api_key_env"], "MY_KEY", spec=CONFIG_SCHEMA["model.api_key_env"]
    )
    assert data["model"]["api_key_env"] == "MY_KEY"


# ── 来源记录 · Origins ───────────────────────────────────

def test_origins_record_l4_layer_last(home, monkeypatch):
    monkeypatch.setenv("SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH", "88888")
    merged, origins = load_profile_config_with_origin("alpha", home)

    assert merged["model"]["context_length"] == 88888
    chain = origins["model.context_length"]
    assert [layer for layer, _label, _value in chain] == ["L0", "L4"]
    assert chain[-1] == ("L4", "SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH", 88888)


def test_origins_lowest_layer_first(home):
    path = os.path.join(home, "shared.yaml")
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump({"runtime": {"max_turns": 12}}, f)

    _merged, origins = load_profile_config_with_origin("alpha", home)
    chain = origins["runtime.max_turns"]
    assert [layer for layer, _label, _value in chain] == ["L0", "L2"]
    assert chain[0][2] == DEFAULT_CONFIG["runtime"]["max_turns"]
    assert chain[-1][2] == 12


def test_origins_label_profile_path(home):
    _merged, origins = load_profile_config_with_origin("alpha", home)
    assert origins["model.default"][-1] == (
        "L3", "profiles/alpha/profile.yaml", "m1"
    )


# ── 无覆盖时行为不变 · No-op ─────────────────────────────

def test_no_overrides_leaves_defaults_untouched(home):
    cfg = load_profile_config("alpha", home)
    assert cfg["model"]["context_length"] == DEFAULT_CONFIG["model"]["context_length"]
    assert cfg["runtime"]["max_turns"] == DEFAULT_CONFIG["runtime"]["max_turns"]


def test_env_override_issues_empty_without_overrides():
    assert env_override_issues({}) == []


def test_alias_index_covers_schema():
    index = build_env_index(CONFIG_SCHEMA)
    # 每个 schema 键至少有一种可用的写法
    for path in CONFIG_SCHEMA:
        assert env_var_name(path) in index.new
