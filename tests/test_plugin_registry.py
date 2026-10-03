"""平台注册表 + 清单骨架 · Plugin registry & manifest skeleton.

范围（只写不决策）：注册表只被**写入**，不参与任何运行时决策 —— 唯一允许的
消费点是 ``delivery_channels.default_transport_factory`` 的查表分支，且它带
**逐字保留**的老路径兜底。因此本文件除登记面之外，重点守两件事：

1. **未登记 / 认不出 ⇒ 明确报错**（fail-closed：静默回落会伪装成「这平台本来
   就没功能」，也会让「配置写错」无声无息）；
2. **注册表为空时行为与改动前逐字一致** —— 兜底分支仍生效。这是「行为逐字不变」
   的机器可读证据：插件登记是**加法**，删掉登记不会改变任何行为。

配置面守一条：**按 profile 取值不串味**（传谁的 deployment 就解析谁的），
未声明的配置键**不进**插件视野。
"""

from __future__ import annotations

import logging

import pytest

from shepherd.gateway.adapter_base import InboundMessage
from shepherd.gateway.delivery_channels import (
    FeishuTransport,
    default_transport_factory,
)
from shepherd.gateway.feishu_adapter import FeishuAdapter
from shepherd.plugins.platforms.flute.adapter import FluteAdapter

# 牧笛通道随插件化搬进插件目录（S4）：断言对象仍是**同一个**实现，只是换位置。
from shepherd.plugins.platforms.flute.transport import FluteTransport
from shepherd.plugins import manifest as plugin_manifest
from shepherd.plugins import registry


@pytest.fixture(autouse=True)
def _clean_registry():
    """每条用例前后都把注册表复位 —— 全局单例防串味。"""
    registry.reset_for_tests()
    yield
    registry.reset_for_tests()


def _inbound(platform: str) -> InboundMessage:
    return InboundMessage(
        platform=platform,
        message_id="m1",
        user_id="u1",
        chat_id="c1",
        chat_type="dm",
        content="hi",
    )


# ── 登记面 ────────────────────────────────────────────────────────────


def test_registry_lists_both_bundled_platforms():
    """两个内置平台都登记上了（各由自己的插件目录登记，核心没写平台名）。"""
    assert registry.registered_platforms() == ["feishu", "flute"]
    assert registry.get_platform("feishu").label == "飞书"
    assert registry.get_platform("flute").label == "牧笛"


def test_entries_expose_factory_capabilities_and_no_send_handler_yet():
    flute = registry.get_platform("flute")
    assert callable(flute.factory)
    assert callable(flute.transport_factory)
    # 工具面转发尚未启用：老路径仍是唯一出口。
    assert flute.send_handler is None
    # 能力取自清单（牧笛是纯文本 A2A：无富形态 / 不支持 reaction / 不能编辑）。
    assert flute.capabilities.rich is False
    assert flute.capabilities.reaction is False
    feishu = registry.get_platform("feishu")
    assert feishu.capabilities.rich is True
    assert feishu.capabilities.edit is True
    assert feishu.capabilities.edit_limit == 20


def test_adapter_factory_builds_adapter_from_manifest_config():
    flute = registry.get_platform("flute").build(profile="alpha")
    assert isinstance(flute, FluteAdapter)
    # 清单默认值（与网关老路径同键同默认值）。
    assert flute.endpoint == "http://localhost:8765"
    assert flute.channels == ["bug-reports", "task-queue", "general"]
    # 出站身份由**插件**拼，不再由网关代劳。
    assert flute.agent_id == "shepherd:alpha"
    assert flute.flute_token == ""

    feishu = registry.get_platform("feishu").build(
        profile="alpha", config={"app_id": "cli_demo", "app_secret": "demo-secret"}
    )
    assert isinstance(feishu, FeishuAdapter)
    assert feishu.app_id == "cli_demo"


def test_registered_config_wins_over_manifest_default():
    flute = registry.get_platform("flute").build(
        profile="beta",
        config={"endpoint": "http://beta.example", "channels": ["c1"], "flute_token": "tok"},
    )
    assert flute.endpoint == "http://beta.example"
    assert flute.channels == ["c1"]
    assert flute.flute_token == "tok"
    assert flute.agent_id == "shepherd:beta"


