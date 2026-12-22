"""search_files 搜索护栏回归测试 · Search-tool guardrail regression tests.

任务 · task: 搜索工具重构（S1–S4，对齐 Hermes）
设计 · design: 设计文档「项目路径与搜索工具重构」· design spec (project paths & search)

事故背景 · Incident（2026-09-16 18:33:57 全机 OOM）：
  常驻监听服务（long-running listener）的 python3 进程 anon-rss 3.22 GB 被内核击杀
  （全机仅 3.6 GiB，swap 已用 88% ⇒ 无换页余量 ⇒ 直接 global OOM）。
  根因 = 内容搜索在 **agent 进程内**逐文件 read + Python 正则，且无大小/二进制/目录护栏；
  且 ``rg`` 缺失时**静默降级**到那条危险路径。

本文件锁死四条不变量（防回归）· Four invariants locked in here：
  S1 执行位置 —— 内容/文件名搜索**全部走子进程**；模块内**不存在**
     「在 agent 进程内读取文件内容」的路径（AST 级 + 行为级双重断言）。
     rg 缺失 ⇒ 回退 **grep（仍在进程外）** + 可发现提示 + logger.warning；两者都缺 ⇒ **报错**。
  S2 默认排除 —— 隐藏目录 / 二进制由引擎处理；``.git`` / ``node_modules`` / ``venv`` /
     ``site-packages`` / ``__pycache__`` / ``.cache`` 等显式剪枝；显式给出的根**优先**。
  S3 上限 —— 单行 ≤ 2000 字符、总输出 ≤ 50,000 字节、条数 ``limit`` + ``offset`` 分页，
     且**截断可见**。
  S4 超时 + 可观测 —— 子进程硬超时并**明确回报**（超时 ≠ 无匹配）；输出带实际引擎与已排除项。

⚠️ 任何一条断言失败都意味着「整机 OOM 事故可以重演」· a failing assertion here means the
   global-OOM incident is reproducible again.
"""

from __future__ import annotations

import ast
import builtins
import inspect
import textwrap
from pathlib import Path

import pytest

from shepherd.tools import search_tool as S

PATTERN = "SCAN_TARGET_9f3a"

HAS_RG = S._has_command("rg")
HAS_GREP = S._has_command("grep")
HAS_FIND = S._has_command("find")

# 本机可用的内容搜索引擎（测试环境真实值）· the real content engine on this box
ANY_CONTENT_ENGINE = HAS_RG or HAS_GREP
ANY_NAME_ENGINE = HAS_RG or HAS_FIND

requires_content_engine = pytest.mark.skipif(
    not ANY_CONTENT_ENGINE, reason="neither rg nor grep on PATH"
)
requires_name_engine = pytest.mark.skipif(
    not ANY_NAME_ENGINE, reason="neither rg nor find on PATH"
)


# ── 辅助 · helpers ───────────────────────────────────────────


def _fake_which(*available: str):
    """伪造 PATH 探测结果 · fake ``shutil.which`` for engine-selection tests."""
    return lambda name: name in available


def _nonhidden_root() -> Path:
    """一个**祖先也不含隐藏段**的搜索根 · a root whose ancestors are not hidden.

    ``pytest`` 的 ``tmp_path`` 跟随 ``TMPDIR``，而 ``TMPDIR`` 本身可能落在某个
    **隐藏目录**之下（隐藏段出现在路径的**祖先**里）—— 在 ``tmp_path`` 下再套子目录
    **也去不掉祖先的隐藏性**。而 ``search_tool._relaxed_filters()`` 是按根的
    **整条路径**判定「显式隐藏根」并据此放开隐藏排除的（设计取舍，不是 bug）。
    这两条用例断言的是 ``_build_*_argv`` 的**纯构造规则**（不读文件系统），所以给它一个
    **祖先不含隐藏段**的路径即可 —— 与宿主机 TMPDIR 解耦，两种 TMPDIR 下语义一致。
    """
    root = Path("/tmp/shepherd-search-guard-root")
    assert S._relaxed_filters(root)[0] is False, "该根不应被判为隐藏根"
    return root


