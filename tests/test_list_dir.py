"""list_dir 只读目录工具 · 验收单测（设计 docs/design/terminal-alternatives.md §4.1 / §8.2）

覆盖的面（逐条对 §8.2）：

  1. ``depth`` 0/1/2/3 的条目数；``depth=4`` 拒绝
  2. ``sort=name|mtime|size`` 的顺序（含同名目录/文件、平手确定）
  3. ``limit`` 截断 + 「showing N of M」；``limit=501`` 拒绝
  4. ``show_hidden`` 开关；重目录默认剪枝；把 ``path`` 指到重目录内部时放宽
  5. 符号链接不跟随（``l`` 行 + 目标不越界读）
  6. ``path`` 是文件 / 不存在 / 无权限：三种 ``Error:`` 文案 + 指路
  7. 项目别名（``@alias/…``）与未绑定 Project 时的 cwd 行为；越界标注不硬拒
  8. 遍历上限（25,000 个文件 ⇒ 在 ``LIST_DIR_MAX_VISIT`` 处停并说明）+ 时间预算 + 字节上限
  9. 策略声明：``tool_policy.declare`` 的 sole 声明被 ``validate`` / 干净进程守卫接受；
     ``summary_turn`` 放行；``audit_risk`` 读回 ``read_only``
 10. 并发分类器 / 图标 / 语言包 / 默认可见性（``disabled_tools`` 能切掉）
"""

from __future__ import annotations

import asyncio
import importlib
import os
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_context as pctx
from shepherd.flow import projects as P
from shepherd.tools import tool_limits
from shepherd.tools.concurrency import list_dir_is_concurrency_safe

#: ``from shepherd.tools import list_dir`` 拿到的是**工具定义 dict**（tools 包里同名
#: 导出遮蔽模块）⇒ 要按模块路径 import 才能调 ``_list_dir_sync`` / 读常量
LD = importlib.import_module("shepherd.tools.list_dir")
LD_TOOL = LD.list_dir_tool


# ── helpers ──────────────────────────────────────────────────────────────

def _write(path: Path, data: bytes = b"x", *, mtime: float | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _mkdir(path: Path, *, mtime: float | None = None) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def _entry_lines(text: str) -> list[str]:
    """条目行（``<t|d|l> <size|-> <mtime> <name>``）；头/尾注不算."""
    out = []
    for line in text.splitlines():
        if len(line) > 2 and line[0] in "tdl" and line[1] == " ":
            out.append(line)
    return out


def _names(text: str) -> list[str]:
    """条目行的 name 列（时间戳自带一个空格，故 ``maxsplit=4`` 取余下全部）."""
    return [line.split(" ", 4)[4] for line in _entry_lines(text)]


def _header(text: str) -> str:
    return text.splitlines()[0]


@pytest.fixture
def depth_tree(tmp_path, monkeypatch):
    """depth 用例树 · depth semantics tree: a.txt, b/{b1.txt, c/{c1.txt, d/{d1.txt}}}."""
    root = tmp_path / "root"
    (root / "b" / "c" / "d").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"a")
    (root / "b" / "b1.txt").write_bytes(b"b1")
    (root / "b" / "c" / "c1.txt").write_bytes(b"c1")
    (root / "b" / "c" / "d" / "d1.txt").write_bytes(b"d1")
    monkeypatch.chdir(tmp_path)
    return root


@pytest.fixture
def scratch_home(tmp_path, monkeypatch):
    """未绑定 Project 的干净环境（project_context 不读真实库 / 不写真实审计库）."""
    monkeypatch.delenv("SHEPHERD_STORY_ID", raising=False)
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    pctx.set_story_id_provider(None)
    yield
    pctx.set_story_id_provider(None)


# ══════════════════════════════════════════════════════════════════════
# ① depth
# ══════════════════════════════════════════════════════════════════════

