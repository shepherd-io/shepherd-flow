"""模型窗口解析 + 压缩策略（``docs/design/configuration.md`` §2.3 · D8/D9）.

本文件的断言分四组：

1. **触发点向量** —— 逐条对齐设计要求（含 64,000 下限与 85% 封顶这两个边界）
2. **窗口解析顺序** —— 显式 → 名单 → 族表（最长前缀）→ 兜底 + **恰好一条**告警
3. **校验语义** —— 低于下限 / 超过已知窗口 / 旧键降级 / 压缩意图冲突 / 人工核验留痕
4. **不留魔法数字** —— ``src/`` 里不许再有 128000（窗口由模型决定，不由默认值决定）
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.config_validator import validate_config
from shepherd.context.budget import TokenBudget
from shepherd.context.window import (
    SOURCE_CATALOG,
    SOURCE_EXPLICIT,
    SOURCE_FALLBACK,
    SOURCE_FAMILY,
    WINDOW_FALLBACK,
    WINDOW_MIN,
    compression_policy,
    declared_config_paths,
    effective_threshold,
    reset_window_warnings,
    resolve_context_window,
    trigger_tokens,
)
from shepherd.providers.model_catalog import catalog_window, family_window

REPO = Path(__file__).resolve().parents[1]

# ── 1. 触发点向量 ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ("window", "max_tokens", "threshold", "expect_eff", "expect_tokens"),
    [
        (1_000_000, 4096, 0.50, 0.50, 497_952),
        (524_288, 4096, 0.50, 0.50, 260_096),  # 512 KiB 属大窗口 ⇒ 不放保底
        (512_001, 4096, 0.50, 0.50, 253_952),  # 严格大于 512K ⇒ 不放保底
        (512_000, 4096, 0.50, 0.70, 355_532),  # 512K（含边界，十进制口径）⇒ 小窗口
        (262_144, 4096, 0.50, 0.70, 180_633),
        (256_000, 4096, 0.50, 0.70, 176_332),
        (131_072, 4096, 0.50, 0.70, 88_883),
        (65_536, 4096, 0.50, 0.70, 52_224),  # 85% 封顶
    ],
)
def test_trigger_vectors(window, max_tokens, threshold, expect_eff, expect_tokens):
    eff = effective_threshold(threshold, window)
    assert eff == pytest.approx(expect_eff)
    assert trigger_tokens(window, max_tokens, eff) == expect_tokens


def test_small_window_boundary_is_512k_inclusive():
    """边界按厂商十进制口径 512K = 512,000 且**包含本值**：512,001 起没有保底（#617）。"""
    assert effective_threshold(0.50, 512_000) == 0.70
    assert effective_threshold(0.50, 512_001) == 0.50
    assert effective_threshold(0.50, 524_288) == 0.50
    assert effective_threshold(0.50, 1_000_000) == 0.50


def test_default_threshold_is_070():
    """缺省阈值与保底统一 0.70：未写 threshold 的配置声明值 / 生效值都是 0.70（#617）。"""
    assert DEFAULT_CONFIG["context"]["compression"]["threshold"] == pytest.approx(0.70)
    policy = compression_policy({"model": {"default": "deepseek-flash"}})
    assert policy.threshold == pytest.approx(0.70)
    assert policy.effective_threshold == pytest.approx(0.70)


def test_declared_threshold_above_floor_is_not_lowered():
    """raise-only：声明 0.8 / 0.9 的小窗口仍是原值（不下调）。"""
    assert effective_threshold(0.80, 131_072) == 0.80
    assert effective_threshold(0.90, 512_000) == 0.90


def test_trigger_respects_floor_and_cap():
    """下限 64,000 生效，但绑定时封顶 85%（否则小窗口永远压不了）。"""
    # (65536 − 4096) × 0.70 = 43,008 < 64,000 ⇒ 取 64,000；再被 85% 封顶到 52,224
    assert trigger_tokens(65_536, 4096, 0.70) == 52_224
    # 窗口足够大时下限不绑定
    assert trigger_tokens(131_072, 4096, 0.70) == 88_883


# ── 2. 窗口解析顺序 ───────────────────────────────────────────


def _cfg(**model):
    return {"model": dict(model)}