def _make_tree(tmp_path: Path) -> Path:
    """一个典型的「雷区树」· a typical minefield tree.

    可见文件里放命中模式；雷区（.git / node_modules / .hidden / __pycache__）里也放 ——
    只有护栏真的生效，雷区里的命中才不会出现。
    """
    (tmp_path / "visible.txt").write_text(f"l1\nl2 {PATTERN} here\nl3\n", encoding="utf-8")
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "inside.py").write_text(f"{PATTERN}\n", encoding="utf-8")
    (pkg / "inside.txt").write_text(f"{PATTERN}\n", encoding="utf-8")
    for heavy in (".git", "node_modules", ".hidden", "__pycache__", "site-packages"):
        sub = tmp_path / heavy
        sub.mkdir()
        (sub / "leak.txt").write_text(f"{PATTERN}\n", encoding="utf-8")
    return tmp_path


# ══ S1 执行位置：进程外 ═══════════════════════════════════════
# 结构级断言 · structural assertion（验收标准 1）
#   源码里必须**不存在**「在 agent 进程内打开/读取文件」的路，且关键函数必须走子进程。


_FORBIDDEN_CALL_ATTRS = {
    "read_text", "read_bytes", "readline", "readlines", "open",
    "rglob", "glob", "iterdir", "walk", "listdir", "scandir",
}


def _module_tree() -> ast.Module:
    source = Path(S.__file__).read_text(encoding="utf-8")
    return ast.parse(source)


def test_no_in_process_file_reading_paths() -> None:
    """AST 断言：模块内没有任何「打开/遍历/读取文件」的调用。

    这就是事故的三角 —— 一旦有人把进程内回退路径加回来，本断言立刻红。
    """
    offenders: list[str] = []
    for node in ast.walk(_module_tree()):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name in _FORBIDDEN_CALL_ATTRS:
            offenders.append(f"line {node.lineno}: {name}(...)")
    assert offenders == [], f"检测到进程内文件读取/遍历路径 · in-process file access found: {offenders}"


def test_content_and_name_search_both_shell_out() -> None:
    """关键函数必须走子进程 —— 断言它们真的调用 ``_run_engine``。"""
    tree = _module_tree()
    functions = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    for func_name in ("_search_contents", "_search_names"):
        node = functions[func_name]
        calls = {
            call.func.id
            for call in ast.walk(node)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Name)
        }
        assert "_run_engine" in calls, f"{func_name} 未走子进程 · does not shell out"

    engine_calls = [
        call
        for call in ast.walk(functions["_run_engine"])
        if isinstance(call, ast.Call)
        and isinstance(call.func, ast.Attribute)
        and call.func.attr == "Popen"
    ]
    assert engine_calls, "_run_engine 必须用 subprocess.Popen 起子进程"


def test_no_silent_python_fallback_symbol_exists() -> None:
    """旧的进程内引擎（``_search_with_python_re``）不得以任何形式回来。"""
    source = Path(S.__file__).read_text(encoding="utf-8")
    assert "_search_with_python_re" not in source
    assert "rglob(" not in source
    assert ".read_text(" not in source
    assert "read_bytes(" not in source


@requires_content_engine
async def test_handler_never_opens_searched_files(tmp_path: Path, monkeypatch) -> None:
    """行为级断言：一次真实搜索中，**没有任何被搜索文件被本进程打开**。

    ★ 这是 S1 的核心证明 —— 内容从未进入 agent 进程。
    """
    _make_tree(tmp_path)
    tree_files = {p.resolve() for p in tmp_path.rglob("*") if p.is_file()}
    opened: list[str] = []
    real_open = builtins.open

    def spy(file, *args, **kwargs):  # type: ignore[no-untyped-def]
        try:
            resolved = Path(str(file)).resolve()
        except OSError:
            resolved = None
        if resolved is not None and resolved in tree_files:
            opened.append(str(resolved))
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy)
    out = await S.search_files(PATTERN, path=str(tmp_path))

    assert "visible.txt" in out, out
    assert opened == [], f"被搜索文件被 agent 进程打开了 · searched files were opened in-process: {opened}"


def test_engine_prefers_rg_then_grep_then_error(monkeypatch) -> None:
    """引擎优先级：rg → grep → **报错**（绝不静默降级到进程内）。"""
    monkeypatch.setattr(S, "_has_command", _fake_which("rg", "grep", "find"))
    assert S._content_engine() == "rg"

    monkeypatch.setattr(S, "_has_command", _fake_which("grep", "find"))
    assert S._content_engine() == "grep"

    monkeypatch.setattr(S, "_has_command", _fake_which())          # 两个都没有
    assert S._content_engine() is None


