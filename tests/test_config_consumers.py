"""消费者扫描器 · ``config_consumers`` 的四类形态与真实仓库不变量.

为什么单列一组用例：``get`` 的 ``dead`` / 事实表的消费者列都**只**信任这份扫描。
扫描器错了，死键就成了谎 —— 所以它自己必须被钉住。

合成样本（每种读取形态一份）钉住「认得出来」；真实仓库不变量钉住
「认得对」（``capabilities.toolsets`` 确实没人读，``model.fallback`` 经
子树选择器被读，不能被误判成死键）。
"""

from __future__ import annotations

import textwrap

from shepherd.config_consumers import package_root, scan_consumers


def _write(root, relative: str, source: str):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(source), encoding="utf-8")
    return path


def _scan(tmp_path, files: dict[str, str]):
    base = tmp_path / "src" / "shepherd"
    base.mkdir(parents=True, exist_ok=True)
    for relative, source in files.items():
        _write(base, relative, source)
    return scan_consumers(base)


# ── 形态 1/2：两个读入口 + 模块常量 + 包装函数 ─────────────────


def test_entry_calls_and_constants_are_resolved(tmp_path):
    scan = _scan(
        tmp_path,
        {
            "a.py": """
                from shepherd.config_loader import load_feature_flag

                FLAG = "demo.direct.enabled"
                WRAPPED = "demo.wrapped.enabled"

                def _load(path, agent=""):
                    return load_feature_flag(path, agent=agent)

                def on():
                    return _load(WRAPPED, "x")

                def raw():
                    return load_feature_flag(FLAG, agent="x")
            """,
        },
    )
    assert scan.refs_for("demo.direct.enabled")
    assert scan.refs_for("demo.wrapped.enabled")  # 包装函数：常量在**调用点**回填
    assert scan.files_scanned == 1


# ── 形态 3：合并配置的链式访问（含 try 块里的赋值）─────────────


def test_loader_chain_and_try_block_assignments(tmp_path):
    scan = _scan(
        tmp_path,
        {
            "g.py": """
                from shepherd.config_loader import load_profile_config

                cfg = load_profile_config("p")

                def build():
                    try:
                        ack = (cfg.get("runtime") or {}).get("ack") or {}
                    except Exception:
                        ack = {}
                    mode = ack.get("mode", "reaction")
                    return mode, cfg.get("model", {}).get("context_length", 128000)
            """,
        },
    )
    assert scan.refs_for("runtime.ack.mode")
    assert scan.refs_for("model.context_length")


# ── 形态 4：子树选择器函数 ────────────────────────────────────


def test_subtree_selector_functions_are_followed(tmp_path):
    scan = _scan(
        tmp_path,
        {
            "s.py": """
                def _model_block(cfg):
                    block = cfg.get("model")
                    return block if isinstance(block, dict) else {}

                def first(cfg):
                    model_cfg = _model_block(cfg)
                    return model_cfg.get("fallback") or []
            """,
        },
    )
    assert scan.refs_for("model.fallback")


# ── 变量键 ⇒ 动态块（不判死，也不给假行号）────────────────────


def test_variable_key_marks_dynamic_block(tmp_path):
    scan = _scan(
        tmp_path,
        {
            "d.py": """
                KEYS = ("a", "b")

                def limits(cfg):
                    block = cfg.get("tools") or {}
                    return {key: block.get(key) for key in KEYS}
            """,
        },
    )
    assert "tools" in scan.dynamic_blocks
    assert scan.is_dynamic("tools.file_read.direct_max_bytes")
    assert scan.refs_for("tools.file_read.direct_max_bytes") == []


# ── 展示层不算消费者 ─────────────────────────────────────────


def test_profile_cli_is_not_a_consumer(tmp_path):
    scan = _scan(
        tmp_path,
        {
            "profile_cli/display.py": """
                def show(cfg):
                    return cfg.get("capabilities", {}).get("toolsets")
            """,
        },
    )
    assert scan.refs_for("capabilities.toolsets") == []
    assert scan.files_scanned == 0


# ── 真实仓库不变量 ───────────────────────────────────────────


def test_real_repo_scan_is_grounded():
    scan = scan_consumers(package_root())
    assert scan.files_scanned > 100
    # 真被读：链式访问的启动期键
    assert scan.refs_for("model.context_length")
    # 真被读但**没有字面量**：经子树选择器（`_model_block`）
    assert scan.refs_for("model.fallback")
    # 真没人读：死键的代表（压缩四键已在「生效面」接线，不在此列；
    # 工具可见性三键已在 ``core/loop.py::_apply_tool_visibility`` 接线）
    for key in (
        "capabilities.toolsets",
        "runtime.streaming",
    ):
        assert scan.refs_for(key) == [], key
        assert not scan.is_dynamic(key), key


def test_real_repo_scan_sees_wired_compression_keys():
    """压缩键接线后必须被扫描看见（否则事实表会把活键报成死键）."""
    scan = scan_consumers(package_root())
    for key in (
        "context.compression.enabled",
        "context.compression.threshold",
        "context.compression.protect_last_n",
    ):
        assert scan.refs_for(key), key
    # target_ratio 已退役（#616）：全仓无读取点（schema 的弃用说明不算读取）
    assert scan.refs_for("context.compression.target_ratio") == []
