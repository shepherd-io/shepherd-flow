"""未知键校验 · Unknown-key validation（``validate_config`` 新增的一档）.

设计：``docs/design/configuration.md`` §四「配置校验」。

三件事被钉死：

1. **拼错键不再是绿灯**：``model.context_lenght`` 必须报出来，并建议
   ``model.context_length`` —— 「validate 通过」不能只证明没写坏。
2. **豁免命名空间不误报**：``profile.*`` / ``providers.*`` /
   ``deployment.<platform>.*`` / ``custom.*`` / ``x-*`` 是 Profile 与平台自管的
   动态空间，schema 没有它们不是错。
3. **判定口径唯一**：认不认得看 ``CONFIG_SCHEMA``，豁不豁免看 ``is_exempt``，
   有没有消费者看 ``config_consumers.scan_consumers``，近似键看 ``difflib``。
   这里只测「组合出来的结论」，不重复测那四个真源本身。

另有一条**回归闸门**：存量实例里 schema 未登记的三个键（baseline）不得被判成
「疑似拼写错误」—— 否则后续卡把近似键升成 error 时，存量 profile 会一开就红。

``capabilities.capability_domains`` 已随 #102 M4 登记进 ``CONFIG_SCHEMA``，从 baseline 里移除 —— 现在它是**已知键**（不再是 UNKNOWN_KEY）。
"""

from __future__ import annotations

import pytest

from shepherd.config_consumers import ConsumerScan
from shepherd.config_validator import (
    TYPO_KEY_CODE,
    TYPO_SEVERITY,
    UNKNOWN_KEY_CODE,
    validate_config,
)

#: 与 ``profile validate`` 同口径的最小合法配置（必需键齐全）。
_BASE: dict = {
    "profile": {"id": "tester", "name": "Tester"},
    "model": {"default": "m1", "api_key_env": "TEST_KEY", "context_length": 128_000},
    "deployment": {"gateway_mode": "shared"},
    "security": {"approval_mode": "smart"},
}

#: 存量实例的基线：真实 profile.yaml / shared.yaml 里 schema 未登记的键。
BASELINE_UNKNOWN = (
    "mode",
    "model.providers.deepseek.base_url",
    "model.providers.doubao.base_url",
)

#: #102 M4 起登记进 schema 的能力域声明键（原属 baseline）。
CAPABILITY_DOMAINS_KEY = "capabilities.capability_domains"


def _unknown_issues(config: dict, declared_keys=None):
    """只取未知键那两档（其它规则的本事由各自用例负责）。"""
    return [
        issue
        for issue in validate_config(config, declared_keys=declared_keys)
        if issue.code in {UNKNOWN_KEY_CODE, TYPO_KEY_CODE}
    ]


def _base_copy() -> dict:
    """最小合法配置的可改副本（顶层与二级 dict 都复制，免得污染 ``_BASE``）。"""
    return {
        key: dict(value) if isinstance(value, dict) else value
        for key, value in _BASE.items()
    }


def _set(config: dict, path: str, value) -> None:
    """按点分路径**逐层**写入（父块已存在就复用，不整块替换）。"""
    node = config
    segments = path.split(".")
    for segment in segments[:-1]:
        child = node.get(segment)
        if not isinstance(child, dict):
            child = node[segment] = {}
        node = child
    node[segments[-1]] = value


def _with(path: str, value) -> dict:
    """把 ``path`` 写进一份最小合法配置。"""
    config = _base_copy()
    _set(config, path, value)
    return config


# ── 1. 拼错键：报出来 + 给建议键名 ──────────────────────────

def test_typo_key_is_reported_with_suggestion():
    """``context_lenght`` ⇒ 未知 + 建议 ``context_length``（验收 1）。"""
    issues = _unknown_issues(_with("model.context_lenght", 524_288))
    assert len(issues) == 1
    issue = issues[0]
    assert issue.path == "model.context_lenght"
    assert issue.code == TYPO_KEY_CODE
    assert "model.context_length" in issue.message


def test_typo_severity_is_the_staged_tier():
    """本卡只开 warning 档：近似键的级别 == ``TYPO_SEVERITY``（后续卡改常量升 error）。"""
    issues = _unknown_issues(_with("model.context_lenght", 524_288))
    assert issues[0].severity == TYPO_SEVERITY


def test_typo_detected_without_declared_keys():
    """没给 ``declared_keys`` 时退化为看合并配置的叶子，判据不变。"""
    issues = _unknown_issues(_with("model.context_lenght", 524_288), declared_keys=None)
    assert [issue.code for issue in issues] == [TYPO_KEY_CODE]


def test_misspelled_parent_segment_is_suggested():
    """父段也拼错（``modle``）时走同深度全表比，仍给出完整建议路径。"""
    issues = _unknown_issues(_with("modle.context_length", 524_288))
    assert issues and issues[0].code == TYPO_KEY_CODE
    assert "model.context_length" in issues[0].message


# ── 2. 豁免命名空间：不误报（验收 2）─────────────────────────