class TestDepth:
    def test_depth_0_to_3_list_exact_entry_counts(self, depth_tree, scratch_home):
        # 逐层显式列出，避免「按数数」掩盖顺序错误
        expected_rel = {
            0: ["a.txt", "b/"],
            1: ["a.txt", "b/", "b/b1.txt", "b/c/"],
            2: ["a.txt", "b/", "b/b1.txt", "b/c/", "b/c/c1.txt", "b/c/d/"],
            3: [
                "a.txt",
                "b/",
                "b/b1.txt",
                "b/c/",
                "b/c/c1.txt",
                "b/c/d/",
                "b/c/d/d1.txt",
            ],
        }
        for depth, want in expected_rel.items():
            text = LD._list_dir_sync(path="root", depth=depth)
            assert _names(text) == want, f"depth={depth}: {_names(text)}"
            assert len(_entry_lines(text)) == len(want)

    def test_depth_above_max_is_refused_up_front(self, depth_tree, scratch_home):
        text = LD._list_dir_sync(path="root", depth=4)
        assert text.startswith("Error:")
        assert "depth" in text and "0..3" in text
        assert "本条未执行" in text
        assert _entry_lines(text) == []

    def test_depth_negative_and_bool_and_garbage_are_refused(self, depth_tree, scratch_home):
        for bad in (-1, True, "deep", 1.5):
            text = LD._list_dir_sync(path="root", depth=bad)
            assert text.startswith("Error:"), f"depth={bad!r} should be refused"
            assert _entry_lines(text) == []

    def test_numeric_string_depth_is_accepted(self, depth_tree, scratch_home):
        text = LD._list_dir_sync(path="root", depth="0")
        assert _names(text) == ["a.txt", "b/"]


# ══════════════════════════════════════════════════════════════════════
# ② sort
# ══════════════════════════════════════════════════════════════════════

class TestSort:
    @pytest.fixture
    def sort_tree(self, tmp_path, monkeypatch):
        root = tmp_path / "s"
        _write(root / "a.txt", b"a" * 20, mtime=100)
        _write(root / "b.txt", b"b" * 30, mtime=300)
        _write(root / "c.txt", b"c" * 10, mtime=200)
        _mkdir(root / "m", mtime=400)
        # 同名族：目录 x/ 与文件 x.txt（排序必须确定）
        _mkdir(root / "x", mtime=50)
        _write(root / "x.txt", b"z", mtime=50)
        monkeypatch.chdir(tmp_path)
        return root

    def test_sort_name_ascending_with_dir_prefix_first(self, sort_tree, scratch_home):
        text = LD._list_dir_sync(path="s", sort="name")
        assert _names(text) == ["a.txt", "b.txt", "c.txt", "m/", "x/", "x.txt"]

    def test_sort_mtime_newest_first(self, sort_tree, scratch_home):
        text = LD._list_dir_sync(path="s", sort="mtime")
        assert _names(text) == ["m/", "b.txt", "c.txt", "a.txt", "x/", "x.txt"]

    def test_sort_mtime_tie_breaks_by_name(self, sort_tree, scratch_home):
        names = _names(LD._list_dir_sync(path="s", sort="mtime"))
        assert names[-2:] == ["x/", "x.txt"]          # 同为 mtime=50 ⇒ 名字升序

    def test_sort_size_largest_first_dirs_last(self, sort_tree, scratch_home):
        text = LD._list_dir_sync(path="s", sort="size")
        # 目录无 size（排末尾），其余按大小降序；同大小的 m/ 与 x/ 按名字升序
        assert _names(text) == ["b.txt", "a.txt", "c.txt", "x.txt", "m/", "x/"]

    def test_sort_is_deterministic_across_calls(self, sort_tree, scratch_home):
        first = LD._list_dir_sync(path="s", sort="size")
        second = LD._list_dir_sync(path="s", sort="size")
        assert first == second


# ══════════════════════════════════════════════════════════════════════
# ③ limit
# ══════════════════════════════════════════════════════════════════════