def test_default_config_declares_no_window():
    """内置默认**不再**替所有模型写一个窗口（窗口是模型属性）。"""
    assert DEFAULT_CONFIG["model"]["context_length"] is None


def test_explicit_declaration_wins():
    win = resolve_context_window(_cfg(default="deepseek-flash", context_length=300_000))
    assert win.source == SOURCE_EXPLICIT and win.declared
    assert win.context_length == 300_000
    assert win.known_window == 1_000_000


def test_undeclared_known_model_uses_catalog():
    win = resolve_context_window(_cfg(default="deepseek-flash", provider="deepseek"))
    assert win.source == SOURCE_CATALOG
    assert win.context_length == 1_000_000
    assert "catalog" in win.describe()


def test_catalog_windows_match_the_declared_data():
    def window_of(model: str) -> int:
        hit = catalog_window(model)
        assert hit is not None, model
        return hit[0]

    assert window_of("deepseek-flash") == 1_000_000
    assert window_of("deepseek-v4-pro") == 1_000_000
    assert window_of("deepseek-chat") == 1_000_000
    assert window_of("kimi-k2") == 262_144
    assert window_of("qwen-max") == 131_072
    assert window_of("gpt-5") == 400_000
    assert window_of("gpt-5-mini") == 400_000
    assert window_of("claude-sonnet-4") == 200_000
    assert window_of("gemini-2.5-pro") == 1_048_576
    assert window_of("gemini-2.5-flash") == 1_048_576
    # 未核验 ⇒ 留空（不编数字）
    assert catalog_window("doubao-seed-1.6") is None
    assert catalog_window("o3-mini") is None


def test_family_table_uses_longest_prefix():
    """名单外的版本号按族表猜 —— 取**最长**前缀，且如实标记来源。"""
    assert family_window("deepseek-v4-flash-0731") == (1_000_000, "family:deepseek")
    assert family_window("gpt-5-mini-preview") == (400_000, "family:gpt-5")
    assert family_window("gemini-2.5-pro-exp") == (1_048_576, "family:gemini-2.5")
    assert family_window("no-such-model") is None

    win = resolve_context_window(_cfg(default="deepseek-v4-flash-0731"))
    assert win.source == SOURCE_FAMILY
    assert win.context_length == 1_000_000
    assert win.is_guess


def test_unknown_model_falls_back_with_exactly_one_warning():
    """未声明 + 未知模型 ⇒ 256,000 兜底，且**按 model+provider 只告警一次**。"""
    reset_window_warnings()
    warnings: list[str] = []
    cfg = _cfg(default="doubao-seed-1.6", provider="doubao")
    first = resolve_context_window(cfg, warn=warnings.append)
    assert first.source == SOURCE_FALLBACK
    assert first.context_length == WINDOW_FALLBACK == 256_000
    assert len(warnings) == 1
    # 第二次（同一个 model+provider）⇒ 不再重复告警
    resolve_context_window(cfg, warn=warnings.append)
    assert len(warnings) == 1
    # 换一个模型 ⇒ 重新告警（去重键是 model+provider）
    resolve_context_window(_cfg(default="o3-mini", provider="openai"), warn=warnings.append)
    assert len(warnings) == 2


# ── 3. 校验语义 ───────────────────────────────────────────────


def _minimal(**model):
    base = {
        "profile": {"id": "p", "name": "P"},
        "model": {"default": "deepseek-flash", "provider": "deepseek", "api_key_env": "K"},
        "runtime": {"max_turns": 10},
    }
    base["model"].update(model)
    return base


def _codes(config, declared=None):
    # 夹具用 api_key_env: K ⇒ 注入一份值，与调用者 shell 解耦（缺值 warning
    # 由 tests/test_profile_create_model_config.py 单独覆盖）。
    return {
        item.code
        for item in validate_config(config, declared_keys=declared, environ={"K": "test"})
    }


def test_valid_window_passes():
    assert _codes(_minimal(context_length=1_000_000)) == set()


def test_window_below_minimum_is_error():
    issues = validate_config(_minimal(context_length=20_000))
    assert any(i.code == "CONTEXT_BELOW_MINIMUM" and i.severity == "error" for i in issues)
    assert WINDOW_MIN == 64_000