def test_register_platform_validates_arguments():
    def _factory(spec):  # pragma: no cover - 仅为「可调用」断言
        return spec

    with pytest.raises(ValueError):
        registry.register_platform(
            "", _factory, label="x", capabilities={}, transport_factory=_factory
        )
    with pytest.raises(TypeError):
        registry.register_platform(
            "x", None, label="x", capabilities={}, transport_factory=_factory
        )
    with pytest.raises(TypeError):
        registry.register_platform("x", _factory, label="x", capabilities={}, transport_factory="nope")
    with pytest.raises(ValueError):
        registry.register_platform(
            "x", _factory, label="   ", capabilities={}, transport_factory=_factory
        )


def test_register_platform_accepts_capability_mapping_and_send_handler():
    async def _handler(**kwargs):  # pragma: no cover - 仅为「可调用」断言
        return "ok"

    registry.register_platform(
        "extra",
        lambda spec: spec,
        label="额外平台",
        capabilities={"rich": True, "max_len": 9},
        transport_factory=lambda: None,
        send_handler=_handler,
    )
    entry = registry.get_platform("extra")
    assert entry.capabilities.rich is True
    assert entry.capabilities.max_len == 9
    assert entry.send_handler is _handler


def test_reset_for_tests_clears_registrations_and_rediscovers():
    registry.register_platform(
        "dummy", lambda spec: None, label="假平台", capabilities={}, transport_factory=lambda: None
    )
    assert "dummy" in registry.registered_platforms()
    registry.reset_for_tests()
    # 清空后重新发现内置插件（调用方不需要手动回填）。
    assert registry.registered_platforms() == ["feishu", "flute"]


# ── fail-closed ───────────────────────────────────────────────────────


def test_unregistered_platform_raises_with_readable_name():
    with pytest.raises(registry.UnregisteredPlatformError) as err:
        registry.get_platform("telegram")
    assert "telegram" in str(err.value)
    with pytest.raises(registry.UnregisteredPlatformError):
        registry.get_platform("")


def test_platform_of_accepts_only_explicitly_declared_platforms():
    assert registry.platform_of(_inbound("flute")) == "flute"
    assert registry.platform_of({"platform": "feishu"}) == "feishu"
    assert registry.platform_of(_inbound("FLUTE ")) == "flute"


@pytest.mark.parametrize(
    "bad",
    [
        {"event": {"type": "message"}},  # 老形态：没有显式平台字段 ⇒ 不猜
        {"platform": ""},
        {"platform": "telegram"},  # 未登记 ⇒ 拒
        "flute:peer",  # 裸串（可能只是投递目标）⇒ 不认
        None,
        object(),
    ],
)
def test_platform_of_is_fail_closed(bad):
    with pytest.raises(registry.UnregisteredPlatformError):
        registry.platform_of(bad)


def test_enabled_platforms_reads_declared_names_and_is_fail_closed():
    assert registry.enabled_platforms({"platforms": ["feishu"]}) == ["feishu"]
    assert registry.enabled_platforms({"platforms": ["flute", "feishu", "flute"]}) == [
        "flute",
        "feishu",
    ]
    assert registry.enabled_platforms(None) == []
    assert registry.enabled_platforms([]) == []
    with pytest.raises(registry.UnregisteredPlatformError):
        registry.enabled_platforms({"platforms": ["telegram"]})
    with pytest.raises(TypeError):
        registry.enabled_platforms("flute")


# ── 通道选路：查表 + 兜底 ─────────────────────────────────────────────


def test_transport_factory_uses_registered_entry():
    assert isinstance(default_transport_factory("flute:peer"), FluteTransport)
    assert isinstance(default_transport_factory("feishu:chat"), FeishuTransport)
    # 未登记的平台名 ⇒ 老路径（非 flute 一律飞书），与改动前一致。
    assert isinstance(default_transport_factory("cli:x"), FeishuTransport)


