"""牧笛令牌的**注入面** · ``deployment.flute.flute_token`` / ``flute_token_env``.

明文清零卡（D5 凭据规则）：密钥只允许以 ``*_env`` **引用**形式写进 ``profile.yaml``，
值放在 ``profiles/<id>/profile.env``（600）由 unit 的 ``EnvironmentFile`` 注入。

四件事必须能失败（缺一条就是回归）：

1. **引用优先** —— ``flute_token_env`` 命中即用环境变量里的值；两键并存时明文那份
   **不参与**运行时，且打一次性警告（警告里不许出现任何一方的值）。
2. **配错 ≠ 没配** —— 变量缺失 / 为空 / 名字非法 ⇒ **启动期硬失败**，报文点名
   profile 与键。静默回落会掉进 ``_ensure_token()`` 的自动登记（牧笛上多一个身份）。
3. **明文仍可读**（读兼容）—— 命中时按明文使用 + deprecation 警告到 journal。
4. **都没配** ⇒ 空串，行为与接线前逐字一致（沿用 ``_ensure_token``）。

为什么这些用例不构造真适配器：``FluteAdapter.__init__`` 会落盘 device_id / 读游标，
在测试里碰真实数据目录。这里只钉「工厂交给适配器的是哪个字符串」这一件事。
"""

from __future__ import annotations

import importlib
import json
from types import SimpleNamespace

import pytest

from shepherd.plugins import registry

#: 插件模块名（**每个用例现取** —— 见 :func:`flute_module`）
PLUGIN_MODULE = "shepherd.plugins.platforms.flute"


def flute_module():
    """取插件模块（动态取，不要模块级 import 名字）.

    ``registry.reset_for_tests()`` 之后重新发现会 ``importlib.reload`` 插件包 ——
    重执行模块体 ⇒ 类 / 函数对象换新，而**模块级 import 的引用会变成过期对象**：
    ``pytest.raises(<过期类>)`` 抓不到新类抛出的异常（实测：单跑绿、连跑红）。
    """
    return importlib.import_module(PLUGIN_MODULE)


def _resolve_flute_token(profile: str, cfg: dict) -> str:
    """调用被测函数（每次走当前模块对象）."""
    return flute_module()._resolve_flute_token(profile, cfg)


def _token_error_type() -> type:
    return flute_module().FluteTokenConfigError


@pytest.fixture(autouse=True)
def _clean_registry():
    registry.reset_for_tests()
    yield
    registry.reset_for_tests()


#: 哨兵值：任何一条日志 / 报文里出现它都算泄漏（红线）
SENTINEL = "SENTINEL-FLUTE-TOKEN-4c1f9a"


# ── ① 引用命中 ───────────────────────────────────────────────────────


def test_env_reference_resolves_from_process_environment(monkeypatch):
    monkeypatch.setenv("FLUTE_TOKEN", SENTINEL)
    assert _resolve_flute_token("demo", {"flute_token_env": "FLUTE_TOKEN"}) == SENTINEL


def test_manifest_declares_the_reference_key():
    """清单没声明 ⇒ ``resolve_config`` 会把它当「未声明键」丢掉（网关拿不到）。"""
    resolved = flute_module().MANIFEST.resolve_config({"flute_token_env": "FLUTE_TOKEN"})
    assert resolved["flute_token_env"] == "FLUTE_TOKEN"


def test_env_reference_wins_over_plaintext_and_warns_without_values(monkeypatch, capsys):
    monkeypatch.setenv("FLUTE_TOKEN", SENTINEL)
    token = _resolve_flute_token(
        "demo", {"flute_token_env": "FLUTE_TOKEN", "flute_token": "legacy-plain-value"}
    )
    assert token == SENTINEL
    out = capsys.readouterr()
    warning = out.out + out.err
    assert "WARNING" in warning and "flute_token" in warning
    assert SENTINEL not in warning, "警告里不许出现凭据值"
    assert "legacy-plain-value" not in warning, "警告里不许出现凭据值"


# ── ② 配错 ⇒ 硬失败（不回落自动登记）────────────────────────────────