def test_window_exceeding_known_is_error():
    issues = validate_config(_minimal(default="gemini-2.5-pro", context_length=3_000_000))
    assert any(i.code == "CONTEXT_EXCEEDS_WINDOW" and i.severity == "error" for i in issues)


def test_unknown_model_warns_exactly_once_per_profile():
    issues = validate_config(_minimal(default="doubao-seed-1.6", provider="doubao"))
    unknown = [i for i in issues if i.code == "CONTEXT_WINDOW_UNKNOWN"]
    assert len(unknown) == 1
    assert unknown[0].severity == "warning"
    assert "256,000" in unknown[0].message


def test_verified_flag_downgrades_unknown_window_to_info():
    """``context_length_verified: true`` 压得掉告警，但必须留痕（info + 「人工声明」）。"""
    issues = validate_config(
        _minimal(default="doubao-seed-1.6", provider="doubao", context_length_verified=True)
    )
    unknown = [i for i in issues if i.code == "CONTEXT_WINDOW_UNKNOWN"]
    assert len(unknown) == 1
    assert unknown[0].severity == "info"
    assert "人工声明" in unknown[0].message


def test_deprecated_threshold_key_is_warning_with_replacement():
    issues = validate_config(_minimal(compress_threshold=0.5))
    deprecated = [i for i in issues if i.code == "DEPRECATED_KEY"]
    assert len(deprecated) == 1
    assert deprecated[0].severity == "warning"
    assert "context.compression.threshold" in deprecated[0].message
    assert "shepherd profile set" in deprecated[0].message


def test_compression_conflict_needs_declared_keys():
    config = _minimal()
    config["context"] = {"compression": {"enabled": False, "threshold": 0.5}}
    # 不知道「写了哪些键」⇒ 不判冲突（不猜）
    assert "COMPRESSION_CONFLICT" not in _codes(config)
    assert "COMPRESSION_CONFLICT" in _codes(
        config, declared={"context.compression.threshold"}
    )


def test_compression_conflict_keeps_compression_on_at_runtime():
    """enabled:false 与调参键并存 ⇒ 运行时保守保持开（改了不生效比改了生效安全）。"""
    config = {
        "model": {"default": "deepseek-chat", "max_tokens": 4096},
        "context": {"compression": {"enabled": False, "threshold": 0.5}},
    }
    policy = compression_policy(config, declared_paths={"context.compression.threshold"})
    assert policy.conservative is True
    assert policy.enabled is True


# ── 4. 压缩策略对消费方可见的行为 ─────────────────────────────


def test_policy_reports_three_numbers():
    config = {
        "model": {"default": "deepseek-flash"},
        "context": {"compression": {"threshold": 0.5, "target_ratio": 0.2, "protect_last_n": 7}},
    }
    policy = compression_policy(config)
    assert policy.threshold == 0.5
    assert policy.effective_threshold == 0.5
    assert policy.threshold_tokens == 497_952
    assert policy.protect_last_n == 7
    # target_ratio 已退役（#616）：策略上不再有这个字段，to_json 也不再输出
    assert not hasattr(policy, "target_ratio")
    assert "target_ratio" not in policy.to_json()


def _with_compression(compression: dict):
    config = _minimal(context_length=1_000_000)
    config["context"] = {"compression": dict(compression)}
    return config


def test_retired_target_ratio_is_deprecated_info_and_never_conflicts():
    """已退役键（#616）：声明它 ⇒ ``DEPRECATED_KEY``（info，不阻断），不触发冲突."""
    issues = validate_config(
        _with_compression({"target_ratio": 0.2}),
        declared_keys={"context.compression.target_ratio"},
        environ={"K": "test"},
    )
    deprecated = [i for i in issues if i.code == "DEPRECATED_KEY"]
    assert len(deprecated) == 1
    assert deprecated[0].path == "context.compression.target_ratio"
    assert deprecated[0].severity == "info"
    assert "COMPRESSION_CONFLICT" not in {i.code for i in issues}
    assert not [i for i in issues if i.severity == "error"]

    # enabled:false 与 target_ratio 并存 ⇒ 也不冲突（退役键不算调参键）
    config = _with_compression({"enabled": False, "target_ratio": 0.2})
    declared = {"context.compression.enabled", "context.compression.target_ratio"}
    issues = validate_config(config, declared_keys=declared, environ={"K": "test"})
    codes = {i.code for i in issues}
    assert "COMPRESSION_CONFLICT" not in codes
    assert any(i.code == "DEPRECATED_KEY" and i.severity == "info" for i in issues)
    assert not [i for i in issues if i.severity == "error"]

    policy = compression_policy(config, declared_paths=declared)
    assert policy.enabled is False
    assert policy.conservative is False