async def test_no_engine_reports_error_instead_of_searching(monkeypatch, tmp_path) -> None:
    """rg 与 grep 都缺失 ⇒ 明确报错，且**不执行任何搜索**（无进程内回退）。"""
    _make_tree(tmp_path)
    monkeypatch.setattr(S, "_has_command", _fake_which())

    out = await S.search_files(PATTERN, path=str(tmp_path))

    assert "未执行任何搜索" in out
    assert "apt-get install -y ripgrep" in out
    assert PATTERN not in out.split("本工具", 1)[0], "不得给出任何匹配（那是伪造的搜索结果）"
    assert "visible.txt" not in out


@requires_content_engine
async def test_rg_missing_falls_back_to_grep_with_hint_and_log(
    tmp_path: Path, monkeypatch, caplog: pytest.LogCaptureFixture
) -> None:
    """rg 缺失 ⇒ 回退 **grep（进程外）** + 返回值可发现提示 + logger.warning。"""
    _make_tree(tmp_path)
    monkeypatch.setattr(S, "_has_command", _fake_which("grep", "find"))

    with caplog.at_level("WARNING", logger=S.__name__):
        out = await S.search_files(PATTERN, path=str(tmp_path))

    assert "未检测到 ripgrep" in out
    assert "apt-get install -y ripgrep" in out
    assert "(引擎 · Engine: grep)" in out
    assert "进程外" in out
    assert any("回退 grep" in record.message for record in caplog.records), (
        "rg 缺失必须在网关日志里留痕 · fallback must be logged"
    )


# ══ S2 默认排除 ═══════════════════════════════════════════════


def test_excluded_dirs_cover_the_incident_heavyweights() -> None:
    """事故现场的几类重目录必须在显式剪枝表里 · heavy dirs from the incident."""
    for name in (".git", "node_modules", "venv", "site-packages", ".cache",
                 "__pycache__", ".mypy_cache"):
        assert name in S.EXCLUDED_DIRS, f"{name} 未被剪枝"


def test_grep_argv_has_engine_level_exclusions() -> None:
    """grep 回退必须带 ``-I``（二进制）与 ``--exclude-dir='.*'``（隐藏目录）。

    搜索根用 ``_nonhidden_root()`` —— 本机 TMPDIR 含隐藏段时根会被判为「显式隐藏根」
    而按设计放开隐藏排除（见 helper 注释）。
    """
    argv = S._build_content_argv("grep", PATTERN, _nonhidden_root(), None, "content")
    assert "-I" in argv
    assert "--exclude-dir=.*" in argv
    assert "--exclude-dir=node_modules" in argv
    assert "--exclude-dir=site-packages" in argv


def test_rg_argv_has_explicit_pruning_globs(tmp_path: Path) -> None:
    """rg 路径：隐藏/二进制交给 rg，重目录用显式 !glob 剪枝。"""
    argv = S._build_content_argv("rg", PATTERN, tmp_path, None, "content")
    assert "rg" == argv[0]
    assert "!**/node_modules/**" in argv
    assert "!**/site-packages/**" in argv
    assert argv[-2:] == [PATTERN, str(tmp_path)], "pattern/path 必须在末尾（-- 之后）"


def test_find_argv_prunes_heavy_dirs_and_sorts_by_mtime() -> None:
    """find 回退：剪枝 + 隐藏排除 + 交给 coreutils 按 mtime 排序取前 N。

    搜索根用 ``_nonhidden_root()``（同前：避免 TMPDIR 隐藏段触发「显式隐藏根优先」）。
    """
    argv = S._build_files_argv("find", "*.txt", _nonhidden_root(), head_n=51)
    assert argv[0] == "bash"
    script = argv[2]
    assert "-not -path '*/.*'" in script
    assert "-not -path '*/node_modules/*'" in script
    assert "sort -rn" in script and "head -n 51" in script


