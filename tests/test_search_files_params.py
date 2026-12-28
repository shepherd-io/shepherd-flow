"""search_files 三参数（`ignore_case` / `literal` / `context`）· 0.8.0 · #232 M3

设计 · Design: docs/design/terminal-alternatives.md §4.2（三个参数）· §7 M3（实施范围）· §8.3（验收清单）

本文件锁死四条不变量 · four invariants locked in here：

  P1 **默认全不变** —— 三个参数都不给时，构造出的 argv 与渲染出的输出**逐字节**
     等于改动前（golden 对拍）。「只加不改」的最低要求。
  P2 **开关真的到引擎** —— `ignore_case` / `literal` / `context` 在 rg 与 grep 回退
     两条路径上都映射成对应旗标（`-i` / `-F` / `-C N` 与 `--ignore-case` /
     `--fixed-strings` / `--context N`）。⚠️ grep 的 `-E` 与 `-F` **互斥** ⇒
     `literal=True` 必须**替换**匹配器旗标（同时出现会
     `grep: conflicting matchers specified`）。
  P3 **非法组合执行前拒绝** —— `context > 0` 配 `target='files'` / `output_mode != 'content'`、
     `context` 超上限（0–5）、`ignore_case` / `literal` 配 `target='files'` ⇒
     一条 `Error: …` 说明文案 + 「本条未执行」，**不是**静默忽略（引擎一次都不许跑）。
  P4 **上下文行解析** —— `context > 0` 时引擎输出带 `path-line-text`（`-` 分隔）与 `--`
     组分隔；这些上下文行**不是**「引擎诊断」（旧解析只认 `:`），且输出有界。

并发分类器：`_SEARCH_FILES_KEYS` 同批收三个键（带新键的合法调用仍判 True，未知键 /
形状非法仍判 False）。
"""

from __future__ import annotations

import asyncio
import inspect
import shutil
import tempfile
from pathlib import Path

import pytest

from shepherd.tools import concurrency as C
from shepherd.tools import search_tool as S
from shepherd.tools import tool_limits as L

PATTERN = "PAT_9f3a"


# ── 辅助 · helpers ───────────────────────────────────────────


@pytest.fixture()
def plain_root():
    """一个**祖先不含隐藏段**的临时目录 · a temp root with no hidden ancestor.

    ``pytest`` 的 ``tmp_path`` 跟随 ``TMPDIR``，而 ``TMPDIR`` 可能落在隐藏目录下
    （worker 的 scratch 目录就是这类路径）⇒ ``_relaxed_filters`` 会把根判成
    「显式隐藏根」并放开隐藏排除，golden 输出就会多一条「已放开 隐藏目录」。
    golden 对拍要的是「与宿主机 TMPDIR 解耦」的逐字节结果 ⇒ 固定用一个非隐藏根。
    """
    root = Path(tempfile.mkdtemp(prefix="shepherd-search-params-", dir="/tmp"))
    shallow = root
    # 再下探两层：距 `/` 深度 > BROAD_ROOT_MAX_DEPTH ⇒ 不会追加「范围提示」尾注
    root = shallow / "proj" / "src"
    root.mkdir(parents=True)
    assert S._relaxed_filters(root)[0] is False, "该根不应被判为隐藏根"
    assert not S._is_broad_root(str(root)), "该根不应被判为大范围根（否则会多一条尾注）"
    try:
        yield root
    finally:
        shutil.rmtree(shallow, ignore_errors=True)


def _fake_which(*available: str):
    """伪造 PATH 探测 · fake ``shutil.which``（与既有 search 系列测试同款手法）。"""
    return lambda name: name in available


def _nonhidden_root() -> Path:
    """一个**祖先也不含隐藏段**的构造用根（纯 argv 规则，不读文件系统）。"""
    root = Path("/tmp/shepherd-search-params-root")
    assert S._relaxed_filters(root)[0] is False, "该根不应被判为隐藏根"
    return root


class _EngineStub:
    """stub 掉 ``_run_engine``：记下 argv，回放固定文本（不真起子进程）。"""

    def __init__(self, text: str = "", exit_code: int = 0) -> None:
        self.text = text
        self.exit_code = exit_code
        self.calls: list[list[str]] = []

    def __call__(self, argv, *, timeout_s):
        self.calls.append(list(argv))
        return S._EngineRun(
            argv=list(argv), exit_code=self.exit_code, text=self.text, elapsed=0.0
        )