class TestLimit:
    @pytest.fixture
    def many(self, tmp_path, monkeypatch):
        root = tmp_path / "many"
        root.mkdir()
        for i in range(10):
            (root / f"f{i}.txt").write_bytes(b"x")
        monkeypatch.chdir(tmp_path)
        return root

    def test_limit_truncates_and_says_showing_n_of_m(self, many, scratch_home):
        text = LD._list_dir_sync(path="many", depth=0, limit=3)
        assert len(_entry_lines(text)) == 3
        assert "showing 3 of 10" in text
        assert "truncated=yes" in _header(text)
        assert "limit" in text.split("showing 3 of 10", 1)[1]

    def test_limit_exact_hit_is_not_truncated(self, many, scratch_home):
        text = LD._list_dir_sync(path="many", depth=0, limit=10)
        assert len(_entry_lines(text)) == 10
        assert "truncated=no" in _header(text)
        assert "showing" not in text

    def test_limit_above_max_is_refused_not_silently_capped(self, many, scratch_home):
        text = LD._list_dir_sync(path="many", depth=0, limit=501)
        assert text.startswith("Error:")
        assert "limit" in text and "1..500" in text
        assert "本条未执行" in text
        assert _entry_lines(text) == []

    @pytest.mark.parametrize("bad", [0, -5, "many", True])
    def test_invalid_limit_values_are_refused(self, many, scratch_home, bad):
        text = LD._list_dir_sync(path="many", depth=0, limit=bad)
        assert text.startswith("Error:")
        assert _entry_lines(text) == []


# ══════════════════════════════════════════════════════════════════════
# ④ show_hidden / 重目录剪枝 / 显式 path 放宽
# ══════════════════════════════════════════════════════════════════════

class TestHiddenAndPruning:
    @pytest.fixture
    def tree(self, tmp_path, monkeypatch):
        root = tmp_path / "p"
        (root / "keep").mkdir(parents=True)
        (root / "keep" / "visible.txt").write_bytes(b"v")
        (root / ".hidden_file").write_bytes(b"h")
        (root / ".hiddendir").mkdir()
        (root / ".hiddendir" / "inside.txt").write_bytes(b"i")
        (root / ".git").mkdir()
        (root / ".git" / "config").write_bytes(b"g")
        (root / "node_modules" / "pkg").mkdir(parents=True)
        (root / "node_modules" / "pkg" / "index.js").write_bytes(b"j")
        (root / "node_modules" / "node_modules").mkdir()
        (root / "node_modules" / "node_modules" / "inner.js").write_bytes(b"i")
        (root / "venv" / "bin").mkdir(parents=True)
        (root / "venv" / "bin" / "python").write_bytes(b"p")
        monkeypatch.chdir(tmp_path)
        return root

    def test_hidden_entries_skipped_by_default(self, tree, scratch_home):
        text = LD._list_dir_sync(path="p", depth=0)
        names = _names(text)
        assert "keep/" in names and "node_modules/" not in names
        assert not any(n.startswith(".") for n in names)
        assert "已跳过" in text and "隐藏条目" in text

    def test_show_hidden_lists_dot_entries_but_still_prunes_heavy_dirs(self, tree, scratch_home):
        names = _names(LD._list_dir_sync(path="p", depth=0, show_hidden=True))
        assert ".hidden_file" in names
        assert ".hiddendir/" in names
        assert ".git/" not in names          # .git 属重目录 ⇒ 仍剪枝（把 path 指到它内部即放宽）
        assert "keep/" in names

    def test_heavy_dirs_pruned_by_default(self, tree, scratch_home):
        names = _names(LD._list_dir_sync(path="p", depth=0))
        assert names == ["keep/"]
        text = LD._list_dir_sync(path="p", depth=0)
        assert "重目录" in text

    def test_path_inside_heavy_dir_relaxes_the_rule(self, tree, scratch_home):
        # 把 path 指到 node_modules 内部 ⇒ 嵌套的 node_modules 也放宽（显式路径优先）
        text = LD._list_dir_sync(path="p/node_modules", depth=1)
        names = _names(text)
        assert "pkg/index.js" in names
        assert "node_modules/" in names
        assert "node_modules/inner.js" in names
        assert "已放宽" in text and "node_modules" in text

    def test_dot_git_is_listable_via_explicit_path(self, tree, scratch_home):
        text = LD._list_dir_sync(path="p/.git", depth=0)
        assert "config" in _names(text)