def test_missing_environment_variable_is_a_hard_failure(monkeypatch):
    monkeypatch.delenv("FLUTE_TOKEN", raising=False)
    with pytest.raises(_token_error_type()) as exc:
        _resolve_flute_token("demo", {"flute_token_env": "FLUTE_TOKEN"})
    message = str(exc.value)
    assert "demo" in message, "报文必须点名是哪个 profile"
    assert "deployment.flute.flute_token_env" in message
    assert "profile.env" in message, "报文必须给出改法（值放哪）"


def test_empty_environment_variable_is_a_hard_failure(monkeypatch):
    monkeypatch.setenv("FLUTE_TOKEN", "   ")
    with pytest.raises(_token_error_type()):
        _resolve_flute_token("demo", {"flute_token_env": "FLUTE_TOKEN"})


@pytest.mark.parametrize(
    "bad_name,why",
    [
        ("FLUTE-TOKEN", "含 -，不是合法标识符"),
        ("1FLUTE_TOKEN", "以数字开头"),
        ("FLUTE TOKEN", "含空格"),
        ("DEEPSEEK_API_KEY", "不含 FLUTE（指向了别的系统的凭据）"),
    ],
)
def test_invalid_environment_variable_name_is_a_hard_failure(bad_name, why):
    with pytest.raises(_token_error_type()) as exc:
        _resolve_flute_token("demo", {"flute_token_env": bad_name})
    message = str(exc.value)
    assert "demo" in message, why
    assert bad_name in message, why


# ── ③ 明文读兼容 ─────────────────────────────────────────────────────


def test_plaintext_token_still_works_with_deprecation_warning(monkeypatch, capsys):
    monkeypatch.delenv("FLUTE_TOKEN", raising=False)
    token = _resolve_flute_token("demo", {"flute_token": "legacy-plain-value"})
    assert token == "legacy-plain-value"
    warning = "".join(capsys.readouterr())
    assert "已弃用" in warning
    assert "legacy-plain-value" not in warning, "警告里不许出现凭据值"


# ── ④ 都没配 ⇒ 空串（沿用 _ensure_token）─────────────────────────────


def test_both_absent_yields_empty_string(monkeypatch, capsys):
    monkeypatch.delenv("FLUTE_TOKEN", raising=False)
    assert _resolve_flute_token("demo", {}) == ""
    assert capsys.readouterr().out == "", "「没配」不该刷警告（迁移后这是常态）"


# ── ⑤ 工厂接线：解析结果真的交给适配器 ───────────────────────────────


def test_adapter_factory_hands_the_resolved_token_to_the_adapter(monkeypatch):
    monkeypatch.setenv("FLUTE_TOKEN", SENTINEL)
    monkeypatch.setattr(
        "shepherd.identity.agent_id", lambda profile, explicit="": f"shepherd:{profile}"
    )
    captured: dict = {}

    def fake_create(**kwargs):
        captured.update(kwargs)
        return SimpleNamespace(**kwargs)

    monkeypatch.setattr(
        "shepherd.plugins.platforms.flute.adapter.create_flute_adapter", fake_create
    )

    entry = registry.get_platform("flute")
    entry.build(profile="demo", config={"flute_token_env": "FLUTE_TOKEN"})

    assert captured["flute_token"] == SENTINEL
    assert captured["agent_id"] == "shepherd:demo"


def test_adapter_factory_failure_names_the_profile(monkeypatch):
    """启动期硬失败：网关导入期就炸 ⇒ systemd failed，不会静默注册新身份."""
    monkeypatch.delenv("FLUTE_TOKEN", raising=False)
    monkeypatch.setattr(
        "shepherd.identity.agent_id", lambda profile, explicit="": f"shepherd:{profile}"
    )
    entry = registry.get_platform("flute")
    with pytest.raises(_token_error_type()) as exc:
        entry.build(profile="demo-2", config={"flute_token_env": "FLUTE_TOKEN"})
    assert "demo-2" in str(exc.value)


def test_error_message_never_echoes_a_token_value(monkeypatch):
    """报文只点名键与变量名 —— 名字写错时也不许把那个变量**指向的值**打出来."""
    monkeypatch.setenv("DEEPSEEK_API_KEY", SENTINEL)
    with pytest.raises(_token_error_type()) as exc:
        _resolve_flute_token("demo", {"flute_token_env": "DEEPSEEK_API_KEY"})
    assert SENTINEL not in json.dumps(
        {"error": str(exc.value)}, ensure_ascii=False
    ), "报错里出现了凭据值"