def _prune_globs_rg() -> list[str]:
    return [item for name in S.EXCLUDED_DIRS for item in ("--glob", f"!**/{name}/**")]


def _prune_dirs_grep() -> list[str]:
    return [f"--exclude-dir={name}" for name in S.EXCLUDED_DIRS]


# ══ P1 默认全不变（golden 对拍）· defaults unchanged, byte for byte ══════════


class TestDefaultsUnchanged:
    """三个参数都不给时，argv 与输出**逐字节**等于改动前（设计 §8.3 第 1 条）。"""

    def test_rg_default_argv_is_golden(self) -> None:
        root = _nonhidden_root()
        argv = S._build_content_argv("rg", "PAT", root, None, "content")
        assert argv == [
            "rg", "--line-number", "--no-heading", "--with-filename", "--color=never",
            "--sort", "path",
            *_prune_globs_rg(),
            "--", "PAT", str(root),
        ]

    def test_grep_default_argv_is_golden(self) -> None:
        root = _nonhidden_root()
        argv = S._build_content_argv("grep", "PAT", root, None, "content")
        assert argv == [
            "grep", "-r", "-n", "-H", "-I", "-E", "--color=never",
            "--exclude-dir=.*",
            *_prune_dirs_grep(),
            "--", "PAT", str(root),
        ]

    def test_default_argv_carries_no_new_switch(self) -> None:
        root = _nonhidden_root()
        for engine in ("rg", "grep"):
            argv = S._build_content_argv(engine, "PAT", root, "*.py", "content")
            for flag in ("--ignore-case", "-i", "--fixed-strings", "-F", "--context", "-C"):
                assert flag not in argv, f"{flag} 不应出现在缺省 argv 里（{engine}）"

    def test_default_output_is_golden(self, plain_root: Path, monkeypatch) -> None:
        """缺省三参数：渲染出的**整段输出**逐字节等于改动前（stub 引擎 ⇒ 无耗时抖动）。"""
        fixed = (
            f"{plain_root}/a.txt:1:hit PAT here\n"
            f"{plain_root}/b.py:7:def PAT():\n"
            "rg: some diagnostic\n"
        )
        engine = _EngineStub(fixed)
        monkeypatch.setattr(S, "_run_engine", engine)
        monkeypatch.setattr(S, "_has_command", _fake_which("rg", "grep", "find"))

        out = S._search_files_sync("PAT", str(plain_root))
        excused = "已排除 {} 类重目录[{}]".format(
            len(S.EXCLUDED_DIRS), ", ".join(S.EXCLUDED_DIRS)
        )
        expected = "\n".join([
            "🔍 找到 2 个匹配 · Found 2 matches  (引擎 · Engine: rg)",
            f"🛡️ 排除 · Excluded: {excused}；隐藏目录/二进制/.gitignore 由 rg 引擎自身处理",
            "⏱️ 耗时 · elapsed: 0.00s",
            "⚠️ 引擎诊断 · engine diagnostics: rg: some diagnostic",
            "   a.txt:1:hit PAT here",
            "   b.py:7:def PAT():",
        ])
        assert out == expected

    def test_default_count_output_is_golden(self, tmp_path: Path, monkeypatch) -> None:
        engine = _EngineStub(f"{tmp_path}/a.txt:3\n{tmp_path}/b.py:1\n")
        monkeypatch.setattr(S, "_run_engine", engine)
        monkeypatch.setattr(S, "_has_command", _fake_which("rg", "grep", "find"))
        out = S._search_files_sync("PAT", str(tmp_path), output_mode="count")
        assert out.splitlines()[0] == (
            "🔍 找到 4 个匹配（分布于 2 个文件）"
            " · Found 4 matches in 2 files  (引擎 · Engine: rg)"
        )

    def test_handler_argv_default_matches_golden(self, plain_root: Path, monkeypatch) -> None:
        """handler 一路传下来（``search_files`` 异步入口）缺省 argv 与 golden 一致。"""
        engine = _EngineStub(f"{plain_root}/a.txt:1:x\n")
        monkeypatch.setattr(S, "_run_engine", engine)
        monkeypatch.setattr(S, "_has_command", _fake_which("grep", "find"))
        asyncio.run(S.search_files("PAT", str(plain_root)))
        assert engine.calls == [[
            "grep", "-r", "-n", "-H", "-I", "-E", "--color=never",
            "--exclude-dir=.*",
            *_prune_dirs_grep(),
            "--", "PAT", str(plain_root),
        ]]


