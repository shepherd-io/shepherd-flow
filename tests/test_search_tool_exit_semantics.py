"""search_files 退出码语义 · exit-code semantics

缺陷来源（**实测发现**，不是推测）：
  ``grep`` 只要遇到 **1 个**不可读路径就以 ``exit 2`` 收尾，而旧实现把 ``exit 2``
  **一律**当硬错误处理 ⇒ 「**无匹配 + 有不可读路径**」被报成
  「❌ 搜索失败 · Search failed」。
  生产环境的备份目录下有一个 root 属主的 ``.bak`` ⇒ 任何跨整个家目录的
  「无匹配」内容搜索都会显示「搜索失败」，把人和模型一起带偏
  （以为搜索坏了，其实只是"没找到"）。原始输出留档在验收报告里，不进仓库。

本文件锁死四条不变量（防回归）· four invariants locked in here：
  E1 「无匹配 + 有不可读」⇒ **未找到匹配** + 「跳过 N 个不可读路径」（**不是**失败）
  E2 「有匹配 + 有不可读」⇒ 结果照常返回 + 跳过可见（**不是**「引擎报错」）
  E3 真失败（非法正则 / 超时 / 命令缺失）⇒ **仍然是失败**（绝不一起吞掉）
  E4 ``rg`` 的 ``exit 2`` = 真错误 ⇒ **不得**套用 E1 的判定

⚠️ 引擎选择在测试里**显式伪造**（``_fake_which``）—— 本卡判定只对 ``grep`` 生效，
   若本机恰好装了 ``rg``，不伪造就会测成另一条分支（E4 就是那条分支）。
"""

from __future__ import annotations

from collections.abc import Iterator
import os
from pathlib import Path

import pytest

from shepherd.tools import search_tool as S

PATTERN = "NEEDLE_9f3a"
ABSENT = "ZZ_NO_SUCH_TOKEN_9f3a"

HAS_GREP = S._has_command("grep")
HAS_FIND = S._has_command("find")


# ── 辅助 · helpers ───────────────────────────────────────────


def _fake_which(*available: str):
    """伪造 PATH 探测 · fake ``shutil.which``（与 S 系列测试同款手法）。"""
    return lambda name: name in available


@pytest.fixture()
def grep_only(monkeypatch):
    """强制走 grep 分支（本卡判定只对 grep 生效）· force the grep engine."""
    if not HAS_GREP:
        pytest.skip("grep not on PATH")
    monkeypatch.setattr(S, "_has_command", _fake_which("grep", "find"))


@pytest.fixture()
def unreadable_file(tmp_path: Path) -> Path:
    """一个「属主也读不了」的文件（``chmod 000``）· an unreadable file.

    若环境不允许（例如以 root 运行，root 无视权限位）⇒ skip，宁可跳过也不假绿。
    """
    (tmp_path / "a.txt").write_text(f"alpha\nl2 {PATTERN} here\n", encoding="utf-8")
    locked = tmp_path / "locked.txt"
    locked.write_text("locked\n", encoding="utf-8")
    os.chmod(locked, 0o000)
    probe = S._run_engine(
        ["grep", "-r", "-n", "--color=never", "--", "zzz", str(tmp_path)], timeout_s=5
    )
    if not S._is_access_error(probe.text):
        pytest.skip("本环境造不出不可读文件（如 root 运行）· cannot create an unreadable file")
    return tmp_path


@pytest.fixture()
def unreadable_dir(tmp_path: Path) -> Iterator[Path]:
    """一个「列表都读不了」的目录（``chmod 000``）—— ``find`` 只在目录上才报 EACCES。"""
    sub = tmp_path / "nodir"
    sub.mkdir()
    (sub / "hidden.txt").write_text(PATTERN + "\n", encoding="utf-8")
    os.chmod(sub, 0o000)
    probe = S._run_engine(["find", str(tmp_path), "-type", "f"], timeout_s=5)
    if not S._is_access_error(probe.text):
        pytest.skip("本环境造不出不可读目录 · cannot create an unreadable directory")
    yield tmp_path
    os.chmod(sub, 0o755)          # 收尾：让 tmp_path 能被清掉


# ══ 分类原语 · the classification primitives ═══════════════════