# ══════════════════════════════════════════════════════════════════════
# ⑤ 符号链接不跟随
# ══════════════════════════════════════════════════════════════════════

class TestSymlinks:
    def test_symlink_lines_are_l_and_targets_are_not_descended_or_read(self, tmp_path, monkeypatch, scratch_home):
        root = tmp_path / "links"
        _write(root / "real" / "inside.txt", b"in")
        outside = tmp_path / "outside"
        _write(outside / "secret.txt", b"secret")
        os.symlink(str(root / "real"), str(root / "linkdir"))
        os.symlink(str(outside), str(root / "linkoutside"))
        os.symlink(str(root / "real" / "inside.txt"), str(root / "linkfile"))
        monkeypatch.chdir(tmp_path)

        text = LD._list_dir_sync(path="links", depth=2)
        names = _names(text)
        assert "linkdir" in names and "linkoutside" in names and "linkfile" in names
        # 不跟随：链接指向的目录内容**不得**出现（否则就是越界读）
        assert not any(n.startswith("linkdir/") for n in names)
        assert not any(n.startswith("linkoutside/") for n in names)
        assert "secret.txt" not in text
        # l 行（type 列 = l）；链接 size 是 lstat 大小（target 字符串长度），不读目标内容
        types = {line.split(" ", 1)[0] for line in _entry_lines(text)}
        assert "l" in types

    def test_kind_files_includes_regular_files_and_links_but_not_dirs(self, tmp_path, monkeypatch, scratch_home):
        root = tmp_path / "k"
        _write(root / "a.txt", b"a")
        _mkdir(root / "d")
        os.symlink(str(root / "a.txt"), str(root / "ln"))
        monkeypatch.chdir(tmp_path)
        names = _names(LD._list_dir_sync(path="k", depth=0, kind="files"))
        assert names == ["a.txt", "ln"]
        dirs_only = _names(LD._list_dir_sync(path="k", depth=0, kind="dirs"))
        assert dirs_only == ["d/"]


# ══════════════════════════════════════════════════════════════════════
# ⑥ 三种 Error 文案 + 指路
# ══════════════════════════════════════════════════════════════════════

class TestErrors:
    def test_missing_directory(self, tmp_path, monkeypatch, scratch_home):
        monkeypatch.chdir(tmp_path)
        text = LD._list_dir_sync(path="nope")
        assert text.startswith("Error: no such directory")
        assert "list_dir(path=" in text          # 指路：看父目录
        assert "search_files" in text            # 指路：按名字找
        assert _entry_lines(text) == []

    def test_path_is_a_file_points_to_read_file(self, tmp_path, monkeypatch, scratch_home):
        _write(tmp_path / "a.txt", b"hello")
        monkeypatch.chdir(tmp_path)
        text = LD._list_dir_sync(path="a.txt")
        assert text.startswith("Error: not a directory")
        assert "read_file(path=" in text
        assert _entry_lines(text) == []

    def test_path_inside_a_file_is_not_a_directory(self, tmp_path, monkeypatch, scratch_home):
        _write(tmp_path / "a.txt", b"hello")
        monkeypatch.chdir(tmp_path)
        text = LD._list_dir_sync(path="a.txt/sub")
        assert text.startswith("Error: not a directory") or "Error:" in text.splitlines()[0]

    @pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
    def test_permission_denied(self, tmp_path, monkeypatch, scratch_home):
        locked = tmp_path / "locked"
        locked.mkdir()
        locked.chmod(0o000)
        try:
            monkeypatch.chdir(tmp_path)
            text = LD._list_dir_sync(path="locked")
            assert text.startswith("Error: permission denied")
            assert "locked" in text
            assert _entry_lines(text) == []
        finally:
            locked.chmod(0o755)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permissions")
    def test_unreadable_subdirectory_is_skipped_and_reported(self, tmp_path, monkeypatch, scratch_home):
        root = tmp_path / "sub_unreadable"
        _write(root / "ok.txt", b"ok")
        (root / "bad").mkdir()
        (root / "bad" / "x.txt").write_bytes(b"x")
        (root / "bad").chmod(0o000)
        try:
            monkeypatch.chdir(tmp_path)
            text = LD._list_dir_sync(path="sub_unreadable", depth=1)
            assert "ok.txt" in _names(text)
            assert "不可读" in text
        finally:
            (root / "bad").chmod(0o755)