# ══ P2 开关到引擎（两条路径）· switches reach the engine ═══════════════════


class TestSwitchArgv:
    """rg 与 grep 两条路径的 argv 断言（stub 掉 ``_has_command`` 分别走两路）。"""

    def test_ignore_case_rg(self) -> None:
        argv = S._build_content_argv(
            "rg", "PAT", _nonhidden_root(), None, "content", ignore_case=True
        )
        assert argv.count("--ignore-case") == 1
        assert argv.index("--ignore-case") < argv.index("--")

    def test_ignore_case_grep(self) -> None:
        argv = S._build_content_argv(
            "grep", "PAT", _nonhidden_root(), None, "content", ignore_case=True
        )
        assert "-i" in argv
        assert argv.index("-i") < argv.index("--")

    def test_literal_rg(self) -> None:
        argv = S._build_content_argv(
            "rg", "PAT", _nonhidden_root(), None, "content", literal=True
        )
        assert "--fixed-strings" in argv
        assert argv.index("--fixed-strings") < argv.index("--")

    def test_literal_grep_replaces_matcher_flag(self) -> None:
        """grep 的 `-F` 与 `-E` **互斥** ⇒ 替换，不并存（并存 = `conflicting matchers`）。"""
        argv = S._build_content_argv(
            "grep", "PAT", _nonhidden_root(), None, "content", literal=True
        )
        assert "-F" in argv
        assert "-E" not in argv
        assert argv.index("-F") < argv.index("--")

    def test_context_rg(self) -> None:
        argv = S._build_content_argv(
            "rg", "PAT", _nonhidden_root(), None, "content", context=3
        )
        index = argv.index("--context")
        assert argv[index + 1] == "3"
        assert index < argv.index("--")

    def test_context_grep(self) -> None:
        argv = S._build_content_argv(
            "grep", "PAT", _nonhidden_root(), None, "content", context=3
        )
        index = argv.index("-C")
        assert argv[index + 1] == "3"
        assert index < argv.index("--")

    def test_zero_values_add_nothing(self) -> None:
        root = _nonhidden_root()
        for engine in ("rg", "grep"):
            base = S._build_content_argv(engine, "PAT", root, None, "content")
            same = S._build_content_argv(
                engine, "PAT", root, None, "content",
                ignore_case=False, literal=False, context=0,
            )
            assert same == base

    @pytest.mark.parametrize(
        "engine,expected_flag,expected_context_pair",
        [
            ("rg", "--ignore-case", ["--context", "2"]),
            ("grep", "-i", ["-C", "2"]),
        ],
    )
    def test_handler_reaches_engine_with_switches(
        self, tmp_path: Path, monkeypatch, engine: str, expected_flag: str,
        expected_context_pair: list[str],
    ) -> None:
        """handler 级：三个开关真的进了子进程 argv（两条引擎路径）。"""
        stub = _EngineStub(f"{tmp_path}/a.txt:1:hit\n")
        monkeypatch.setattr(S, "_run_engine", stub)
        monkeypatch.setattr(S, "_has_command", _fake_which(engine, "grep", "find"))
        out = asyncio.run(
            S.search_files("PAT", str(tmp_path), ignore_case=True, literal=True, context=2)
        )
        argv = stub.calls[0]
        assert expected_flag in argv
        assert argv[argv.index(expected_context_pair[0]) + 1] == expected_context_pair[1]
        # 输出里能看到上下文提示（context 生效可见）
        assert "context: ±2" in out


# ══ P3 非法组合执行前拒绝 · invalid combinations refused up front ══════════