@pytest.mark.parametrize(
    "target,expected",
    [
        ("flute:peer", FluteTransport),
        # 无前缀 ⇒ 老路径当飞书会话 id（`parse_target` 的既有语义，逐字保留）。
        ("flute", FeishuTransport),
        ("FLUTE:peer", FluteTransport),
        ("feishu:chat", FeishuTransport),
        ("unknown:chat", FeishuTransport),
        ("", FeishuTransport),
    ],
)
def test_transport_factory_falls_back_to_legacy_path_when_registry_empty(
    target, expected, monkeypatch
):
    """**注册表为空 ⇒ 行为逐字不变**。

    这一条是「登记是加法」的证据：把注册表冻结成空表，老 if/else 分支照旧给出
    完全一样的通道选择结果。
    """
    registry.reset_for_tests()
    monkeypatch.setattr(registry, "_ensure_discovered", lambda: None)
    assert isinstance(default_transport_factory(target), expected)


def test_broken_plugin_manifest_falls_back_to_legacy_path_with_error_log(
    tmp_path, monkeypatch, caplog
):
    """F1 · 迁移期「新面不得拖垮老路」：插件清单坏 ⇒ **仍按老路径选通道** + 打 ERROR。

    事故面（S2 复核发现）：``_ensure_discovered()`` 抛 ``PluginLoadError``，而选道只
    捕获 ``UnregisteredPlatformError`` ⇒ **一个 ``plugin.yaml`` 的 YAML 错误打掉全平台
    出站选道**（含飞书人类回复）。改动前 ``default_transport_factory`` **永不抛异常**。

    本用例是**能失败**的守门：去掉 ``except PluginLoadError`` ⇒ 必红（异常逃出）。
    """
    pkg_root = tmp_path / "fakeplugins"
    platforms_dir = pkg_root / "platforms"
    broken = platforms_dir / "flute"
    broken.mkdir(parents=True)
    (pkg_root / "__init__.py").write_text("", encoding="utf-8")
    (platforms_dir / "__init__.py").write_text("", encoding="utf-8")
    # 「清单坏」的真实形态：YAML 解析失败（未闭合的流式序列）。
    (broken / "plugin.yaml").write_text("name: flute\nlabel: [unterminated\n", encoding="utf-8")
    (broken / "__init__.py").write_text(
        "import pathlib\nimport yaml\n"
        "yaml.safe_load(pathlib.Path(__file__).with_name('plugin.yaml').read_text())\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(registry, "_PLUGIN_PACKAGE", "fakeplugins.platforms")
    monkeypatch.setattr(registry, "PLATFORMS_DIR", platforms_dir)
    registry.reset_for_tests()

    with caplog.at_level(logging.ERROR):
        # 老的选道结果**逐字不变**：牧笛仍给牧笛通道（绝不改道），其余仍给飞书。
        assert isinstance(default_transport_factory("flute:peer"), FluteTransport)
        assert isinstance(default_transport_factory("feishu:chat"), FeishuTransport)
        assert isinstance(default_transport_factory("cli:x"), FeishuTransport)

    assert "平台插件加载失败" in caplog.text, "插件坏了却没打 ERROR（静默 ⇒ 排查时无从下手）"
    assert "falling back to legacy" in caplog.text


# ── 清单 ──────────────────────────────────────────────────────────────


def test_flute_manifest_covers_every_key_the_gateway_reads():
    flute = plugin_manifest.load_manifest("flute")
    assert flute.name == "flute"
    assert flute.label == "牧笛"
    assert flute.version
    # 网关老路径逐键读取的三个键必须全部被清单覆盖。
    assert {"endpoint", "channels", "flute_token"} <= set(flute.config_schema)
    assert flute.secret_fields == ("flute_token",)
    assert flute.provides_tools


def test_feishu_manifest_marks_app_secret_as_secret():
    feishu = plugin_manifest.load_manifest("feishu")
    assert feishu.config_schema["app_id"].required is True
    assert feishu.secret_fields == ("app_secret",)


def test_load_manifest_missing_plugin_raises():
    with pytest.raises(FileNotFoundError):
        plugin_manifest.load_manifest("no-such-platform")


def test_manifest_name_must_match_directory():
    with pytest.raises(plugin_manifest.ManifestError):
        plugin_manifest.parse_manifest("flute", {"name": "not-flute", "label": "X"})


def test_secret_field_must_not_carry_default():
    with pytest.raises(plugin_manifest.ManifestError):
        plugin_manifest.parse_manifest(
            "x",
            {
                "name": "x",
                "label": "X",
                "config_schema": {"token": {"type": "str", "secret": True, "default": "leaked"}},
            },
        )


def test_unknown_type_is_rejected():
    with pytest.raises(plugin_manifest.ManifestError):
        plugin_manifest.parse_manifest(
            "x",
            {"name": "x", "label": "X", "config_schema": {"k": {"type": "wat"}}},
        )


# ── 配置面：按 profile 取值，不串味 ───────────────────────────────────


def test_platform_config_is_resolved_per_profile_without_bleeding():
    flute = plugin_manifest.load_manifest("flute")
    profile_a = {
        "platforms": ["flute"],
        "flute": {"endpoint": "http://alpha.example", "channels": ["c-a"]},
    }
    profile_b = {
        "platforms": ["flute"],
        "flute": {"endpoint": "http://beta.example", "channels": ["c-b"], "flute_token": "tok-b"},
    }
    cfg_a = plugin_manifest.read_platform_config(flute, profile_a)
    cfg_b = plugin_manifest.read_platform_config(flute, profile_b)
    assert cfg_a["endpoint"] == "http://alpha.example"
    assert cfg_b["endpoint"] == "http://beta.example"
    assert cfg_a["channels"] == ["c-a"]
    assert cfg_b["channels"] == ["c-b"]
    # A 没登记凭据 ⇒ 取清单默认，**不串** B 的（多实例隔离）。
    assert cfg_a["flute_token"] == ""
    assert cfg_b["flute_token"] == "tok-b"
    assert cfg_a is not cfg_b

    # 只声明了别的平台 ⇒ 本平台回默认值，也**看不到**别人的配置块。
    only_feishu = plugin_manifest.read_platform_config(
        flute, {"platforms": ["feishu"], "feishu": {"app_id": "cli_demo", "app_secret": "x"}}
    )
    assert only_feishu["endpoint"] == "http://localhost:8765"


def test_only_declared_keys_reach_the_plugin(caplog):
    flute = plugin_manifest.load_manifest("flute")
    with caplog.at_level("WARNING"):
        cfg = flute.resolve_config({"endpoint": "http://x.example", "not_declared": 1})
    assert "not_declared" not in cfg
    assert set(cfg) == set(flute.config_schema)
    assert "未声明的配置键被忽略" in caplog.text


def test_missing_required_config_reports_from_manifest():
    feishu = plugin_manifest.load_manifest("feishu")
    with pytest.raises(plugin_manifest.ManifestConfigError) as err:
        feishu.resolve_config({"app_id": "cli_demo"})
    assert "app_secret" in str(err.value) and "飞书" in str(err.value)


def test_non_mapping_deployment_block_is_rejected():
    flute = plugin_manifest.load_manifest("flute")
    with pytest.raises(plugin_manifest.ManifestConfigError):
        plugin_manifest.read_platform_config(flute, {"flute": "not-a-mapping"})


def test_two_real_profiles_read_their_own_platform_config(tmp_path):
    """用真实的 Profile 配置加载器走一遍：两个 profile 各读各的，不串味。"""
    base = tmp_path / "instance"
    for pid, endpoint in (("alpha", "http://alpha.example"), ("beta", "http://beta.example")):
        profile_dir = base / "profiles" / pid
        profile_dir.mkdir(parents=True)
        (profile_dir / "profile.yaml").write_text(
            "deployment:\n"
            "  platforms: [flute]\n"
            "  flute:\n"
            f"    endpoint: {endpoint}\n",
            encoding="utf-8",
        )

    from shepherd.config_loader import load_profile_config

    flute = plugin_manifest.load_manifest("flute")
    cfg_a = load_profile_config("alpha", base_dir=str(base))
    cfg_b = load_profile_config("beta", base_dir=str(base))

    assert registry.enabled_platforms(cfg_a["deployment"]) == ["flute"]
    assert registry.enabled_platforms(cfg_b["deployment"]) == ["flute"]
    assert (
        plugin_manifest.read_platform_config(flute, cfg_a["deployment"])["endpoint"]
        == "http://alpha.example"
    )
    assert (
        plugin_manifest.read_platform_config(flute, cfg_b["deployment"])["endpoint"]
        == "http://beta.example"
    )