# ══════════════════════════════════════════════════════════════════════
# ⑦ 项目上下文：别名 / 未绑定 cwd / 越界标注不硬拒
# ══════════════════════════════════════════════════════════════════════

@pytest.fixture
def bound_project(tmp_path, monkeypatch):
    """Story 绑定一个双路径项目（与 tests/test_project_tools.py 同一套夹具口径）."""
    flow_path = str(tmp_path / "flow-m2.db")
    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", flow_path)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()
    _c = sqlite3.connect(flow_path)
    try:
        _c.execute(
            "CREATE TABLE IF NOT EXISTS accounts (uid TEXT PRIMARY KEY,"
            " kind TEXT NOT NULL DEFAULT 'human',"
            " status TEXT NOT NULL DEFAULT 'active',"
            " owner_uid TEXT NOT NULL DEFAULT '',"
            " authz_epoch INTEGER NOT NULL DEFAULT 0)"
        )
        _c.execute("INSERT OR REPLACE INTO accounts (uid, kind) VALUES ('human', 'human')")
        _c.commit()
    finally:
        _c.close()

    monkeypatch.delenv("SHEPHERD_STORY_ID", raising=False)
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", str(tmp_path / "audit.db"))
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(ws))
    monkeypatch.chdir(ws)

    proj_root = tmp_path / "proj"
    flow_dir = proj_root / "flow"
    flute_dir = proj_root / "flute"
    _write(flow_dir / "a.txt", b"needle in flow\n")
    _write(flute_dir / "b.txt", b"needle in flute\n")
    _write(tmp_path / "outside" / "o.txt", b"out\n")

    story = flow_db.create_story("list_dir 验收用例", assignee="agent-a")
    P.create_project("shepherd", created_by="human", project_key="SHPR")
    P.add_path("shepherd", str(flow_dir), name="flow", role="primary")
    P.add_path("shepherd", str(flute_dir), name="flute", role="secondary")
    P.bind_story(story.id, "shepherd", bound_by="human", source="manual")
    pctx.set_story_id_provider(lambda: story.id)

    yield SimpleNamespace(
        tmp=tmp_path, ws=ws, flow=flow_dir, flute=flute_dir, story=story
    )
    pctx.set_story_id_provider(None)


class TestProjectContext:
    def test_omitted_path_falls_back_to_project_primary(self, bound_project):
        text = LD._list_dir_sync(path="", depth=0)
        assert "a.txt" in _names(text)
        assert "b.txt" not in _names(text)        # secondary 不落（multiple=False）

    def test_alias_resolves_and_is_annotated(self, bound_project):
        text = LD._list_dir_sync(path="@flow", depth=0)
        assert "a.txt" in _names(text)
        assert "alias resolved" in text and "@flow" in text
        text_secondary = LD._list_dir_sync(path="@flute", depth=0)
        assert "b.txt" in _names(text_secondary)

    def test_unknown_alias_is_annotated_not_silently_swallowed(self, bound_project):
        text = LD._list_dir_sync(path="@nope", depth=0)
        assert "未知路径别名" in text
        assert "@nope" in text

    def test_out_of_scope_is_listed_and_marked_not_refused(self, bound_project):
        outside = bound_project.tmp / "outside"
        text = LD._list_dir_sync(path=str(outside), depth=0)
        assert "o.txt" in _names(text)
        assert "超出项目路径范围" in text
        assert "已照常执行" in text

    def test_unbound_omitted_path_uses_process_cwd(self, tmp_path, monkeypatch, scratch_home):
        work = tmp_path / "cwd_ws"
        _write(work / "here.txt", b"h")
        monkeypatch.chdir(work)
        text = LD._list_dir_sync(depth=0)
        assert "here.txt" in _names(text)