def test_target_ratio_01_and_04_behave_identically():
    """``target_ratio: 0.1`` 与 ``0.4`` 的策略结论/序列化完全一致（已退役 = 无任何效果）."""
    def _policy(ratio: float):
        return compression_policy(
            {
                "model": {"default": "deepseek-flash"},
                "context": {
                    "compression": {
                        "threshold": 0.5,
                        "target_ratio": ratio,
                        "protect_last_n": 7,
                    }
                },
            },
            declared_paths={"context.compression.target_ratio"},
        )

    low, high = _policy(0.1), _policy(0.4)
    assert low.to_json() == high.to_json()
    assert low == high


def test_disabled_means_no_compression_at_any_usage():
    config = {
        "model": {"default": "deepseek-flash"},
        "context": {"compression": {"enabled": False}},
    }
    policy = compression_policy(config)
    assert policy.enabled is False
    budget = TokenBudget(
        context_limit=policy.context_length,
        threshold_tokens=policy.threshold_tokens,
        compression_enabled=policy.enabled,
    )
    assert budget.should_compress(1) is False
    assert budget.should_compress(10_000_000) is False


def test_legacy_alias_only_used_when_new_key_not_declared():
    """旧键是只读别名：新键没被显式写过时回看它，写过就以新键为准。"""
    legacy_only = {
        "model": {"default": "deepseek-flash", "compress_threshold": 0.30},
        "context": {"compression": {"threshold": 0.50}},
    }
    assert compression_policy(legacy_only, declared_paths={"model.compress_threshold"}).threshold == 0.30

    both = dict(legacy_only)
    both["context"] = {"compression": {"threshold": 0.60}}
    policy = compression_policy(
        both,
        declared_paths={"model.compress_threshold", "context.compression.threshold"},
    )
    assert policy.threshold == 0.60


def test_token_budget_requires_context_limit():
    with pytest.raises(TypeError):
        TokenBudget()  # type: ignore[call-arg]


def test_no_magic_window_literal_left_in_src():
    """窗口由模型决定 ⇒ ``src/`` 里不许再有 128000 这个魔法数字。"""
    offenders = [
        str(path.relative_to(REPO))
        for path in (REPO / "src").rglob("*.py")
        if "128000" in path.read_text(encoding="utf-8")
    ]
    assert not offenders, offenders


# ── 5. 运行时接线：声明面从 origin 里取（三个消费方都走这条路） ───────


def _profile_home(tmp_path, body: str):
    """造一个只有 ``profiles/alpha/profile.yaml`` 的实例目录 · Tiny instance home."""
    profile_dir = tmp_path / "profiles" / "alpha"
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(body, encoding="utf-8")
    return tmp_path


def test_runtime_policy_sees_declared_keys_from_origins(tmp_path):
    """网关/网页端/CLI 的运行时路径 = ``origins → declared_paths → policy``。

    ``enabled: false`` 与调参键**都写在文件里** ⇒ 保守保持开（与 ``validate`` 的
    ``COMPRESSION_CONFLICT`` 同一判据）；否则「改了不生效」会变成「改了悄悄生效」。
    """
    from shepherd.config_loader import load_profile_config_with_origin

    home = _profile_home(
        tmp_path,
        "model:\n  default: deepseek-chat\n"
        "context:\n  compression:\n    enabled: false\n    threshold: 0.5\n",
    )
    config, origins = load_profile_config_with_origin("alpha", str(home))
    policy = compression_policy(
        config, declared_paths=declared_config_paths(origins)
    )
    assert policy.conservative is True
    assert policy.enabled is True