def test_explicit_root_overrides_exclusion(tmp_path: Path) -> None:
    """显式给出的根**优先** —— 否则就把工具「修成搜不到」（设计核心取舍）。"""
    hidden_root = tmp_path / ".hidden"
    hidden_root.mkdir()
    argv = S._build_content_argv("grep", PATTERN, hidden_root, None, "content")
    assert "--exclude-dir=.*" not in argv

    modules_root = tmp_path / "node_modules"
    modules_root.mkdir()
    argv = S._build_content_argv("grep", PATTERN, modules_root, None, "content")
    assert "--exclude-dir=node_modules" not in argv


@requires_content_engine
async def test_heavy_dirs_are_excluded_but_visible_hits_survive(tmp_path: Path) -> None:
    """雷区不泄（但**可见文件照旧命中** —— 防「修成搜不到」）。"""
    _make_tree(tmp_path)

    out = await S.search_files(PATTERN, path=str(tmp_path))

    assert "visible.txt" in out
    assert "pkg/inside.py" in out
    for heavy in (".git", "node_modules", ".hidden", "__pycache__", "site-packages"):
        assert f"{heavy}/leak.txt" not in out, f"{heavy} 未被排除 · not excluded"


@requires_content_engine
async def test_explicit_hidden_root_is_searchable(tmp_path: Path) -> None:
    """隐藏目录被**显式**指定 ⇒ 必须搜得到（否则 .hermes 里的配置就查不了了）。"""
    _make_tree(tmp_path)
    out = await S.search_files(PATTERN, path=str(tmp_path / ".hidden"))
    # 路径相对搜索根输出（形状与旧实现一致）· paths are relative to the search root
    assert "leak.txt" in out
    assert PATTERN in out
    assert "已放开" in out, "放开排除必须可见 · relaxing the filter must be visible"


def test_exclusion_note_is_visible() -> None:
    """「跳过了什么」必须写在输出里 —— 静默跳过等于修成搜不到。"""
    note = S._exclusion_note("grep", Path("/tmp"))
    assert "已排除" in note and "node_modules" in note and "隐藏目录" in note


# ══ S3 上限（单行 / 总字节 / 分页截断可见）═════════════════════


def test_cap_constants_match_hermes() -> None:
    """上限本身就是护栏（改动即回归）· the caps ARE the guard."""
    assert S.MAX_LINE_LENGTH == 2000
    assert S.MAX_OUTPUT_BYTES == 50_000
    assert S.DEFAULT_LIMIT == 50
    assert S.MAX_STDOUT_CAPTURE_BYTES > 0
    assert S.DEFAULT_TIMEOUT_SECONDS == 30


def test_render_report_never_exceeds_max_bytes() -> None:
    """最坏输入（大量超长行）⇒ 总输出仍 ≤ 50,000 字节，且截断**可见**。"""
    header = ["🔍 找到 999 个匹配 · Found 999 matches  (引擎 · Engine: grep)"]
    body = [f"   path/to/minified{i}.js:1:" + "var a=1;" * 500 for i in range(400)]

    out = S._render_report(header, body)

    assert len(out.encode("utf-8")) <= S.MAX_OUTPUT_BYTES
    assert "已达输出上限" in out
    for line in out.splitlines():
        assert len(line) <= S.MAX_LINE_LENGTH + len(" …[截断 · truncated]")
    assert "截断" in out


def test_render_report_truncates_long_single_line() -> None:
    """单条结果行超长必须截断（防 minified 单行撑成 MB 级）。"""
    out = S._render_report(["head"], ["   a.js:1:" + "z" * 9000])
    assert "截断" in out
    body_line = [line for line in out.splitlines() if "a.js:1:" in line][0]
    assert len(body_line) <= S.MAX_LINE_LENGTH + len(" …[截断 · truncated]")


@requires_content_engine
async def test_long_match_line_is_truncated(tmp_path: Path) -> None:
    (tmp_path / "min.js").write_text("var a=1;" + PATTERN + "z" * 9000 + "\n", encoding="utf-8")
    out = await S.search_files(PATTERN, path=str(tmp_path))
    assert "截断" in out
    assert len(out) < S.MAX_OUTPUT_BYTES


