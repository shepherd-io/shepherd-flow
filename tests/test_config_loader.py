"""config_loader v2 单测 — defaults.yaml 收敛为代码内置 DEFAULT_CONFIG。

覆盖：defaults.yaml 可选（缺失不抛错）/ 文件覆盖内置 / 合并顺序 / 基线用途 /
开源红线（内置默认不含内部绝对路径与实例名）。
"""

from __future__ import annotations

import os

import pytest
import yaml

from shepherd.config_loader import (
    DEFAULT_CONFIG,
    DEFAULT_MAX_TURNS,
    load_defaults,
    load_profile_config,
)


def _write_yaml(base: str, rel: str, data: dict) -> None:
    """在临时 SHEPHERD_HOME 下写一个 yaml 文件（自动建目录）。"""
    path = os.path.join(base, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        yaml.safe_dump(data, f, allow_unicode=True)


def _mk_profile(base: str, profile_id: str, cfg: dict) -> None:
    _write_yaml(base, f"profiles/{profile_id}/profile.yaml", cfg)


# ── Layer 0/1：内置默认 + 可选 defaults.yaml ──────────────

def test_load_profile_config_works_without_defaults_file(tmp_path):
    """defaults.yaml 缺失不再抛 FileNotFoundError —— 内置默认兜底。"""
    _mk_profile(tmp_path, "alice", {"model": {"default": "m1"}})
    cfg = load_profile_config("alice", str(tmp_path))

    assert cfg["profile"]["id"] == "alice"
    # 内置默认生效
    assert cfg["providers"]["deepseek"]["type"] == "anthropic"
    assert cfg["runtime"]["max_turns"] == 120
    assert cfg["deployment"]["gateway_mode"] == "shared"
    assert cfg["capabilities"]["toolsets"] == ["file", "terminal", "web", "messaging"]
    assert cfg["security"]["approval_mode"] == "smart"
    # profile 覆盖
    assert cfg["model"]["default"] == "m1"


def test_defaults_file_overlays_embedded(tmp_path):
    """defaults.yaml 存在时覆盖内置默认（向后兼容旧实例）。"""
    _write_yaml(tmp_path, "defaults.yaml", {
        "runtime": {"max_turns": 99},
        "model": {"provider": "doubao"},
    })
    _mk_profile(tmp_path, "bob", {})
    cfg = load_profile_config("bob", str(tmp_path))

    assert cfg["runtime"]["max_turns"] == 99      # 文件覆盖
    assert cfg["model"]["provider"] == "doubao"   # 文件覆盖（部分字段）
    assert cfg["runtime"]["gateway_timeout"] == 600  # 未覆盖字段保留内置默认


def test_merge_order_embedded_defaults_shared_profile(tmp_path):
    """合并顺序：profile > shared > defaults 文件 > 内置默认。"""
    _write_yaml(tmp_path, "defaults.yaml", {
        "security": {"approval_mode": "smart"},
        "runtime": {"max_turns": 33},
    })
    _write_yaml(tmp_path, "shared.yaml", {
        "security": {"approval_mode": "off"},
        "language": "zh",
    })
    _mk_profile(tmp_path, "carol", {
        "security": {"approval_mode": "strict"},
        "model": {"default": "m2"},
    })
    cfg = load_profile_config("carol", str(tmp_path))

    assert cfg["security"]["approval_mode"] == "strict"  # profile 最高优先
    assert cfg["language"] == "zh"                        # shared 提供
    assert cfg["runtime"]["max_turns"] == 33              # defaults 文件提供
    assert cfg["model"]["default"] == "m2"                # profile 提供


def test_profile_config_missing_still_raises(tmp_path):
    """profile.yaml 仍为必填 —— 缺失继续抛 FileNotFoundError。"""
    with pytest.raises(FileNotFoundError):
        load_profile_config("ghost", str(tmp_path))


# ── load_defaults（Profile 创建基线） ────────────────────

def test_load_defaults_without_file_returns_embedded(tmp_path):
    """load_defaults 在 defaults.yaml 缺失时返回内置基线。"""
    d = load_defaults(str(tmp_path))
    assert d["providers"]["deepseek"]["base_url"].startswith("https://")
    assert d["capabilities"]["skills_dirs"] == ["skills/"]
    assert d["deployment"]["gateway_mode"] == "shared"


def test_load_defaults_with_file_overlays(tmp_path):
    """load_defaults 在 defaults.yaml 存在时以文件覆盖。"""
    _write_yaml(tmp_path, "defaults.yaml", {"runtime": {"max_turns": 7}})
    d = load_defaults(str(tmp_path))
    assert d["runtime"]["max_turns"] == 7
    # 压缩恒开的旧行为用 enabled: true 表达（不是 false —— false 现在是「真不压缩」）
    assert d["context"]["compression"]["enabled"] is True


# ── §十二 决策表：cron_enabled 默认开启（且关得掉） ──────────

def test_cron_enabled_default_on(tmp_path):
    """不传 deployment.cron_enabled 时默认为 True —— 定时默认开启。

    依据 docs/design/scheduling.md §十二：默认关造成的是「不可发现的缺失」，
    用户不知道自己缺这个功能就不会去开（实证：系统任务过期 25 天未运行无人察觉）。
    """
    assert DEFAULT_CONFIG["deployment"]["cron_enabled"] is True

    # 三层合并后仍为 True：profile.yaml 不写 cron_enabled 即继承内置默认
    _write_yaml(tmp_path, "shared.yaml", {"language": "zh"})     # shared 层也不提它
    _mk_profile(tmp_path, "default-on", {"model": {"default": "m1"}})
    cfg = load_profile_config("default-on", str(tmp_path))
    assert cfg["deployment"]["cron_enabled"] is True

    # Profile 创建基线（load_defaults）同样默认开启
    assert load_defaults(str(tmp_path))["deployment"]["cron_enabled"] is True


def test_cron_enabled_explicit_false_can_disable(tmp_path):
    """显式 false 能关掉 —— 默认开启不等于关不掉（profile 层优先级最高）。"""
    _mk_profile(tmp_path, "off", {
        "deployment": {"cron_enabled": False},
        "model": {"default": "m1"},
    })
    cfg = load_profile_config("off", str(tmp_path))
    assert cfg["deployment"]["cron_enabled"] is False


# ── 默认轮次 120：默认值 / 显式覆盖 / 单一真源 ──────────────

def test_max_turns_default_is_120(tmp_path):
    """内置默认轮次 = 120：未显式配置的 Profile 生效值即 120。

    来由：20 是测试期刻意压低的控本值，实测会让稍长的任务执行一半就被轮次
    耗尽切断；60 仍不够（GitHub #17 实测 160 次工具调用烧穿 60 轮），2026-12
    放宽到 120，硬闸为校验上限 MAX_TURNS_MAX = 200。
    """
    assert DEFAULT_CONFIG["runtime"]["max_turns"] == 120

    _mk_profile(tmp_path, "unset", {"model": {"default": "m1"}})
    cfg = load_profile_config("unset", str(tmp_path))
    assert cfg["runtime"]["max_turns"] == 120             # 未配置 → 继承内置默认

    # Profile 创建基线同样为 120
    assert load_defaults(str(tmp_path))["runtime"]["max_turns"] == 120


def test_max_turns_default_has_single_source():
    """DEFAULT_MAX_TURNS 是内置默认的单一真源（loop 兜底值 / 校验阈值同源引用）。"""
    assert DEFAULT_MAX_TURNS == DEFAULT_CONFIG["runtime"]["max_turns"] == 120


def test_max_turns_profile_override_wins(tmp_path):
    """显式覆盖路径未被破坏：Profile 级 runtime.max_turns 优先于内置默认。"""
    _mk_profile(tmp_path, "long", {
        "runtime": {"max_turns": 30},
        "model": {"default": "m1"},
    })
    cfg = load_profile_config("long", str(tmp_path))
    assert cfg["runtime"]["max_turns"] == 30


# ── 开源红线：DEFAULT_CONFIG 无内部信息 ──────────────────

def test_embedded_defaults_oss_clean():
    """DEFAULT_CONFIG 进开源仓库：无内部绝对路径、无实例羊名、无 workspace 硬默认。"""
    blob = str(DEFAULT_CONFIG)
    assert "/home/" not in blob
    assert "/ubuntu" not in blob
    # 内置默认不得把任何 profile 实例写死 —— 用通用示例名探测（开源友好）
    for internal in ("alice", "bob", "carol", "dave", "mallory"):
        assert internal not in blob
    # 工作区只允许落**布局模式**（team/solo），主机路径仍不设内置默认
    # （workspace.path 由 shared/profile/SHEPHERD_WORKSPACE 提供）
    assert "path" not in DEFAULT_CONFIG["workspace"]
    assert DEFAULT_CONFIG["workspace"]["mode"] == "team"