def test_runtime_policy_honours_plain_disabled(tmp_path):
    """只写了 ``enabled: false``（没写调参键）⇒ 真的关（不是保守开）。"""
    from shepherd.config_loader import load_profile_config_with_origin

    home = _profile_home(
        tmp_path,
        "model:\n  default: deepseek-flash\ncontext:\n  compression:\n    enabled: false\n",
    )
    config, origins = load_profile_config_with_origin("alpha", str(home))
    policy = compression_policy(
        config, declared_paths=declared_config_paths(origins)
    )
    assert policy.conservative is False
    assert policy.enabled is False


# ── 6. reasoning replay 跳过压缩改为显式 opt-in（#151e / #167）─────────


def _model_cfg(model: str, **compression) -> dict:
    cfg: dict = {"model": {"default": model}}
    if compression:
        cfg["context"] = {"compression": dict(compression)}
    return cfg


@pytest.mark.parametrize(
    "model", ["deepseek-flash", "deepseek-v4.1", "gpt-6.3-astra", "gpt-6"]
)
def test_reasoning_models_compress_by_default(model):
    """压缩是默认标配：flag 缺省 ⇒ reasoning 模型族同样默认 enabled=True（#167）。"""
    policy = compression_policy(_model_cfg(model))
    assert policy.enabled is True
    assert policy.reasoning_history_preserved is False
    assert policy.disabled_reason is None
    assert "reasoning replay" not in policy.describe()


@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-6.3-astra"])
def test_preserve_reasoning_flag_skips_compression(model):
    """显式 opt-in：preserve_reasoning_history: true ⇒ 跳过压缩 + 标记原因。"""
    policy = compression_policy(
        _model_cfg(model, preserve_reasoning_history=True)
    )
    assert policy.enabled is False
    assert policy.reasoning_history_preserved is True
    assert policy.disabled_reason == "reasoning_replay"
    assert "reasoning replay" in policy.describe()
    assert "preserve_reasoning_history" in policy.describe()
    payload = policy.to_json()
    assert payload["enabled"] is False
    assert payload["reasoning_history_preserved"] is True
    assert payload["disabled_reason"] == "reasoning_replay"


@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-6.3-astra"])
def test_preserve_reasoning_flag_explicit_enabled_true_wins(model):
    """flag true + 显式声明 enabled: true ⇒ 用户明确要压缩，优先于 flag。"""
    policy = compression_policy(
        _model_cfg(
            model, enabled=True, preserve_reasoning_history=True
        ),
        declared_paths={
            "context.compression.enabled",
            "context.compression.preserve_reasoning_history",
        },
    )
    assert policy.enabled is True
    assert policy.reasoning_history_preserved is False
    assert policy.disabled_reason is None


@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-6.3-astra"])
def test_flag_false_explicit_false_is_disabled_plainly(model):
    policy = compression_policy(
        _model_cfg(
            model, enabled=False, preserve_reasoning_history=False
        ),
        declared_paths={
            "context.compression.enabled",
            "context.compression.preserve_reasoning_history",
        },
    )
    assert policy.enabled is False
    assert policy.disabled_reason is None
    assert policy.reasoning_history_preserved is True


@pytest.mark.parametrize("model", ["deepseek-flash", "gpt-6.3-astra"])
def test_flag_true_explicit_false_is_disabled_without_replay_reason(model):
    """flag true + 显式 enabled: false ⇒ 照旧关（用户自己关的），不标 reasoning_replay。"""
    policy = compression_policy(
        _model_cfg(
            model, enabled=False, preserve_reasoning_history=True
        ),
        declared_paths={
            "context.compression.enabled",
            "context.compression.preserve_reasoning_history",
        },
    )
    assert policy.enabled is False
    assert policy.disabled_reason is None
    assert policy.reasoning_history_preserved is True


@pytest.mark.parametrize("model", ["gpt-4o", "claude-3-5-sonnet", "deepseek-chat"])
def test_non_reasoning_model_ignores_preserve_flag(model):
    """非 reasoning 模型族 + flag true ⇒ 该 flag 不适用，保持默认压缩开、不报错。"""
    policy = compression_policy(
        _model_cfg(model, preserve_reasoning_history=True)
    )
    assert policy.enabled is True
    assert policy.reasoning_history_preserved is False
    assert policy.disabled_reason is None