def test_access_error_classification() -> None:
    """「这个路径读不到」与「引擎整体失败」必须分得开（exit 2 的两种语义）。"""
    assert S._is_access_error("grep: /srv/data/backups/x.bak: Permission denied")
    assert S._is_access_error("find: ‘/tmp/nodir’: Permission denied")
    assert S._is_access_error("grep: /x: 权限不够")
    assert S._is_access_error("grep: /x: No such file or directory")
    # 真错误 ⇒ 不得被判成「不可读」
    assert not S._is_access_error("grep: Unmatched [, [^, [:, [., or [=  ")
    assert not S._is_access_error("grep: invalid option -- 'Z'")

    access, rest = S._split_diagnostics(
        ["grep: /x: Permission denied", "grep: Unmatched ["]
    )
    assert access == ["grep: /x: Permission denied"]
    assert rest == ["grep: Unmatched ["]


def test_skipped_note_is_countable() -> None:
    """跳过计数必须**机器可读**（多路径合并靠它汇总）· the count must be parseable."""
    note = S._skipped_note(["grep: /a: Permission denied", "grep: /b: Permission denied"])
    assert "跳过 2 个不可读路径" in note
    assert S._skip_count_in(note) == 2
    assert S._skip_count_in("没有任何跳过") == 0


# ══ E1 无匹配 + 有不可读：**不是失败** ═════════════════════════


async def test_no_match_with_unreadable_file_is_not_a_failure(
    unreadable_file: Path, grep_only, capsys
) -> None:
    """核心断言：报「未找到匹配 + 跳过 1 个不可读」，**绝不**报「搜索失败」。"""
    out = await S.search_files(ABSENT, path=str(unreadable_file))
    with capsys.disabled():
        print("\n[E1 原始输出 · raw output]\n" + out)

    assert "未找到匹配" in out, out
    assert "搜索失败" not in out, out
    assert "跳过 1 个不可读路径" in out, out
    assert "Permission denied" in out, "诊断明细必须可见（不得静默跳过）"
    assert "(引擎 · Engine: grep)" in out


async def test_no_match_unreadable_also_holds_in_count_and_files_only(
    unreadable_file: Path, grep_only
) -> None:
    """三种 output_mode 口径一致 · the same verdict for every output mode."""
    for mode in ("content", "files_only", "count"):
        out = await S.search_files(ABSENT, path=str(unreadable_file), output_mode=mode)
        assert "未找到匹配" in out, f"{mode}: {out}"
        assert "搜索失败" not in out, f"{mode}: {out}"
        assert "跳过 1 个不可读路径" in out, f"{mode}: {out}"


# ══ E2 有匹配 + 有不可读：结果照常返回 ════════════════════════


async def test_match_with_unreadable_file_keeps_results(
    unreadable_file: Path, grep_only
) -> None:
    """「部分路径没读到」不得把**已有结果**说成引擎报错。"""
    out = await S.search_files(PATTERN, path=str(unreadable_file))

    assert "a.txt:2:" in out and PATTERN in out, out
    assert "找到 1 个匹配" in out
    assert "跳过 1 个不可读路径" in out
    assert "引擎报错" not in out, "「仅逐路径不可读」不是引擎报错"
    assert "仅逐路径不可读" in out, "退出码语义必须讲明白"


# ══ E3 真失败：**仍然是失败**（不得一起吞掉）═══════════════════


async def test_invalid_regex_exit2_is_still_a_failure(tmp_path: Path, grep_only) -> None:
    """``exit 2`` 的另一半语义：非法正则 = 真失败（真实引擎路径）。"""
    (tmp_path / "a.txt").write_text("x\n", encoding="utf-8")
    out = await S.search_files("([unclosed", path=str(tmp_path))

    assert "搜索失败" in out, out
    assert "未找到匹配" not in out, out
    assert "Unmatched" in out


async def test_exit2_with_mixed_diagnostics_is_still_a_failure(
    tmp_path: Path, grep_only, monkeypatch
) -> None:
    """不可读 + 真错误混在一起 ⇒ 按真错误报（不可读只是顺带的诊断）。"""
    monkeypatch.setattr(
        S, "_run_engine",
        lambda argv, *, timeout_s: S._EngineRun(
            argv=argv,
            exit_code=2,
            text="grep: /tmp/x: Permission denied\ngrep: Unmatched [",
            elapsed=0.01,
        ),
    )
    out = await S.search_files("x", path=str(tmp_path))

    assert "搜索失败" in out, out
    assert "Unmatched" in out, out