# ══════════════════════════════════════════════════════════════════════
# ⑧ 遍历上限 / 时间预算 / 输出字节上限
# ══════════════════════════════════════════════════════════════════════

class TestBounds:
    def test_visit_cap_stops_at_the_limit_and_says_so(self, tmp_path, monkeypatch, scratch_home):
        """构造 25,000 个文件的目录树 ⇒ 在 LIST_DIR_MAX_VISIT (20,000) 处停并说明."""
        cap = tool_limits.LIST_DIR_MAX_VISIT
        root = tmp_path / "many"
        root.mkdir()
        for i in range(cap + 5_000):
            fd = os.open(str(root / f"f{i:05d}"), os.O_CREAT | os.O_WRONLY, 0o644)
            os.close(fd)
        monkeypatch.chdir(tmp_path)

        text = LD._list_dir_sync(path="many", depth=0, limit=200)
        assert "遍历访问上限" in text
        assert f"{cap:,}" in text
        assert len(_entry_lines(text)) == 200
        assert "truncated=yes" in _header(text)

    def test_wall_clock_budget_stops_the_walk(self, tmp_path, monkeypatch, scratch_home):
        root = tmp_path / "t"
        _write(root / "a.txt", b"a")
        _write(root / "b.txt", b"b")
        monkeypatch.setattr(tool_limits, "LIST_DIR_TIMEOUT", 0)
        monkeypatch.chdir(tmp_path)
        text = LD._list_dir_sync(path="t", depth=0)
        assert "墙钟预算" in text
        assert "truncated=no" in _header(text)
        assert _entry_lines(text) == []

    def test_output_byte_cap_truncates_body_and_flags_header(self, tmp_path, monkeypatch, scratch_home):
        root = tmp_path / "big"
        root.mkdir()
        for i in range(60):
            (root / f"file_{i:03d}.txt").write_bytes(b"x")
        monkeypatch.setattr(tool_limits, "LIST_DIR_MAX_OUTPUT_BYTES", 400)
        monkeypatch.chdir(tmp_path)

        text = LD._list_dir_sync(path="big", depth=0, limit=60)
        assert len(text.encode("utf-8")) <= 400
        assert "已达输出上限" in text
        assert "truncated=yes" in _header(text)
        assert len(_entry_lines(text)) < 60


# ══════════════════════════════════════════════════════════════════════
# ⑨ 策略声明
# ══════════════════════════════════════════════════════════════════════

class TestPolicy:
    def test_declaration_is_read_only_summary_turn_and_class_read(self):
        from shepherd.tools import tool_policy as TP

        decl = TP.declaration("list_dir")
        assert decl is not None
        sole = decl["actions"]["*"]
        assert sole["risk"] == TP.RISK_READ_ONLY
        assert sole["summary_turn"] is True
        assert sole["class"] == TP.CLASS_READ
        assert TP.audit_risk("list_dir") == "read_only"
        assert TP.summary_turn_allows("list_dir") is True
        assert "list_dir" not in TP.approval_tools()
        assert TP.registration_problem(LD_TOOL) is None
        # validate 是全量对账（声明 ↔ 注册表）⇒ 传整张注册表，只看 list_dir 相关的问题
        from shepherd.core.loop import _build_registry

        problems = TP.validate(_build_registry().tool_defs())
        assert [p for p in problems if "list_dir" in p] == []

    def test_no_tool_required_and_schema_has_no_action_enum(self):
        schema = LD_TOOL["input_schema"]
        assert "required" not in schema or not schema["required"]
        props = schema["properties"]
        assert props["kind"]["enum"] == ["all", "files", "dirs"]
        assert props["sort"]["enum"] == ["name", "mtime", "size"]
        assert props["depth"]["default"] == 1
        assert props["limit"]["default"] == tool_limits.LIST_DIR_DEFAULT_LIMIT
        assert props["limit"]["maximum"] == tool_limits.LIST_DIR_MAX_LIMIT
        assert props["depth"]["maximum"] == tool_limits.LIST_DIR_MAX_DEPTH
        assert props["show_hidden"]["default"] is False

    def test_description_names_the_replaced_terminal_commands(self):
        desc = LD_TOOL["description"]
        for needle in ("ls -la", "find", "in terminal"):
            assert needle in desc
        assert "50000" in desc or "50,000" in desc or "50000" in desc