def test_preserve_flag_with_declared_paths_none_disables():
    """declared_paths=None + flag true + reasoning ⇒ opt-in 已明确，无需 declared。"""
    policy = compression_policy(
        _model_cfg("deepseek-flash", preserve_reasoning_history=True),
        declared_paths=None,
    )
    assert policy.enabled is False
    assert policy.disabled_reason == "reasoning_replay"


def test_default_flag_with_declared_paths_none_stays_enabled():
    policy = compression_policy(_model_cfg("deepseek-flash"), declared_paths=None)
    assert policy.enabled is True
    assert policy.disabled_reason is None


def test_flag_true_with_explicit_false_and_tuning_keys_skips_compression():
    """flag true + 显式 false + 调参键：v0.2.2 会保守保持开，opt-in 压过它。"""
    policy = compression_policy(
        _model_cfg(
            "deepseek-flash",
            enabled=False,
            threshold=0.6,
            preserve_reasoning_history=True,
        ),
        declared_paths={
            "context.compression.enabled",
            "context.compression.threshold",
            "context.compression.preserve_reasoning_history",
        },
    )
    assert policy.enabled is False
    assert policy.conservative is False
    assert policy.disabled_reason == "reasoning_replay"


def test_flag_false_with_explicit_false_and_tuning_keys_conservatively_enabled():
    """flag 缺省：conservative 规则恢复 v0.2.2（reasoning 模型族也保守保持开）。"""
    policy = compression_policy(
        _model_cfg("deepseek-flash", enabled=False, threshold=0.6),
        declared_paths={
            "context.compression.enabled",
            "context.compression.threshold",
        },
    )
    assert policy.enabled is True
    assert policy.conservative is True
    assert policy.disabled_reason is None


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("deepseek-flash", True),
        ("deepseek-v4.1", True),
        ("deepseek-v4.1-pro", True),
        ("gpt-6.3-astra", True),
        ("gpt-6", True),
        ("gpt-60", False),
        ("deepseek-v4.10", False),
        ("deepseek-chat", False),
        ("gpt-4o", False),
    ],
)
def test_requires_reasoning_history_preserved_helper(model, expected):
    from shepherd.providers.provider_dialect import (
        requires_reasoning_history_preserved,
    )

    assert requires_reasoning_history_preserved(model) is expected


def test_reasoning_skip_logged_once_per_model(caplog):
    import logging

    reset_window_warnings()
    with caplog.at_level(logging.INFO, logger="shepherd.context.window"):
        compression_policy(_model_cfg("deepseek-flash", preserve_reasoning_history=True))
        compression_policy(_model_cfg("deepseek-flash", preserve_reasoning_history=True))
    hits = [r for r in caplog.records if "reasoning replay" in r.getMessage()]
    assert len(hits) == 1


def test_runtime_reasoning_profile_from_origins_default_enabled(tmp_path):
    """真实配置文件面：未写 enabled / flag 的 deepseek-flash ⇒ 默认压缩开（#167）。"""
    from shepherd.config_loader import load_profile_config_with_origin

    home = _profile_home(
        tmp_path,
        "model:\n  default: deepseek-flash\ncontext:\n  compression:\n    threshold: 0.6\n",
    )
    config, origins = load_profile_config_with_origin("alpha", str(home))
    policy = compression_policy(
        config, declared_paths=declared_config_paths(origins)
    )
    assert policy.enabled is True
    assert policy.disabled_reason is None


def test_runtime_reasoning_profile_from_origins_opt_in(tmp_path):
    """真实配置文件面：显式 preserve_reasoning_history: true ⇒ 关闭 + 标记。"""
    from shepherd.config_loader import load_profile_config_with_origin

    home = _profile_home(
        tmp_path,
        "model:\n  default: deepseek-flash\ncontext:\n  compression:\n"
        "    preserve_reasoning_history: true\n",
    )
    config, origins = load_profile_config_with_origin("alpha", str(home))
    policy = compression_policy(
        config, declared_paths=declared_config_paths(origins)
    )
    assert policy.enabled is False
    assert policy.disabled_reason == "reasoning_replay"
