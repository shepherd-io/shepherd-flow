"""search_files 内容搜索 OOM 硬保护回归测试 · OOM hard-guard regression tests.

事故 · Incident (2026-09-16 18:33:57)：全机 OOM（global_oom），
`shepherd-listener.service` 的 python3 进程 anon-rss 3.22 GB 被内核击杀
（全机仅 3.6 GiB，swap 已用 88% ⇒ 无换页余量 ⇒ 直接 global OOM）。

根因链 · Root-cause chain：
  ① 本机无 rg ⇒ 内容搜索静默回退 `_search_with_python_re()`；
  ② 回退路径无大小上限 / 无二进制排除 / `sorted(rglob())` 全量物化；
  ③ 命中 738 MB 的 profile state.db ⇒ 单次约 1.5–3 GB ⇒ 整机 OOM。

本文件锁死修复后的三条硬保护（防回归）· This file locks in the three hard guards:
  ① 大小上限 —— 超限文件**从不被打开**（毒药文件证明）+ 跳过计数
  ② 二进制 / 大目录 —— 扩展名黑名单 + NUL 嗅探 + 目录剪枝，均有跳过计数
  ③ 正向对照 —— 正常小文件的内容搜索**仍然工作**（防「修成搜不到」）

另含 · also covered：rg 缺失必须**可发现**（输出带安装提示 + 不静默降级）。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from shepherd.tools import search_tool as S

PATTERN = "SCAN_TARGET_9f3a"
# 6 MB 的临时大文件（> 5 MB 上限）· 6 MB, just over the 5 MB cap
_OVERSIZED_LINES = 100_000


def _write_oversized(path: Path) -> Path:
    """写一个超过上限、且**内含必中模式**的文件（毒药文件）。
    Write an oversized file that contains a would-be match ("poison" file).
    """
    path.write_text(PATTERN + "\n" + ("x" * 64 + "\n") * _OVERSIZED_LINES, encoding="utf-8")
    assert path.stat().st_size > S.MAX_CONTENT_FILE_BYTES
    return path


# ── ① 大小上限 · size cap ─────────────────────────────────────


def test_oversized_file_is_skipped_and_counted(tmp_path: Path) -> None:
    """超限文件不产生匹配，且计入 skipped_large。"""
    _write_oversized(tmp_path / "huge.log")
    (tmp_path / "small.txt").write_text(PATTERN + " small\n", encoding="utf-8")

    matches, stats = S._search_with_python_re(PATTERN, tmp_path)

    assert all("huge.log" not in m for m in matches), matches
    assert [m for m in matches if "small.txt" in m], matches
    assert stats["skipped_large"] == 1
    assert stats["scanned_files"] == 1


def test_oversized_file_is_never_opened(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """硬断言：超限文件**根本没有被打开**（而不是「读了再丢」）。

    这是本次事故的核心 —— 旧实现 read_text() 对 738 MB 的文件读全文。
    """
    big = _write_oversized(tmp_path / "huge2.log")
    opened: list[Path] = []
    real_open = Path.open

    def spy(self: Path, *args: object, **kwargs: object):  # type: ignore[no-untyped-def]
        if self == big:
            opened.append(self)
        return real_open(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "open", spy)

    matches, stats = S._search_with_python_re(PATTERN, tmp_path)

    assert opened == [], "超限文件被打开了 —— 大小上限保护失效"
    assert matches == []
    assert stats["skipped_large"] == 1


def test_guard_threshold_constants() -> None:
    """上限常量本身是保护的一部分（改动即回归）· the cap itself is the guard."""
    assert S.MAX_CONTENT_FILE_BYTES == 5 * 1024 * 1024
    assert S.MAX_CONTENT_FILE_MB == 5


# ── ② 二进制 / 非文本排除 · binary exclusion ─────────────────


def test_binary_suffix_is_skipped_and_counted(tmp_path: Path) -> None:
    """*.db 黑名单：即使内容里含模式也不得命中（738 MB state.db 同类）。"""
    (tmp_path / "state.db").write_bytes(PATTERN.encode() + b"\x00" * 128)
    (tmp_path / "note.txt").write_text(PATTERN + " in text\n", encoding="utf-8")

    matches, stats = S._search_with_python_re(PATTERN, tmp_path)

    assert all("state.db" not in m for m in matches), matches
    assert any("note.txt" in m for m in matches), matches
    assert stats["skipped_binary"] == 1


def test_nul_sniff_skips_extensionless_binary(tmp_path: Path) -> None:
    """无扩展名的二进制（NUL 字节）被嗅探拦下 —— 黑名单之外的第二道闸。"""
    (tmp_path / "core").write_bytes(b"\x7fELF\x02\x01\x01\x00" + PATTERN.encode() + b"\x00" * 64)
    (tmp_path / "notes.md").write_text(PATTERN + " readable\n", encoding="utf-8")

    matches, stats = S._search_with_python_re(PATTERN, tmp_path)

    assert all("core" not in m for m in matches), matches
    assert any("notes.md" in m for m in matches), matches
    assert stats["skipped_binary"] == 1


@pytest.mark.parametrize("name", ["a.db", "b.pack", "c.img", "d.sqlite", "e.pyc"])
def test_blacklisted_suffixes_are_recognised(name: str) -> None:
    """扩展名黑名单覆盖事故现场的几类重文件 · suffix blacklist coverage."""
    assert S._is_binary_suffix(Path("/tmp") / name) is True


# ── ② 大目录剪枝 · heavy-dir pruning ────────────────────────


def test_heavy_dirs_are_pruned_and_counted(tmp_path: Path) -> None:
    """.git / node_modules / __pycache__ 整棵不进，且剪枝计数可见。"""
    for dirname in (".git", "node_modules", "__pycache__"):
        sub = tmp_path / dirname
        sub.mkdir()
        (sub / "hit.txt").write_text(PATTERN + " hidden\n", encoding="utf-8")
    (tmp_path / "visible.txt").write_text(PATTERN + " visible\n", encoding="utf-8")

    matches, stats = S._search_with_python_re(PATTERN, tmp_path)

    assert len(matches) == 1 and "visible.txt" in matches[0], matches
    assert stats["skipped_dirs"] == 3


# ── ③ 正向对照 · positive controls（防「修成搜不到」）────────


def test_normal_content_search_still_works(tmp_path: Path) -> None:
    """正常小文件：命中、行号、零跳过 —— 加固不得改变正常行为。"""
    (tmp_path / "a.txt").write_text("l1\nl2 needle here\nl3\n", encoding="utf-8")

    matches, stats = S._search_with_python_re("needle", tmp_path)

    assert matches == ["a.txt:2:l2 needle here"]
    assert stats["scanned_files"] == 1
    assert stats["skipped_large"] == 0
    assert stats["skipped_binary"] == 0
    assert stats["skipped_dirs"] == 0


def test_file_glob_filter_still_applies(tmp_path: Path) -> None:
    """file_glob 过滤语义保持（等价旧 rglob 的名字语义）。"""
    (tmp_path / "a.py").write_text("needle\n", encoding="utf-8")
    (tmp_path / "a.txt").write_text("needle\n", encoding="utf-8")
    sub = tmp_path / "pkg"
    sub.mkdir()
    (sub / "b.py").write_text("needle\n", encoding="utf-8")

    matches, _ = S._search_with_python_re("needle", tmp_path, "*.py")

    assert sorted(matches) == ["a.py:1:needle", "pkg/b.py:1:needle"]


def test_limit_and_early_exit(tmp_path: Path) -> None:
    """limit 生效（每文件都不再读全量、拿到够数即退出）。"""
    for i in range(20):
        (tmp_path / f"f{i:02d}.txt").write_text("needle\n", encoding="utf-8")

    matches, _ = S._search_with_python_re("needle", tmp_path, limit=3)

    assert len(matches) == 3


def test_invalid_regex_returns_empty(tmp_path: Path) -> None:
    """非法正则不炸、返回空（保持旧行为）。"""
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
    matches, stats = S._search_with_python_re("([unclosed", tmp_path)
    assert matches == []
    assert stats["scanned_files"] == 0


def test_long_line_is_truncated(tmp_path: Path) -> None:
    """单条结果行有上限（防 minified 单行把结果撑成 MB 级）。"""
    (tmp_path / "min.js").write_text("var a=1;" + "needle" + "z" * 5000 + "\n", encoding="utf-8")
    matches, _ = S._search_with_python_re("needle", tmp_path)
    assert len(matches) == 1
    assert len(matches[0]) <= S._MAX_MATCH_LINE_CHARS + 40


# ── ② rg 缺失必须可发现 · rg fallback must be discoverable ──


async def test_handler_hint_and_guard_note_when_rg_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """rg 缺失 ⇒ 输出必须带安装提示 + 跳过计数（绝不静默降级）。"""
    monkeypatch.setattr(S, "_has_rg", lambda: False)
    _write_oversized(tmp_path / "huge.log")
    (tmp_path / "ok.txt").write_text(PATTERN + " ok\n", encoding="utf-8")

    out = await S.search_files(PATTERN, path=str(tmp_path), target="content")

    assert "未检测到 ripgrep" in out
    assert "apt-get install -y ripgrep" in out
    assert "硬保护生效" in out
    assert "跳过 1 个超大文件" in out
    assert "ok.txt" in out
    assert "(引擎 · Engine: re)" in out


async def test_handler_no_match_path_still_carries_hint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """无匹配路径也要带提示（旧实现在这里最容易静默）。"""
    monkeypatch.setattr(S, "_has_rg", lambda: False)
    (tmp_path / "a.txt").write_text("nothing here\n", encoding="utf-8")

    out = await S.search_files("NO_SUCH_TOKEN_zzz", path=str(tmp_path), target="content")

    assert "未找到匹配" in out
    assert "未检测到 ripgrep" in out


# ── 源码级防回归 · source-level regression lock ──────────────


def test_no_unbounded_full_read_or_materialisation() -> None:
    """源码级锁：危险写法不得回来 · dangerous patterns must not return.

    锁定三件事（事故的三角）：
      - `sorted(root.rglob(...))` 全量物化路径列表
      - `.read_text(` 无界全文读入
      - `text.split(` 再复制一份全部行
    """
    src = Path(S.__file__).read_text(encoding="utf-8")
    assert "sorted(search_path.rglob" not in src
    assert ".read_text(" not in src
    assert "text.split(" not in src