class TestValidation:
    """非法取值 / 非法组合 ⇒ ``Error: …`` + 「本条未执行」，引擎**一次都不跑**。"""

    @pytest.mark.parametrize(
        "kwargs,needle",
        [
            ({"context": 2, "target": "files"}, "requires target='content'"),
            ({"context": 2, "output_mode": "count"}, "requires target='content'"),
            ({"context": 2, "output_mode": "files_only"}, "requires target='content'"),
            ({"context": L.SEARCH_CONTEXT_MAX + 1}, "invalid 'context'"),
            ({"context": -1}, "invalid 'context'"),
            ({"context": "abc"}, "invalid 'context'"),
            ({"context": True}, "invalid 'context'"),
            ({"ignore_case": True, "target": "files"}, "only apply to target='content'"),
            ({"literal": True, "target": "files"}, "only apply to target='content'"),
            ({"ignore_case": "maybe"}, "invalid 'ignore_case'"),
            ({"literal": 3}, "invalid 'literal'"),
        ],
    )
    def test_refused_before_any_engine_run(
        self, tmp_path: Path, monkeypatch, kwargs: dict, needle: str
    ) -> None:
        def _boom(*_args, **_kwargs):
            raise AssertionError("非法组合必须**执行前**拒绝 —— 引擎不该被调用")

        monkeypatch.setattr(S, "_run_engine", _boom)
        monkeypatch.setattr(S, "_has_command", _fake_which("rg", "grep", "find"))
        out = S._search_files_sync("PAT", str(tmp_path), **kwargs)
        assert out.startswith("Error: "), out
        assert needle in out
        assert "本条未执行" in out

    def test_context_at_max_is_accepted(self, tmp_path: Path, monkeypatch) -> None:
        stub = _EngineStub(f"{tmp_path}/a.txt:1:hit\n")
        monkeypatch.setattr(S, "_run_engine", stub)
        monkeypatch.setattr(S, "_has_command", _fake_which("rg", "grep", "find"))
        out = S._search_files_sync("PAT", str(tmp_path), context=L.SEARCH_CONTEXT_MAX)
        assert out.startswith("🔍"), out
        assert str(L.SEARCH_CONTEXT_MAX) in stub.calls[0]

    def test_context_zero_with_files_target_is_fine(self, tmp_path, monkeypatch) -> None:
        """`context=0`（缺省值）配 `target='files'` 不算非法组合。"""
        stub = _EngineStub(text="")
        monkeypatch.setattr(S, "_run_engine", stub)
        monkeypatch.setattr(S, "_has_command", _fake_which("rg", "find"))
        out = S._search_files_sync("*.py", str(tmp_path), target="files", context=0)
        assert "Error:" not in out

    def test_rejection_is_visible_as_failure(self) -> None:
        """拒绝文案以 `Error:` 开头 ⇒ `registry.detect_failure_text` 记失败（可观测）。"""
        from shepherd.tools.registry import detect_failure_text

        msg = S._normalise_switches("files", "content", None, None, 2)
        assert isinstance(msg, str)
        assert detect_failure_text(msg)


# ══ P4 上下文行解析 · context output parsing ═══════════════════════════════