# ══════════════════════════════════════════════════════════════════════
# ⑩ 并发 / 图标 / 语言包 / 可见性
# ══════════════════════════════════════════════════════════════════════

class TestWiring:
    def test_concurrency_classifier_accepts_valid_shape(self):
        assert list_dir_is_concurrency_safe({}) is True
        assert list_dir_is_concurrency_safe({"path": "src", "depth": 3, "limit": 500}) is True
        assert list_dir_is_concurrency_safe({
            "kind": "dirs", "sort": "size", "show_hidden": True, "limit": 1,
        }) is True

    def test_concurrency_classifier_rejects_unknown_keys_and_bad_shapes(self):
        assert list_dir_is_concurrency_safe({"bogus": 1}) is False
        assert list_dir_is_concurrency_safe({"depth": 4}) is False
        assert list_dir_is_concurrency_safe({"depth": -1}) is False
        assert list_dir_is_concurrency_safe({"depth": True}) is False
        assert list_dir_is_concurrency_safe({"depth": "1"}) is False
        assert list_dir_is_concurrency_safe({"limit": 501}) is False
        assert list_dir_is_concurrency_safe({"limit": 0}) is False
        assert list_dir_is_concurrency_safe({"kind": "everything"}) is False
        assert list_dir_is_concurrency_safe({"sort": "random"}) is False
        assert list_dir_is_concurrency_safe({"show_hidden": "yes"}) is False
        assert list_dir_is_concurrency_safe({"path": 123}) is False
        assert list_dir_is_concurrency_safe([]) is False   # type: ignore[arg-type]

    def test_icon_is_registered_and_not_shared(self):
        from shepherd.gateway.status import TOOL_ICONS

        assert TOOL_ICONS["list_dir"] == "📂"
        assert [t for t, i in TOOL_ICONS.items() if i == "📂"] == ["list_dir"]

    def test_locale_label_and_action_preview_both_languages(self):
        from shepherd.locales import LocaleManager

        zh, en = LocaleManager("zh"), LocaleManager("en")
        assert zh.t("tool.label.list_dir") == "列目录"
        assert en.t("tool.label.list_dir") == "list dir"
        assert zh.t("tool.action.list_dir") == "{path}"
        assert en.t("tool.action.list_dir") == "{path}"

    def test_visible_by_default_and_removable_with_disabled_tools(self):
        from shepherd.core.loop import _apply_tool_visibility, _build_registry, resolve_tool_visibility

        cfg = {
            "model": {"default": "test-model", "base_url": "http://localhost"},
            "runtime": {"max_turns": 3},
            "capabilities": {},
        }
        registry = _apply_tool_visibility(_build_registry(), cfg, profile="probe")
        assert "list_dir" in {s["name"] for s in registry.get_schemas()}

        off = dict(cfg, capabilities={"disabled_tools": ["list_dir"]})
        assert "list_dir" not in {s["name"] for s in _apply_tool_visibility(_build_registry(), off, profile="probe").get_schemas()}
        assert "list_dir" in resolve_tool_visibility(off).disabled

    def test_handler_is_async_and_returns_through_registry(self, tmp_path, monkeypatch, scratch_home):
        from shepherd.core.loop import _build_registry

        _write(tmp_path / "r" / "one.txt", b"1")
        monkeypatch.chdir(tmp_path)
        registry = _build_registry()
        text = asyncio.run(registry.execute("list_dir", {"path": "r", "depth": 0}))
        assert "one.txt" in _names(text)
        # 未知参数名在进入 handler 之前就被 registry 拒（不静默忽略）
        rejected = asyncio.run(registry.execute("list_dir", {"path": "r", "bogus": 1}))
        assert "本条未执行" in rejected