@requires_content_engine
async def test_offset_pagination(tmp_path: Path) -> None:
    """``limit`` + ``offset`` 分页：offset 跳过前 N 条，且分页可见。"""
    for index in range(5):
        (tmp_path / f"f{index}.txt").write_text(f"{PATTERN}\n", encoding="utf-8")

    first = await S.search_files(PATTERN, path=str(tmp_path), limit=2, offset=0)
    second = await S.search_files(PATTERN, path=str(tmp_path), limit=2, offset=2)

    assert "offset=2" in second
    def _hit_paths(out: str) -> set[str]:
        return {
            line.strip().split(":")[0]
            for line in out.splitlines()
            if line.strip().startswith("f") and PATTERN in line
        }

    first_paths = _hit_paths(first)
    second_paths = _hit_paths(second)
    assert len(first_paths) == 2 and len(second_paths) == 2
    assert first_paths.isdisjoint(second_paths)


@requires_content_engine
async def test_pagination_order_is_stable_across_calls(tmp_path: Path) -> None:
    """同一查询两次，**顺序必须一致** —— 分页的前提（回归判据）。

    根因（偶发故障）：rg 默认**多线程**输出，同一目录两次调用顺序可能不同 ⇒
    ``limit``+``offset`` 会重复/漏项。修法是让 rg ``--sort=path``；
    这条用例把"顺序稳定"变成**可断言**的，而不是靠碰运气。
    """
    for index in range(8):
        (tmp_path / f"f{index}.txt").write_text(f"{PATTERN}\n", encoding="utf-8")

    def _order(out: str) -> list[str]:
        return [
            line.strip().split(":")[0]
            for line in out.splitlines()
            if line.strip().startswith("f") and PATTERN in line
        ]

    orders = [_order(await S.search_files(PATTERN, path=str(tmp_path))) for _ in range(4)]

    assert len(orders[0]) == 8
    assert all(order == orders[0] for order in orders), orders


@requires_content_engine
async def test_pagination_pages_cover_all_without_duplicates(tmp_path: Path) -> None:
    """逐页翻完：**不重不漏**（跨页重复/漏项都是分页坏了）。"""
    for index in range(9):
        (tmp_path / f"f{index}.txt").write_text(f"{PATTERN}\n", encoding="utf-8")

    seen: list[str] = []
    for offset in (0, 3, 6):
        out = await S.search_files(PATTERN, path=str(tmp_path), limit=3, offset=offset)
        page = [
            line.strip().split(":")[0]
            for line in out.splitlines()
            if line.strip().startswith("f") and PATTERN in line
        ]
        assert len(page) == 3, out
        seen += page

    assert len(seen) == len(set(seen)), f"跨页重复: {seen}"
    assert sorted(seen) == [f"f{index}.txt" for index in range(9)], seen


@requires_content_engine
async def test_result_count_cap_is_announced(tmp_path: Path) -> None:
    """条数封顶必须说明「可能还有更多」，否则与「只有这么多」无法区分。"""
    for index in range(10):
        (tmp_path / f"f{index}.txt").write_text(f"{PATTERN}\n", encoding="utf-8")

    out = await S.search_files(PATTERN, path=str(tmp_path), limit=3)
    assert "找到 3 个匹配" in out
    assert "已达条数上限" in out


# ══ S4 超时 + 可观测 ══════════════════════════════════════════


def test_run_engine_enforces_hard_timeout() -> None:
    """子进程硬超时：到点杀，且**明确回报**（不伪装成「无结果」）。"""
    run = S._run_engine(["sleep", "20"], timeout_s=1)
    assert run.timed_out is True
    assert run.elapsed < 6
    assert run.exit_code != 0


def test_run_engine_missing_binary_is_reported() -> None:
    run = S._run_engine(["definitely-not-a-real-binary-zzz"], timeout_s=5)
    assert run.spawn_failed is True
    assert run.exit_code != 0


def test_run_engine_bounds_capture(monkeypatch) -> None:
    """回读上限：引擎输出无界 ⇒ agent 内存仍有界。"""
    monkeypatch.setattr(S, "MAX_STDOUT_CAPTURE_BYTES", 64 * 1024)
    run = S._run_engine(
        ["bash", "-c", "for i in $(seq 1 200000); do echo aaaaaaaaaaaaaaaaaaaa; done"],
        timeout_s=30,
    )
    assert run.capture_truncated is True
    # 字符数 ≤ 回读字节上限；重编码后最多 4 倍（替换字符的极端情形）
    assert len(run.text) <= 64 * 1024
    assert len(run.text.encode("utf-8")) <= 64 * 1024 * 4