class TestContextOutput:
    """`context > 0`：上下文行（`-` 分隔）不是诊断；组间 `--`；输出有界。"""

    def _blocks_text(self, tmp_path: Path) -> str:
        # 与 rg 14.1.1 / GNU grep 3.11 实测形状一致（见 _parse_context_blocks 注释）
        return (
            f"{tmp_path}/a.txt-1-l1\n"
            f"{tmp_path}/a.txt:2:l2 PAT here\n"
            f"{tmp_path}/a.txt-3-l3\n"
            "--\n"
            f"{tmp_path}/a.txt-6-l6\n"
            f"{tmp_path}/a.txt:7:l7 PAT again\n"
            f"{tmp_path}/a.txt-8-l8\n"
        )

    def test_context_lines_are_not_diagnostics(self, tmp_path, monkeypatch) -> None:
        stub = _EngineStub(self._blocks_text(tmp_path))
        monkeypatch.setattr(S, "_run_engine", stub)
        monkeypatch.setattr(S, "_has_command", _fake_which("rg", "grep", "find"))
        out = S._search_files_sync("PAT", str(tmp_path), context=1)
        assert "引擎诊断" not in out
        assert "找到 2 个匹配" in out
        assert "   a.txt:2:l2 PAT here" in out
        assert "   a.txt-1-l1" in out
        assert "   a.txt-3-l3" in out
        assert "   --" in out                     # 组间分隔
        assert "   a.txt-8-l8" in out
        assert "context: ±1" in out               # 上下文提示可见

    def test_context_limit_counts_blocks(self, tmp_path, monkeypatch) -> None:
        stub = _EngineStub(self._blocks_text(tmp_path))
        monkeypatch.setattr(S, "_run_engine", stub)
        monkeypatch.setattr(S, "_has_command", _fake_which("rg", "grep", "find"))
        out = S._search_files_sync("PAT", str(tmp_path), context=1, limit=1)
        assert "找到 1 个匹配" in out
        assert "a.txt:2:l2 PAT here" in out
        assert "a.txt:7:l7 PAT again" not in out
        assert "已达条数上限" in out

    def test_context_output_is_bounded(self, tmp_path, monkeypatch) -> None:
        lines: list[str] = []
        for index in range(40):
            lines.append(f"{tmp_path}/a.txt-{index * 3 + 1}-ctx {index}")
            lines.append(f"{tmp_path}/a.txt:{index * 3 + 2}:PAT {index}")
            lines.append(f"{tmp_path}/a.txt-{index * 3 + 3}-ctx {index}")
            lines.append("--")
        stub = _EngineStub("\n".join(lines) + "\n")
        monkeypatch.setattr(S, "_run_engine", stub)
        monkeypatch.setattr(S, "_has_command", _fake_which("rg", "grep", "find"))
        monkeypatch.setattr(S, "MAX_OUTPUT_BYTES", 2_000)
        out = S._search_files_sync("PAT", str(tmp_path), context=1, limit=40)
        assert len(out.encode("utf-8")) <= 2_000 + 400     # 头 + 尾标 + 预留
        assert "已达输出上限" in out                         # 截断可见（不静默丢）

    def test_plain_context_lines_do_not_reach_context_parser(self, tmp_path, monkeypatch):
        """`context=0` 走旧解析：`-` 形状的行不会被当成匹配行（缺省路径零变化）。"""
        matched = S._parse_content_matches(
            f"{tmp_path}/a.txt-1-l1\n{tmp_path}/a.txt:2:l2\n", tmp_path, want=10
        )
        matches, diagnostics = matched
        assert matches == ["a.txt:2:l2"]
        assert diagnostics == [f"{tmp_path}/a.txt-1-l1"]


# ══ 真引擎端到端 · real engine behaviour ════════════════════════════════════


HAS_GREP = S._has_command("grep")
HAS_RG = S._has_command("rg")


@pytest.mark.parametrize(
    "engine,available",
    [
        ("rg", HAS_RG),
        ("grep", HAS_GREP),
    ],
)
class TestRealEngine:
    """真的跑子进程（不 stub 引擎）：开关**行为**也要对，不只 argv 对。"""

    def _tree(self, tmp_path: Path) -> Path:
        (tmp_path / "mixed.txt").write_text(
            "\n".join([
                "alpha",
                "line2 NeedleCase here",
                "line3",
                "line4 a.b literal-ish",
                "line5 axb regex-only",
                "line6",
            ]) + "\n",
            encoding="utf-8",
        )
        return tmp_path

    def test_ignore_case_finds_other_case(self, tmp_path, monkeypatch, engine, available):
        if not available:
            pytest.skip(f"{engine} not on PATH")
        root = self._tree(tmp_path)
        monkeypatch.setattr(S, "_has_command", _fake_which(engine, "find", "grep"))
        strict = S._search_files_sync("needlecase", str(root))
        loose = S._search_files_sync("needlecase", str(root), ignore_case=True)
        assert "未找到匹配" in strict
        assert "NeedleCase" in loose

    def test_literal_treats_regex_chars_literally(self, tmp_path, monkeypatch, engine, available):
        if not available:
            pytest.skip(f"{engine} not on PATH")
        root = self._tree(tmp_path)
        monkeypatch.setattr(S, "_has_command", _fake_which(engine, "find", "grep"))
        regex = S._search_files_sync("a.b", str(root))
        literal = S._search_files_sync("a.b", str(root), literal=True)
        assert "axb" in regex              # 正则 `.` 命中 axb
        assert "axb" not in literal       # 字面量只命中 a.b
        assert "a.b literal-ish" in literal

    def test_context_emits_surrounding_lines(self, tmp_path, monkeypatch, engine, available):
        if not available:
            pytest.skip(f"{engine} not on PATH")
        root = self._tree(tmp_path)
        monkeypatch.setattr(S, "_has_command", _fake_which(engine, "find", "grep"))
        out = S._search_files_sync("NeedleCase", str(root), ignore_case=True, context=1)
        assert "mixed.txt:2:line2 NeedleCase here" in out
        assert "   mixed.txt-1-alpha" in out
        assert "   mixed.txt-3-line3" in out
        assert "引擎诊断" not in out