@pytest.mark.parametrize(
    "path",
    [
        "profile.mood",                        # Profile 自管
        "providers.local-vllm.base_url",       # 动态 provider 注册表
        "providers.local-vllm.whatever",       # 连名字都不认识也一样豁免
        "deployment.feishu.app_id_env",        # 平台块
        "deployment.feishu.something_new",     # 平台块里的新键
        "custom.anything",                     # 部署者自留地
        "x-experimental",                      # x- 前缀
    ],
)
def test_exempt_namespaces_are_not_reported(path: str):
    assert _unknown_issues(_with(path, "whatever")) == []


def test_deployment_top_level_is_still_checked():
    """豁免只到 ``deployment.<platform>.`` —— 顶层 ``deployment.*`` 仍受 schema 管。"""
    issues = _unknown_issues(_with("deployment.gateway_modes", ["shared"]))
    assert [issue.path for issue in issues] == ["deployment.gateway_modes"]


# ── 3. 非豁免命名空间里的未知键 ────────────────────────────

def test_unknown_key_in_known_namespace_is_warning():
    """既不像任何已知键、又不在豁免域 ⇒ 普通未知键（warning，不建议改名）。"""
    issues = _unknown_issues(_with("runtime.experimental_knob", 1))
    assert len(issues) == 1
    issue = issues[0]
    assert issue.code == UNKNOWN_KEY_CODE
    assert issue.severity == "warning"
    assert "建议改为" not in issue.message


def test_null_valued_typo_is_reported():
    """值为 ``null`` 的拼错键也要报 —— ``origins`` 会跳过 None 写入，只信它就漏了.

    回归点：``context_lenght: null`` 是**最常见**的形态（键还没填值），而
    ``_record_layer(skip_none=True)`` 让它在 ``declared_keys`` 里根本不出现。
    因此扫描面必须是「合并视图 ∪ declared_keys」。
    """
    issues = _unknown_issues(
        _with("model.context_lenght", None),
        declared_keys=["model.default", "profile.id"],  # 故意不含拼错的键
    )
    assert [issue.code for issue in issues] == [TYPO_KEY_CODE]
    assert "model.context_length" in issues[0].message


def test_capability_domains_is_a_known_key():
    """#102 M4：``capabilities.capability_domains`` 已登记 ⇒ 不再是 UNKNOWN_KEY."""
    assert _unknown_issues(_with(CAPABILITY_DOMAINS_KEY, ["devops"])) == []


def test_clean_config_has_no_unknown_keys():
    """最小合法配置不该出现未知键（防止这一档对所有配置一律开火）。"""
    assert _unknown_issues(_BASE) == []


# ── 4. 消费者的两种例外：有效键 / 动态块 ────────────────────

def _fake_scan(monkeypatch, refs=None, dynamic_blocks=()):
    """替换消费者扫描（仍是同一个 ``ConsumerScan`` 类型，不造第二套结构）。"""
    scan = ConsumerScan(
        refs=dict(refs or {}),
        dynamic_blocks=frozenset(dynamic_blocks),
        files_scanned=1,
    )
    monkeypatch.setattr(
        "shepherd.config_consumers.scan_consumers", lambda *a, **k: scan
    )


def test_consumed_key_is_not_suggested_away(monkeypatch):
    """代码里有读取点 ⇒ 是有效键（只是没登记），文案必须拦着人「别当拼写错误删掉」。"""
    _fake_scan(monkeypatch, refs={"runtime.experimental_knob": ("core/loop.py:42",)})
    issues = _unknown_issues(_with("runtime.experimental_knob", 1))
    assert len(issues) == 1
    assert issues[0].code == UNKNOWN_KEY_CODE
    assert "core/loop.py:42" in issues[0].message
    assert "建议改为" not in issues[0].message


def test_dynamic_block_note(monkeypatch):
    """所属块被变量键整体读取 ⇒ 不判死，只能提示「静态扫描看不见」。"""
    _fake_scan(monkeypatch, dynamic_blocks={"runtime"})
    issues = _unknown_issues(_with("runtime.experimental_knob", 1))
    assert "动态" in issues[0].message or "变量键" in issues[0].message


# ── 5. 存量基线：不得被判成拼写错误 ────────────────────────

@pytest.mark.parametrize("path", BASELINE_UNKNOWN)
def test_existing_unknown_keys_are_not_typos(path: str):
    """存量未登记键（baseline）必须落在 UNKNOWN_KEY 档，永远不升级成 error。"""
    issues = _unknown_issues(_with(path, "x"))
    assert len(issues) == 1
    assert issues[0].code == UNKNOWN_KEY_CODE, (
        f"{path} 被判成了近似键 —— 后续升 error 档时存量 profile 会一开就红"
    )
    assert issues[0].severity == "warning"


def test_baseline_produces_no_errors():
    """整份 baseline 拼在一起也只有 warning —— 存量配置零新增 error（验收 3 的单测面）。"""
    config = _base_copy()
    for path in BASELINE_UNKNOWN:
        _set(config, path, "x")
    issues = validate_config(config)
    unknown = [issue for issue in issues if issue.code in {UNKNOWN_KEY_CODE, TYPO_KEY_CODE}]
    assert sorted(issue.path for issue in unknown) == sorted(BASELINE_UNKNOWN)
    assert [issue for issue in issues if issue.severity == "error"] == []