async def test_handler_reports_timeout_not_no_matches(tmp_path: Path, monkeypatch) -> None:
    """返回层断言：超时必须写成「超时」，绝不能退化成「未找到匹配」。"""
    monkeypatch.setattr(
        S, "_run_engine",
        lambda argv, *, timeout_s: S._EngineRun(
            argv=argv, exit_code=-9, text="", timed_out=True, elapsed=timeout_s
        ),
    )
    out = await S.search_files(PATTERN, path=str(tmp_path), timeout=1)

    assert "超时" in out
    assert "超时 ≠ 无匹配" in out
    assert "未找到匹配" not in out


async def test_handler_reports_hard_engine_error(tmp_path: Path, monkeypatch) -> None:
    """引擎报错（正常收尾但无结果）⇒ 报错，不当成「无匹配」。"""
    monkeypatch.setattr(
        S, "_run_engine",
        lambda argv, *, timeout_s: S._EngineRun(
            argv=argv, exit_code=2, text="grep: Unmatched [", elapsed=0.01
        ),
    )
    out = await S.search_files("([unclosed", path=str(tmp_path))

    assert "搜索失败" in out
    assert "未找到匹配" not in out


@requires_content_engine
async def test_invalid_regex_is_surfaced(tmp_path: Path) -> None:
    """真实引擎路径：非法正则必须被讲出来（旧实现静默返回空）。"""
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
    out = await S.search_files("([unclosed", path=str(tmp_path))
    assert "搜索失败" in out or "引擎诊断" in out


@requires_content_engine
async def test_output_reports_engine_and_exclusions(tmp_path: Path) -> None:
    """S4 可观测：输出必须带**实际引擎**与**已排除项**。"""
    _make_tree(tmp_path)
    out = await S.search_files(PATTERN, path=str(tmp_path))

    engine = S._content_engine()
    assert f"(引擎 · Engine: {engine})" in out
    assert "🛡️ 排除 · Excluded" in out
    assert "耗时" in out


# ══ 正向对照 · positive controls（防「修成搜不到」）══════════════