# ══ 并发分类器 · concurrency classifier ═════════════════════════════════════


class TestConcurrencyClassifier:
    def test_new_keys_are_accepted(self) -> None:
        assert C.search_files_is_concurrency_safe(
            {"pattern": "x", "ignore_case": True, "literal": True, "context": 2}
        )

    def test_unknown_key_still_false(self) -> None:
        assert not C.search_files_is_concurrency_safe({"pattern": "x", "nope": 1})

    @pytest.mark.parametrize(
        "bad",
        [
            {"pattern": "x", "context": L.SEARCH_CONTEXT_MAX + 1},
            {"pattern": "x", "context": -1},
            {"pattern": "x", "context": "2"},
            {"pattern": "x", "context": True},
            {"pattern": "x", "ignore_case": "true"},
            {"pattern": "x", "literal": 1},
            {"pattern": "x", "target": "files", "ignore_case": True},
            {"pattern": "x", "target": "files", "literal": True},
            {"pattern": "x", "context": 1, "target": "files"},
            {"pattern": "x", "context": 1, "output_mode": "count"},
            {"pattern": "x", "context": 1, "output_mode": "files_only"},
        ],
    )
    def test_bad_shapes_fall_back_to_exclusive(self, bad: dict) -> None:
        assert not C.search_files_is_concurrency_safe(bad)

    def test_context_at_max_accepted(self) -> None:
        assert C.search_files_is_concurrency_safe(
            {"pattern": "x", "context": L.SEARCH_CONTEXT_MAX}
        )


# ══ schema / 说明 / 边界登记 · schema, description, limits ═════════════════


class TestSchemaAndLimits:
    def _schema(self) -> dict:
        return S.search_files_tool["input_schema"]["properties"]

    def test_schema_exposes_three_switches(self) -> None:
        props = self._schema()
        assert props["ignore_case"]["type"] == "boolean"
        assert props["ignore_case"]["default"] is False
        assert props["literal"]["type"] == "boolean"
        assert props["literal"]["default"] is False
        assert props["context"]["type"] == "integer"
        assert props["context"]["default"] == 0
        assert props["context"]["minimum"] == 0
        assert props["context"]["maximum"] == L.SEARCH_CONTEXT_MAX

    def test_context_bound_is_registered_once(self) -> None:
        """上限登记在 ``tool_limits.py``（一处登记，别处引用）—— schema / handler / 分类器同源。"""
        assert L.SEARCH_CONTEXT_MAX == 5
        assert S.MAX_CONTEXT_LINES is L.SEARCH_CONTEXT_MAX

    def test_description_maps_each_switch_to_grep_flag(self) -> None:
        description = S.search_files_tool["description"]
        assert "Use this instead of grep / grep -rn / grep -i / grep -F / grep -C in terminal." \
            in description
        assert "grep -i" in description and "--ignore-case" in description
        assert "grep -F" in description and "--fixed-strings" in description
        assert "grep -C N" in description and "--context N" in description
        # 不做项写清楚（边界对模型可见 · tool-system §5.1）
        assert "-v invert" in description and "--multiline" in description
        # 说明里写死的上限必须与登记值一致（description 要保持**静态字面量**，
        # 不能用 f-string 插值：隐式拼接一旦混入 f-string 会变成 ast.JoinedStr，
        # gen_inventory 认不出工具 ⇒ 从 framework-inventory 里消失）
        assert f"0-{L.SEARCH_CONTEXT_MAX}" in description

    def test_handler_signature_accepts_the_three_names(self) -> None:
        """registry 的未知参数门禁按 handler 签名查 ⇒ 三个名字必须在签名里。"""
        params = inspect.signature(S.search_files).parameters
        for name in ("ignore_case", "literal", "context"):
            assert name in params, name
        sync_params = inspect.signature(S._search_files_sync).parameters
        for name in ("ignore_case", "literal", "context"):
            assert name in sync_params, name

    def test_policy_unchanged(self) -> None:
        """只加参数：声明仍是单动作只读 + 汇总回合可用（不改审批判据）。"""
        sole = S.search_files_tool["policy"]["actions"]["*"]
        assert sole["risk"] == "read_only"
        assert sole["summary_turn"] is True
        assert sole["class"] == "read"
        assert sole["approval"] is None