async def test_timeout_is_still_a_failure_not_no_matches(tmp_path: Path, monkeypatch) -> None:
    """超时 ≠ 无匹配（退出码语义修正**不得**动到这条）。"""
    monkeypatch.setattr(
        S, "_run_engine",
        lambda argv, *, timeout_s: S._EngineRun(
            argv=argv, exit_code=-9, text="", timed_out=True, elapsed=timeout_s
        ),
    )
    out = await S.search_files("x", path=str(tmp_path), timeout=1)

    assert "超时" in out and "超时 ≠ 无匹配" in out
    assert "未找到匹配" not in out


async def test_missing_command_is_still_a_failure(tmp_path: Path, monkeypatch) -> None:
    """命令缺失（rg/grep 都没有）⇒ 仍然是失败，且**不执行任何搜索**。"""
    monkeypatch.setattr(S, "_has_command", _fake_which())
    out = await S.search_files(ABSENT, path=str(tmp_path))

    assert "未执行任何搜索" in out
    assert "未找到匹配" not in out


async def test_spawn_failure_is_still_a_failure(tmp_path: Path, grep_only, monkeypatch) -> None:
    """引擎起不来（spawn 失败）⇒ 仍然是失败，不得退化成「无匹配」。"""
    monkeypatch.setattr(
        S, "_run_engine",
        lambda argv, *, timeout_s: S._EngineRun(
            argv=argv, exit_code=127, text="", spawn_failed=True, elapsed=0.01
        ),
    )
    out = await S.search_files(ABSENT, path=str(tmp_path))

    assert "无法启动搜索引擎" in out
    assert "未找到匹配" not in out


# ══ E4 rg 分支：**不得**被误改 ═══════════════════════════════


async def test_rg_exit2_stays_a_real_failure(tmp_path: Path, monkeypatch) -> None:
    """``rg`` 的 ``exit 2`` 只有「真错误」一种含义 ⇒ 不套用 grep 的判定。"""
    monkeypatch.setattr(S, "_has_command", _fake_which("rg", "find"))
    monkeypatch.setattr(
        S, "_run_engine",
        lambda argv, *, timeout_s: S._EngineRun(
            argv=argv, exit_code=2, text="rg: /tmp/x: Permission denied", elapsed=0.01
        ),
    )
    out = await S.search_files(ABSENT, path=str(tmp_path))

    assert "(引擎 · Engine: rg)" in out, out
    assert "搜索失败" in out, out
    assert "未找到匹配" not in out, out


# ══ 文件名查找同口径（find）· same caliber for name search ═════


async def test_file_name_search_counts_unreadable_as_skipped(
    unreadable_dir: Path, monkeypatch
) -> None:
    """``find`` 遇不可读目录（exit 1）⇒ 报「未找到匹配 + 跳过」，不静默丢诊断。"""
    if not HAS_FIND:
        pytest.skip("find not on PATH")
    monkeypatch.setattr(S, "_has_command", _fake_which("find"))

    out = await S.search_files("*.zzz", path=str(unreadable_dir), target="files")

    assert "未找到匹配" in out, out
    assert "搜索失败" not in out, out
    assert "跳过 1 个不可读路径" in out, out


# ══ 多路径合并：跳过计数必须能合计 ═══════════════════════════


def test_multi_root_merge_reports_total_skipped(unreadable_file: Path, grep_only) -> None:
    """合并层给出**合计**跳过数（可观测）· the merge layer aggregates the count."""
    roots = [str(unreadable_file), str(unreadable_file / "definitely-missing")]
    out = S._search_multi_roots(ABSENT, roots, "content", None, "content", 50, 0, 5)

    assert "多路径搜索" in out
    assert "合计跳过" in out and "1 个不可读路径" in out, out
    assert "不是目录" in out, "非目录的 root 仍要记「跳过」（既有行为不得回归）"


# ══ 正向对照 · positive control（防「修成搜不到」）═══════════════


async def test_plain_no_match_is_unchanged(tmp_path: Path, grep_only) -> None:
    """普通「无匹配」路径**逐字不变**（没有不可读路径时不得多出任何提示）。"""
    (tmp_path / "a.txt").write_text("nothing here\n", encoding="utf-8")
    out = await S.search_files(ABSENT, path=str(tmp_path))

    assert "未找到匹配" in out
    assert "跳过" not in out
    assert "搜索失败" not in out
