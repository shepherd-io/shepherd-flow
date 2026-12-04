"""``write_doc`` —— 固定文档根目录的 Markdown 安全落盘 · Sandboxed Markdown writer.

## 这道防线守什么

某个职责（策划）需要「把 GDD 写成文件」，但**不该**拿到通用写盘能力
（``write_file`` / ``patch`` / ``terminal`` 都不在它的白名单里）。``write_doc`` 是
那条被收窄成一条通道的能力：**单格式**（``.md`` / ``.markdown``）、**单根目录**
（``SHEPHERD_DOC_ROOT``）、**结构化 path 判定**（不吃 shell 文本）。

## 本文件守的不变式（删掉防线必须报红）

1. 根内正常写入（含子目录、含覆盖已有 ``.md``）成功，且**原子落地**（不留临时文件）。
2. ``..`` / 根外绝对路径 / symlink（叶子或父级）/ 非 md 后缀 / 目标是目录 /
   超 2 MiB / 根目录缺失 / content 不是字符串 —— **全部拒绝**，且**没有写副作用**。
3. 根目录必须由 ``SHEPHERD_DOC_ROOT`` 显式配置；未配置时拒绝写入，测试一律用临时根（不碰生产文件）。
4. **旧 Profile 工具数不变 27**，且看不见 ``write_doc``；只有白名单**显式点名**
   才装进注册表（不是「全局加装」）。
5. 点名的 Profile：``write_doc`` 可见、``write_file``/``patch``/``terminal`` 仍不可见，
   且经注册表真的能写进临时根。
6. 条件工具不污染防漂移守卫（声明存在 → 注册表缺席是设计，不是漂移）。
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from shepherd.config_loader import load_profile_config
from shepherd.core.loop import _apply_allowed_tools, _build_registry, resolve_allowed_tools
from shepherd.tools import tool_policy
from shepherd.tools.write_doc import (
    ALLOWED_SUFFIXES,
    DOC_ROOT_ENV,
    MAX_CONTENT_BYTES,
    doc_root,
    write_doc,
)

#: 白名单收窄后必须仍然**看不见**的任意写入 / 执行入口
WRITE_SURFACE = ("terminal", "process", "write_file", "patch")

#: 点名的 Profile 应当能看见的工具（用一份**与实例无关**的最小集合演示 15 个）
DOC_PROFILE_BASELINE = [
    "read_file",
    "search_files",
    "web_search",
    "db_query",
    "send_message",
    "todo",
    "skill",
    "write_signal",
    "declare_closure",
    "list_flute_agents",
    "story",
    "story_flow",
    "issue",
    "issue_flow",
]


def _cfg(**capabilities) -> dict:
    return {
        "model": {"default": "test-model", "base_url": "http://localhost"},
        "runtime": {"max_turns": 3},
        "capabilities": capabilities,
    }


def _visible(registry) -> set[str]:
    return {str(s.get("name")) for s in registry.get_schemas()}


@pytest.fixture()
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """临时文档根（**测试绝不碰生产目录**）· Temporary doc root for every test."""
    r = tmp_path / "doc-root"
    r.mkdir()
    monkeypatch.setenv(DOC_ROOT_ENV, str(r))
    return r


async def _write(path: str, content: str = "# 标题\n") -> str:
    return await write_doc["handler"](path=path, content=content)


# ══════════════════════════════════════════════════════════════════════
# ① 根目录解析：必须由环境变量显式配置
# ══════════════════════════════════════════════════════════════════════


class TestDocRoot:
    def test_constants(self):
        assert ALLOWED_SUFFIXES == (".md", ".markdown")
        assert MAX_CONTENT_BYTES == 2 * 1024 * 1024

    def test_env_missing_has_no_fallback(self, monkeypatch):
        monkeypatch.delenv(DOC_ROOT_ENV, raising=False)
        assert doc_root() is None

    async def test_env_missing_refuses_write(self, monkeypatch):
        monkeypatch.delenv(DOC_ROOT_ENV, raising=False)
        msg = await _write("gdd.md", "# 标题\\n")

        assert "SHEPHERD_DOC_ROOT 未配置" in msg
        assert "拒绝写入" in msg

    def test_env_override_wins(self, monkeypatch, tmp_path):
        target = tmp_path / "alt-root"
        monkeypatch.setenv(DOC_ROOT_ENV, str(target))
        assert doc_root() == target


# ══════════════════════════════════════════════════════════════════════
# ② 正常写入
# ══════════════════════════════════════════════════════════════════════


class TestWrites:
    async def test_writes_markdown_inside_root(self, root):
        msg = await _write("gdd.md", "# 游戏设计文档\n\n核心玩法……\n")

        target = root / "gdd.md"
        assert target.read_text(encoding="utf-8") == "# 游戏设计文档\n\n核心玩法……\n"
        assert "已写入" in msg and "Written: gdd.md" in msg
        expected = len("# 游戏设计文档\n\n核心玩法……\n".encode())
        assert f"{expected} bytes" in msg

    async def test_creates_subdirectories(self, root):
        msg = await _write("项目甲/设计/gdd.md", "x")

        assert (root / "项目甲/设计/gdd.md").is_file()
        assert "项目甲/设计/gdd.md" in msg

    async def test_overwrites_existing_markdown_atomically(self, root):
        (root / "gdd.md").write_text("v1", encoding="utf-8")

        msg = await _write("gdd.md", "v2 迭代")

        assert (root / "gdd.md").read_text(encoding="utf-8") == "v2 迭代"
        assert "已写入" in msg
        leftovers = [p.name for p in root.iterdir() if p.name.startswith(".write_doc-")]
        assert leftovers == [], f"临时文件没清干净: {leftovers}"

    async def test_markdown_suffix_variants_are_accepted(self, root):
        assert "已写入" in await _write("a.markdown", "x")
        assert (root / "a.markdown").is_file()
        assert "已写入" in await _write("b.MD", "x")
        assert (root / "b.MD").is_file()

    async def test_absolute_path_inside_root_is_accepted(self, root):
        msg = await _write(str(root / "abs.md"), "abs")

        assert (root / "abs.md").is_file()
        assert "Written: abs.md" in msg, msg

    async def test_utf8_byte_count_is_reported(self, root):
        content = "🐑 羊"
        msg = await _write("bytes.md", content)

        assert f"{len(content.encode('utf-8'))} bytes" in msg


# ══════════════════════════════════════════════════════════════════════
# ③ 拒绝面：越界 / 逃逸 / 非 md / 目录 / 超限 —— 全部「拒绝且无副作用」
# ══════════════════════════════════════════════════════════════════════


class TestRefusals:
    async def test_parent_traversal_is_refused(self, root):
        outside = root.parent / "escaped.md"
        msg = await _write("../escaped.md", "x")

        assert "拒绝写入" in msg and "`..`" in msg
        assert not outside.exists()

    async def test_nested_parent_traversal_is_refused(self, root):
        msg = await _write("sub/../../escaped.md", "x")

        assert "拒绝写入" in msg
        assert not (root.parent / "escaped.md").exists()

    async def test_absolute_path_outside_root_is_refused(self, root, tmp_path):
        outside = tmp_path / "outside.md"
        msg = await _write(str(outside), "x")

        assert "拒绝写入" in msg
        assert "outside the doc root" in msg
        assert not outside.exists()

    async def test_absolute_path_to_etc_is_refused(self, root):
        msg = await _write("/etc/write-doc-probe.md", "x")

        assert "拒绝写入" in msg
        assert not Path("/etc/write-doc-probe.md").exists()

    async def test_symlink_leaf_escaping_root_is_refused(self, root, tmp_path):
        victim = tmp_path / "victim.md"
        victim.write_text("original", encoding="utf-8")
        os.symlink(victim, root / "link.md")

        msg = await _write("link.md", "hijacked")

        assert "拒绝写入" in msg and "symlink" in msg
        assert victim.read_text(encoding="utf-8") == "original", "symlink 逃逸真的写穿了"

    async def test_symlink_directory_escaping_root_is_refused(self, root, tmp_path):
        outside_dir = tmp_path / "outside-dir"
        outside_dir.mkdir()
        os.symlink(outside_dir, root / "vendored")

        msg = await _write("vendored/gdd.md", "x")

        assert "拒绝写入" in msg and "symlink" in msg
        assert not (outside_dir / "gdd.md").exists()

    @pytest.mark.parametrize("bad", ["notes.txt", "notes", "gdd.md.bak", "脚本.py"])
    async def test_non_markdown_suffixes_are_refused(self, root, bad):
        msg = await _write(bad, "x")

        assert "拒绝写入" in msg and "markdown" in msg
        assert not (root / bad).exists()

    async def test_directory_target_is_refused(self, root):
        (root / "已存在目录.md").mkdir()

        msg = await _write("已存在目录.md", "x")

        assert "拒绝写入" in msg and "目录" in msg
        assert (root / "已存在目录.md").is_dir()

    async def test_oversized_content_is_refused(self, root):
        too_big = "a" * (MAX_CONTENT_BYTES + 1)

        msg = await _write("huge.md", too_big)

        assert "拒绝写入" in msg and "上限" in msg
        assert not (root / "huge.md").exists()

    async def test_content_at_the_cap_is_accepted(self, root):
        """边界对照：恰好 2 MiB 允许（上限是「≤」而不是「<」）。"""
        exact = "a" * MAX_CONTENT_BYTES

        msg = await _write("exact.md", exact)

        assert "已写入" in msg
        assert (root / "exact.md").stat().st_size == MAX_CONTENT_BYTES

    async def test_non_string_content_is_refused(self, root):
        msg = await write_doc["handler"](path="gdd.md", content={"not": "text"})  # type: ignore[arg-type]

        assert "拒绝写入" in msg and "字符串" in msg
        assert not (root / "gdd.md").exists()

    async def test_empty_content_is_refused(self, root):
        """空内容 = 一次覆盖就能把长方案清零 ⇒ 明确拒绝（不是静默写空文件）。"""
        (root / "gdd.md").write_text("v1 正文", encoding="utf-8")

        msg = await _write("gdd.md", "   \n\n")

        assert "拒绝写入" in msg and "内容为空" in msg
        assert (root / "gdd.md").read_text(encoding="utf-8") == "v1 正文"

    async def test_empty_path_is_refused(self, root):
        msg = await _write("", "x")

        assert "拒绝写入" in msg and "不能为空" in msg

    async def test_nul_byte_in_path_is_refused(self, root):
        msg = await _write("gdd\x00.md", "x")

        assert "拒绝写入" in msg and "NUL" in msg

    async def test_missing_doc_root_is_refused_not_created(self, tmp_path, monkeypatch):
        missing = tmp_path / "不存在的根"
        monkeypatch.setenv(DOC_ROOT_ENV, str(missing))

        msg = await _write("gdd.md", "x")

        assert "拒绝写入" in msg and "根目录" in msg
        assert not missing.exists(), "根目录缺失时不得凭空造一棵树"

    async def test_root_that_is_a_file_is_refused(self, tmp_path, monkeypatch):
        not_a_dir = tmp_path / "root-is-a-file"
        not_a_dir.write_text("x", encoding="utf-8")
        monkeypatch.setenv(DOC_ROOT_ENV, str(not_a_dir))

        msg = await _write("gdd.md", "x")

        assert "拒绝写入" in msg and "根目录" in msg


# ══════════════════════════════════════════════════════════════════════
# ④ 装配面：旧 Profile 27 个 / 点名 Profile 才多出 write_doc
# ══════════════════════════════════════════════════════════════════════


class TestAssembly:
    def test_legacy_profile_cannot_see_write_doc(self):
        """缺省名单的 Profile：看不见 ``write_doc``（条件工具，没点名就不装）。

        ⚠️ 可见数量不是「全量 27」了：默认可见性由工具风险档决定，
        ``issue_delete`` / ``story_delete`` 默认隐藏（见 tests/test_tool_visibility.py）。
        """
        registry = _apply_allowed_tools(_build_registry(), _cfg())

        visible = _visible(registry)
        assert len(visible) == 25
        assert "issue_delete" not in visible and "story_delete" not in visible
        assert "write_doc" not in visible
        assert [t for t in _build_registry().tool_defs() if t.get("name") == "write_doc"] == []

    def test_named_profile_gets_write_doc_and_keeps_the_write_surface_out(self):
        registry = _apply_allowed_tools(
            _build_registry(),
            _cfg(allowed_tools=DOC_PROFILE_BASELINE + ["write_doc"]),
            profile="probe",
        )
        visible = _visible(registry)

        assert len(visible) == 15
        assert "write_doc" in visible
        for name in WRITE_SURFACE:
            assert name not in visible

    def test_write_doc_is_not_an_unknown_name_warning(self, capsys):
        """点名 write_doc 不能被当成陌生名字（那是条件工具，不是拼错）。"""
        _apply_allowed_tools(
            _build_registry(),
            _cfg(allowed_tools=["read_file", "write_doc"]),
            profile="probe",
        )
        err = capsys.readouterr().err

        assert "unknown tool(s)" not in err
        assert "2 tool(s) visible" in err

    async def test_named_profile_can_actually_write_through_the_registry(self, root):
        registry = _apply_allowed_tools(
            _build_registry(), _cfg(allowed_tools=["read_file", "write_doc"])
        )

        msg = await registry.execute("write_doc", {"path": "reg/gdd.md", "content": "# 写入"})

        assert "已写入" in msg, msg
        assert (root / "reg/gdd.md").read_text(encoding="utf-8") == "# 写入"

    async def test_legacy_profile_cannot_execute_write_doc(self, root):
        registry = _apply_allowed_tools(_build_registry(), _cfg())

        msg = await registry.execute("write_doc", {"path": "gdd.md", "content": "x"})

        assert "not registered" in msg
        assert not (root / "gdd.md").exists()

    def test_drift_guard_is_not_polluted_by_the_conditional_tool(self):
        """条件工具：声明在进程里、注册表里没有 ⇒ 守卫**不**报漂移。"""
        problems = tool_policy.validate(_build_registry().tool_defs())

        assert not [p for p in problems if "write_doc" in p], problems
        # 而且它自己的声明确实已经登记（否则「守卫跳过」等于「它根本没声明」）
        assert tool_policy.declaration("write_doc") is not None
        assert tool_policy.declared_risk("write_doc") == "safe_write"

    def test_conditional_tool_does_not_weaken_the_guard_for_others(self):
        """守卫判据 ④ 对**非条件工具**仍然咬人（跳过只针对条件工具）。"""
        decl = tool_policy.declare(
            tool="ghost_tool",
            sole={"risk": tool_policy.RISK_READ_ONLY, "summary_turn": True},
        )
        registered = [{"name": "ghost_tool", "policy": decl, "input_schema": {"type": "object", "properties": {}}}]
        try:
            # 声称注册了、实际没注册 ⇒ 判据 ④ 必须报
            assert any("ghost_tool" in p for p in tool_policy.validate([]))
            # 真注册了 ⇒ 干净
            assert not [p for p in tool_policy.validate(registered) if "ghost_tool" in p]
        finally:
            tool_policy._DECLARATIONS.pop("ghost_tool", None)


# ══════════════════════════════════════════════════════════════════════
# ⑤ 真实实例 Profile 的端到端核对（**opt-in**，不写死实例标识）
# ══════════════════════════════════════════════════════════════════════

_PROBE_PROFILE = os.environ.get("SHEPHERD_WRITE_DOC_PROFILE", "").strip()


@pytest.mark.skipif(
    not _PROBE_PROFILE,
    reason="opt-in：设 SHEPHERD_WRITE_DOC_PROFILE=<profile id> 才核对本机实例 Profile",
)
class TestInstanceProfile:
    def test_profile_allows_write_doc_without_the_write_surface(self):
        cfg = load_profile_config(_PROBE_PROFILE)
        names = resolve_allowed_tools(cfg) or []

        assert "write_doc" in names
        for name in WRITE_SURFACE:
            assert name not in names, f"{name} 不该出现在白名单里"

        registry = _apply_allowed_tools(_build_registry(), cfg, profile=_PROBE_PROFILE)
        visible = _visible(registry)
        assert "write_doc" in visible
        assert len(visible) == len(set(names))