@requires_content_engine
async def test_normal_content_search_still_works(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("l1\nl2 needle here\nl3\n", encoding="utf-8")

    out = await S.search_files("needle", path=str(tmp_path))

    assert "a.txt:2:l2 needle here" in out


@requires_content_engine
async def test_file_glob_filter_still_applies(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "b.py").write_text("needle\n", encoding="utf-8")

    out = await S.search_files("needle", path=str(tmp_path), file_glob="*.py")

    assert "a.py" in out and "pkg/b.py" in out
    assert "a.txt" not in out


@requires_content_engine
async def test_no_match_path_still_carries_hint(tmp_path: Path, monkeypatch) -> None:
    """无匹配路径最容易静默 —— 提示必须照带。"""
    (tmp_path / "a.txt").write_text("nothing here\n", encoding="utf-8")
    monkeypatch.setattr(S, "_has_command", _fake_which("grep", "find"))

    out = await S.search_files("NO_SUCH_TOKEN_zzz", path=str(tmp_path))

    assert "未找到匹配" in out
    assert "未检测到 ripgrep" in out
    assert "(引擎 · Engine: grep)" in out


@requires_content_engine
async def test_content_output_modes(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("needle\nneedle\n", encoding="utf-8")

    files_only = await S.search_files("needle", path=str(tmp_path), output_mode="files_only")
    count = await S.search_files("needle", path=str(tmp_path), output_mode="count")

    assert "a.txt" in files_only
    assert "找到 2 个匹配" in count


@requires_name_engine
async def test_file_name_search_works(tmp_path: Path) -> None:
    _make_tree(tmp_path)

    out = await S.search_files("*.py", path=str(tmp_path), target="files")

    assert "pkg/inside.py" in out
    assert "node_modules/leak" not in out
    assert "leak.txt" not in out


@requires_name_engine
async def test_file_name_search_missing_path(tmp_path: Path) -> None:
    out = await S.search_files("*.zzz", path=str(tmp_path), target="files")
    assert "未找到匹配" in out


@requires_name_engine
async def test_file_search_reports_engine(tmp_path: Path) -> None:
    engine = "rg" if HAS_RG else "find"
    out = await S.search_files("*.py", path=str(tmp_path), target="files")
    assert f"(引擎 · Engine: {engine})" in out


async def test_bad_paths_are_rejected(tmp_path: Path) -> None:
    """不存在的路径 ⇒ 报错且提示可执行；文件路径 ⇒ 直接搜该文件（#308 契约变更）。

    契约变更（#308）：旧版对「存在的文件」返回 ``❌ 路径不是目录`` ⇒ 模型只能原地改参数重试
    （7 天审计里 96 次，占 search_files 全部错误的 24.7% 里最大头）。现在文件路径直接搜该文件；
    「路径不是目录」只剩非普通文件/目录（设备 / FIFO）这一档 —— 仍带 read_file 提示。
    """
    missing = await S.search_files(PATTERN, path=str(tmp_path / "nope"))
    assert "目录不存在" in missing
    assert "read_file" in missing  # 可执行提示，不是光秃秃一句报错

    a_file = tmp_path / "a.txt"
    a_file.write_text("x\n", encoding="utf-8")
    searched = await S.search_files(PATTERN, path=str(a_file))
    assert "路径是文件" in searched
    assert "文件 · File" in searched
    assert "路径不是目录" not in searched


@requires_content_engine
async def test_file_path_content_search_only_that_file(tmp_path: Path) -> None:
    """path 是文件 ⇒ 命中该文件；兄弟文件不混进来（语义清晰）."""
    target = tmp_path / "a.txt"
    target.write_text(f"head\n{PATTERN} in a\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text(f"{PATTERN} in b\n", encoding="utf-8")

    out = await S.search_files(PATTERN, path=str(target))

    assert "a.txt:2:" in out, out
    assert PATTERN in out
    assert "b.txt" not in out, out
    assert "路径是文件" in out
    assert "文件 · File" in out


@requires_content_engine
async def test_file_path_content_search_no_match_still_explains(tmp_path: Path) -> None:
    """文件路径 + 无匹配：「未找到匹配」+ 仍说明搜的是该文件（不是「搜坏了」）."""
    target = tmp_path / "a.txt"
    target.write_text("nothing\n", encoding="utf-8")

    out = await S.search_files("NO_SUCH_TOKEN_zzz", path=str(target))

    assert "未找到匹配" in out
    assert "路径是文件" in out
    assert "文件 · File" in out


@requires_name_engine
async def test_file_path_name_search_accepts_and_filters(tmp_path: Path) -> None:
    """target='files' + 文件路径：按文件名 glob 命中 / 未命中都可解释."""
    target = tmp_path / "a.py"
    target.write_text("x\n", encoding="utf-8")
    (tmp_path / "b.py").write_text("x\n", encoding="utf-8")

    hit = await S.search_files("*.py", path=str(target), target="files")
    assert "a.py" in hit
    assert "b.py" not in hit
    assert "路径是文件" in hit

    miss = await S.search_files("*.zzz", path=str(target), target="files")
    assert "未找到匹配" in miss
    assert "路径是文件" in miss


# ══ 工具契约 · tool schema contract ══════════════════════════


def test_tool_schema_exposes_pagination_and_timeout() -> None:
    """分页与超时必须是模型可见参数（否则护栏等于没接上）。"""
    props = S.search_files_tool["input_schema"]["properties"]
    for name in ("limit", "offset", "timeout"):
        assert name in props, f"{name} 未暴露给模型"
    assert props["offset"]["default"] == 0
    assert props["timeout"]["default"] == S.DEFAULT_TIMEOUT_SECONDS
    assert S.search_files_tool["input_schema"]["required"] == ["pattern"]


def test_handler_is_async_and_accepts_new_params() -> None:
    signature = inspect.signature(S.search_files)
    assert inspect.iscoroutinefunction(S.search_files)
    for name in ("pattern", "path", "target", "file_glob", "output_mode",
                 "limit", "offset", "timeout"):
        assert name in signature.parameters


def test_module_docstring_states_the_invariant() -> None:
    """架构铁律必须留在模块头 —— 下一个人改代码前得看见。"""
    doc = textwrap.dedent(S.__doc__ or "")
    assert "子进程" in doc
    assert "禁止" in doc
