"""F 系列 · ``read_file``「三层访问分层」验收单测 · Acceptance tests.

设计依据 · Design: 设计文档「项目路径与搜索工具重构」v1.0
  —— §11.2 访问分层（≤100 KB 直读 / 100 KB–5 MB 区间读 / >5 MB 拒绝整读 + 明确「该怎么做」）
     §11.1 代码文件 100–500 行 ≈ 4–25 KB（ESLint max-lines）
     §12.13 框架级判据：完成任务所需的内存，不应随『数据源大小』线性增长
基线 commit · Baseline: ``dc841de``（P-Tools 完成态）

本文件断言的 5 件事：

  1. ⭐ **> range_max_bytes ⇒ 不整读**（**行为级探针**：``open`` / ``read_text`` /
     ``read_bytes`` 对该文件**一次都没被调用**；``stat`` 被调用 ⇒ 先看元数据再定层）
  2. ⭐ **四类引导各自成立**，且返回值含「**为什么 + 该怎么做**」
     （``.db`` ⇒ 查询 ／ ``.jsonl``/.csv/.log ⇒ 按行区间 + 过滤 ／ 二进制/pack ⇒ 只回元数据 ／
       代码意外超限 ⇒ 建议拆分）
  3. ⭐ **中间层**：``offset`` / ``limit`` 生效，且返回值**告知总行数**
  4. ⭐ **正向对照**：正常小文件读取**逐字不变**（含与 baseline 的**差分 A/B**，``diff`` 为空）
  5. ⭐ **结构级 / AST 断言**：不存在「对 > range_max_bytes 文件整读」的路径
     （读取调用点**只**存在于两个分层函数内；拒绝路径**零读取调用**；
       ``_handler`` 里 stat/分层的行号**早于**任何读取调用；无全文读取 API；上界**不写死**）

⚠️ 测试自隔离：``SHEPHERD_HOME`` 指向临时目录（**不读生产** ``~/.shepherd``），
   需要覆盖上界的用例自建 ``shared.yaml`` —— 这正是 §12.1「上界走共享配置」的验证点。
"""

from __future__ import annotations

import ast
import builtins
import importlib
import io
import os
import pathlib
import subprocess
import sys
import tracemalloc
import types
from pathlib import Path

import pytest

from shepherd import config_loader as _config_loader
from shepherd.flow import project_context as pctx

#: ``from shepherd.tools import read_file`` 拿到的是**工具定义 dict**（同名导出遮蔽模块）
#: ⇒ 按模块路径 import，才能直接调 ``_handler`` / 内部函数
RF = importlib.import_module("shepherd.tools.read_file")

REPO = Path(__file__).resolve().parents[1]
MODULE_PATH = REPO / "src/shepherd/tools/read_file.py"

#: 基线（改动前）· baseline commit for the differential A/B
BASELINE_COMMIT = "dc841de"

MB = 1024 * 1024
HUGE_BYTES = 6 * MB          # > range_max_bytes (5 MB)
NEAR_LIMIT_BYTES = int(4.9 * MB)   # < range_max_bytes ⇒ 必须仍然读得到（防「修成读不动」）


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated_workspace(tmp_path, monkeypatch):
    """每次用例：独立 workspace + 独立 SHEPHERD_HOME（**不碰生产配置**）.

    默认**不放** ``shared.yaml`` ⇒ 走 ``config_loader.DEFAULT_CONFIG`` 的内置默认
    （= Layer 0 单一真源）；要验证「上界可被共享配置覆盖」的用例自建文件。
    """
    ws = tmp_path / "ws"
    ws.mkdir()
    home = tmp_path / "shepherd-home"
    home.mkdir()
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(ws))
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILE", raising=False)
    return ws


def _write_shared_yaml(home: Path, body: str) -> None:
    """在隔离的 SHEPHERD_HOME 下落一份 shared.yaml（实例层覆盖）· Instance-layer override."""
    (home / "shared.yaml").write_text(body, encoding="utf-8")


def _run(coro):
    """跑一个 async handler（pytest-asyncio 的 ``asyncio_mode=auto`` 下也可直接 await，
    这里显式跑以保证与本文件其余同步断言一致）."""
    import asyncio

    return asyncio.run(coro)


def _make_file(ws: Path, name: str, size: int, *, line: bytes = b"") -> Path:
    """造一个**接近目标大小**的文件（用固定行宽，避免一次性物化巨串）."""
    path = ws / name
    unit = line or (b"x" * 63 + b"\n")          # 64 B/行
    repeats = max(1, size // len(unit))
    with path.open("wb") as fh:
        for _ in range(repeats):
            fh.write(unit)
    return path


# ── ① 正常小文件：逐字不变（正向对照）────────────────────────────────

def test_tier1_small_file_returned_verbatim(_isolated_workspace) -> None:
    """第 1 层：≤100 KB ⇒ 直接读，返回值**逐字**等于文件内容（不加任何注解）."""
    ws = _isolated_workspace
    cases = {
        "plain.txt": "hello needle\n",
        "no_trailing_newline.txt": "no newline at end",
        "unicode.md": "# 标题\n\n中文内容 🐑\n",
        "empty.txt": "",
        "multiline.py": "def f():\n    return 1\n",
    }
    for name, body in cases.items():
        (ws / name).write_text(body, encoding="utf-8")
        assert _run(RF._handler(name)) == body, name


def test_tier1_error_messages_unchanged(_isolated_workspace) -> None:
    """第 1 层错误文案与改动前**逐字一致**（不回归）.

    ⚠️ **只覆盖相对路径锚点内**的路径 —— §十三（作用域统一）把「越界」那一支显式改成了
    「允许 + 标注 + 审计」，§13.2 又把**未绑定**那一档的说法改成「范围未限定」（不再叫
    「越界」）；因此 ``/etc/hostname``（锚点之外）不再走错误文案：
    见下面的 :func:`test_tier1_outside_anchor_path_is_read_with_unbounded_mark` 与
    ``test_project_tools.py::test_unbound_outside_anchor_is_allowed_with_unbounded_mark``。
    """
    ws = _isolated_workspace
    (ws / "sub").mkdir()
    assert _run(RF._handler("missing.txt")) == "Error: file not found: missing.txt"
    assert _run(RF._handler("sub")) == "Error: path is a directory: sub"


def test_tier1_outside_anchor_path_is_read_with_unbounded_mark(_isolated_workspace) -> None:
    """⭐ §13.2：锚点（workspace）之外的路径 ⇒ **照常读到** + 「范围未限定」提示.

    依据：§13.2 裁定 3「未绑定 Project ⇒ 不做范围限制」——
    硬拒是「agent 绕道 ``terminal`` 读文件」的直接成因；撤掉范围后**没有「越界」概念**，
    只声明「范围未限定」（可见性），照常执行 + 审计。
    """
    out = _run(RF._handler("/etc/hostname"))
    assert out.startswith(Path("/etc/hostname").read_text(encoding="utf-8").strip())
    assert "未绑定项目 ⇒ 范围未限定" in out
    assert "超出项目路径范围" not in out                  # 旧措辞已撤
    assert "已照常执行（未做范围限制，不拦截）" in out
    assert "Error: path escapes workspace" not in out
    # 锚点内的路径**不带**标注（不回归的判据）
    assert "范围未限定" not in _run(RF._handler("missing.txt"))
    assert "超出项目路径范围" not in _run(RF._handler("missing.txt"))


def test_tier1_crlf_is_read_like_before(_isolated_workspace) -> None:
    """CRLF 文件：与改动前同样走通用换行（``read_text`` 语义），行为不变."""
    ws = _isolated_workspace
    (ws / "crlf.txt").write_bytes(b"a\r\nb\r\n")
    assert _run(RF._handler("crlf.txt")) == "a\nb\n"


# ── ② 中间层：区间读 + 总行数 ────────────────────────────────────────

def test_tier2_reports_total_lines_and_pages(_isolated_workspace) -> None:
    """第 2 层：100 KB–5 MB ⇒ 区间读，**返回值含总行数**，并给出「继续读」的下一步."""
    ws = _isolated_workspace
    path = _make_file(ws, "mid.log", 200 * 1024)
    total = path.read_bytes().count(b"\n")

    out = _run(RF._handler("mid.log"))
    assert out.startswith(path.read_text(encoding="utf-8").splitlines()[0])
    assert f"共 {total:,} 行" in out, out[-400:]
    assert "本次显示 1–500 行" in out
    assert "offset=501" in out                    # 告知怎么继续
    assert "为什么 · Why" in out

    # 第二页：offset / limit 生效
    page2 = _run(RF._handler("mid.log", offset=501, limit=10))
    lines = page2.splitlines()
    assert len(lines[:10]) == 10
    assert lines[0] == path.read_text(encoding="utf-8").splitlines()[500]
    assert f"共 {total:,} 行" in page2
    assert "本次显示 501–510 行" in page2


def test_tier2_limit_is_capped_and_reported(_isolated_workspace) -> None:
    """``limit`` 超过单次上限 ⇒ 封顶**可见**（不静默改数）."""
    ws = _isolated_workspace
    _make_file(ws, "mid.csv", 200 * 1024)
    cap = RF.DEFAULT_READ_LIMITS.range_max_limit
    out = _run(RF._handler("mid.csv", offset=1, limit=cap + 500))
    assert f"本次显示 1–{cap} 行" in out, out[-400:]
    assert f"limit 已封顶到 {cap} 行" in out


def test_tier2_offset_past_end_is_reported(_isolated_workspace) -> None:
    """``offset`` 越过文件末尾 ⇒ 明确回报（不伪装成空文件）."""
    ws = _isolated_workspace
    _make_file(ws, "mid.jsonl", 200 * 1024)
    out = _run(RF._handler("mid.jsonl", offset=10**9, limit=5))
    assert "已越过文件末尾" in out
    assert "共 " in out


def test_tier2_near_limit_file_is_still_readable(_isolated_workspace) -> None:
    """⭐ 正向对照：刚好**低于** 5 MB 的文件仍然读得到（防「修成读不动」）."""
    ws = _isolated_workspace
    path = _make_file(ws, "almost.log", NEAR_LIMIT_BYTES)
    assert path.stat().st_size <= RF.DEFAULT_READ_LIMITS.range_max_bytes
    out = _run(RF._handler("almost.log", offset=1, limit=2))
    assert "拒绝整读" not in out
    assert "区间读 · range read" in out


def test_tier2_range_read_memory_does_not_follow_file_size(_isolated_workspace) -> None:
    """§12.13：区间读的内存 ∝ ``limit``，**不** ∝ 文件大小（流式，不整读）."""
    ws = _isolated_workspace
    path = _make_file(ws, "big_stream.log", 3 * MB)
    size = path.stat().st_size

    tracemalloc.start()
    try:
        out = _run(RF._handler("big_stream.log", offset=1000, limit=200))
        _current, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert "区间读 · range read" in out
    assert peak < size / 4, f"peak={peak} size={size} — 读区间不该按文件大小涨内存"


# ── ③ 第 3 层：拒绝整读 + 四类引导 ──────────────────────────────────

class _ReadProbe:
    """读取探针 ·记录**所有**可能的读取入口（零遗漏）.

    覆盖四个入口：``builtins.open`` / ``io.open`` / ``pathlib.Path.open`` /
    ``Path.read_text`` / ``Path.read_bytes``（``Path.open`` 内走 ``io.open``，
    单补 ``builtins.open`` 会漏 —— 这是本探针的关键细节）。
    """

    def __init__(self) -> None:
        self.reads: list[tuple[str, str]] = []
        self.stats: list[str] = []

    def reads_for(self, path: Path) -> list[tuple[str, str]]:
        target = str(path)
        return [item for item in self.reads if item[0] == target or item[0].endswith(path.name)]

    def _record(self, file: object, mode: str) -> None:
        # 写 / 追加句柄不算「读」（测试自己造文件时也会走 open）
        if any(flag in mode for flag in ("w", "a", "x", "+")):
            return
        self.reads.append((str(file), mode))


@pytest.fixture
def probe(monkeypatch):
    p = _ReadProbe()

    real_builtin_open = builtins.open
    real_io_open = io.open
    real_path_open = pathlib.Path.open
    real_read_text = pathlib.Path.read_text
    real_read_bytes = pathlib.Path.read_bytes
    real_os_stat = os.stat

    def fake_open(file, mode="r", *args, **kwargs):
        p._record(file, f"open:{mode}")
        return real_builtin_open(file, mode, *args, **kwargs)

    def fake_io_open(file, mode="r", *args, **kwargs):
        p._record(file, f"io.open:{mode}")
        return real_io_open(file, mode, *args, **kwargs)

    def fake_path_open(self, mode="r", *args, **kwargs):
        p._record(self, f"Path.open:{mode}")
        return real_path_open(self, mode, *args, **kwargs)

    def fake_read_text(self, *args, **kwargs):
        p._record(self, "read_text")
        return real_read_text(self, *args, **kwargs)

    def fake_read_bytes(self, *args, **kwargs):
        p._record(self, "read_bytes")
        return real_read_bytes(self, *args, **kwargs)

    def fake_os_stat(path, *args, **kwargs):
        p.stats.append(str(path))
        return real_os_stat(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    monkeypatch.setattr(io, "open", fake_io_open)
    monkeypatch.setattr(pathlib.Path, "open", fake_path_open)
    monkeypatch.setattr(pathlib.Path, "read_text", fake_read_text)
    monkeypatch.setattr(pathlib.Path, "read_bytes", fake_read_bytes)
    monkeypatch.setattr(os, "stat", fake_os_stat)
    return p


def test_tier3_oversized_file_is_never_read(_isolated_workspace, probe) -> None:
    """⭐ 本卡核心：> 5 MB ⇒ **一次都不读**（``open`` / ``read_text`` / ``read_bytes`` 零命中），
    且**先** ``stat``（元数据定层）——「不整读」是行为事实，不只是文案."""
    ws = _isolated_workspace
    path = _make_file(ws, "huge.db", HUGE_BYTES)
    assert path.stat().st_size > RF.DEFAULT_READ_LIMITS.range_max_bytes

    out = _run(RF._handler("huge.db"))

    assert probe.reads_for(path) == [], f"对超大文件发生了读取：{probe.reads_for(path)}"
    assert any(str(path) in s or s.endswith("huge.db") for s in probe.stats), (
        "应当只用 stat 取元数据（stat-first）"
    )
    assert "拒绝整读" in out


def test_tier3_four_guidance_kinds(probe, _isolated_workspace) -> None:
    """⭐ 四类引导各自成立，且**每一类**都含「为什么 + 该怎么做」."""
    ws = _isolated_workspace
    cases = {
        # 后缀 · 期望命中的引导关键词（「该怎么做」必须是**可执行**的）
        "huge.db": ("SQLite 数据库", "db_query", "查询", ".tables", "738 MB"),
        "huge.sqlite": ("SQLite 数据库", "db_query", "查询"),
        "huge.jsonl": ("逐行数据", "按行", "过滤", "grep", "head", "tail", "sed -n"),
        "huge.csv": ("逐行数据", "按行", "grep"),
        "huge.log": ("逐行数据", "按行", "grep"),
        "huge.pack": ("二进制", "不读", "元数据", "file", "sha256sum"),
        "huge.bin": ("二进制", "不读", "元数据"),
        "huge.py": ("不像正常代码文件", "拆分", "100–500 行", "4–25 KB", "ESLint"),
        "huge.js": ("不像正常代码文件", "拆分"),
        "huge.unknown": ("类型未判定", "search_files", "head"),
    }
    for name, needles in cases.items():
        path = _make_file(ws, name, HUGE_BYTES)
        out = _run(RF._handler(name))
        assert "拒绝整读" in out, name
        assert "为什么 · Why" in out, name
        assert "该怎么办 · What to do" in out, name
        assert "元数据 · metadata" in out, name
        for needle in needles:
            assert needle in out, f"{name}: 引导缺少「{needle}」\n{out}"
        assert probe.reads_for(path) == [], f"{name}: 不该打开文件"


def test_tier3_db_guidance_points_to_query_not_read(_isolated_workspace) -> None:
    """⚠️ ``.db`` 引导必须指向**查询**，且**不得**给「按行区间读」这类建议
    （数据库是二进制页结构，按行读毫无意义）."""
    ws = _isolated_workspace
    _make_file(ws, "huge.db", HUGE_BYTES)
    out = _run(RF._handler("huge.db"))

    assert "db_query" in out and "sqlite3" in out
    assert "不要读整库" in out
    assert "按行区间" not in out and "head -n" not in out and "sed -n" not in out
    # 元数据三要素（不读也能给出「这是什么」）
    assert "6.0 MB" in out and ".db" in out and "修改时间" in out


def test_tier3_db_guidance_uses_bare_name_for_data_dir_db(_isolated_workspace) -> None:
    """数据目录下的白名单库 ⇒ 只给 ``db_query(db="<裸名>")``，不再教 sqlite3 直连保护目录.

    #282 defect 1：旧文案给的是 ``db_query(db="<绝对路径>")``（必被拒）＋
    ``terminal: sqlite3 "<路径>"``（数据目录是保护目录 ⇒ P0 审批卡）。
    """
    home = Path(os.environ["SHEPHERD_HOME"])
    data = home / "data"
    data.mkdir(parents=True, exist_ok=True)
    db = _make_file(data, "audit.db", HUGE_BYTES)

    out = _run(RF._handler(str(db)))

    assert 'db_query(db="audit"' in out
    assert f'db_query(db="{db}"' not in out and "db_query(db=" + str(db) not in out
    assert "sqlite3" not in out                    # 保护目录：不再出现 sqlite3 建议
    assert "拒绝整读" in out and "为什么 · Why" in out
    assert "只吃白名单裸名" in out                  # 口径写明：裸名，不是路径


def test_tier3_db_guidance_no_terminal_sqlite_for_protected_non_whitelisted(
    _isolated_workspace,
) -> None:
    """数据目录里但不在白名单的库（notify.db 等）⇒ 说明边界，**不教直连保护目录**."""
    home = Path(os.environ["SHEPHERD_HOME"])
    data = home / "data"
    data.mkdir(parents=True, exist_ok=True)
    db = _make_file(data, "notify.db", HUGE_BYTES)

    out = _run(RF._handler(str(db)))

    assert "不在 db_query 白名单" in out
    assert "sqlite3" not in out
    assert 'db_query(db="notify"' not in out and 'db_query(db="<' not in out


def test_tier3_db_guidance_never_passes_a_path_to_db_query(_isolated_workspace) -> None:
    """不在数据目录的 .db（项目自己的库）⇒ 才提示 sqlite3 只读查看；db_query 仍是裸名口径."""
    ws = _isolated_workspace
    path = _make_file(ws, "flow.db", HUGE_BYTES)      # 名字像白名单库，但不在数据目录

    out = _run(RF._handler("flow.db"))

    assert f'db_query(db="{path}"' not in out
    assert 'db_query(db="flow.db"' not in out        # 旧文案的路径形态
    assert 'db_query(db="<裸名>"' in out
    assert "sqlite3" in out and ".tables" in out     # 不受保护 ⇒ 可给只读查看写法


def test_tier3_binary_returns_metadata_only(_isolated_workspace) -> None:
    """二进制 / 镜像 / pack ⇒ **不读**，只回元数据（大小 / 类型 / 修改时间）."""
    ws = _isolated_workspace
    path = _make_file(ws, "pack-abc.pack", HUGE_BYTES)
    out = _run(RF._handler("pack-abc.pack"))

    assert "不读" in out
    assert ".pack" in out and "修改时间" in out
    assert f"{path.stat().st_size:,} 字节" in out


def test_tier3_threshold_comes_from_config(monkeypatch, tmp_path, _isolated_workspace) -> None:
    """⭐ 上界**不写死**：把共享配置的 ``range_max_bytes`` 调小 ⇒ 行为随之改变（§12.1）."""
    home = Path(os.environ["SHEPHERD_HOME"])
    _write_shared_yaml(
        home,
        "tools:\n  file_read:\n    direct_max_bytes: 512\n"
        "    range_max_bytes: 4096\n",
    )
    ws = _isolated_workspace
    small = ws / "tiny.txt"
    small.write_text("a\n" * 100, encoding="utf-8")       # 200 B ⇒ < 512 ⇒ 直读
    assert _run(RF._handler("tiny.txt")) == "a\n" * 100

    mid = _make_file(ws, "mid.txt", 3000)                  # 3000 B ⇒ 区间读
    assert "区间读 · range read" in _run(RF._handler("mid.txt"))

    over = _make_file(ws, "over.txt", 5000)                # 5000 B > 4096 ⇒ 拒绝整读
    out = _run(RF._handler("over.txt"))
    assert "拒绝整读" in out and "4.0 KB" in out

    # 生效值确实来自配置（而不是代码里的 5 MB）
    assert RF._read_limits().range_max_bytes == 4096


def test_invalid_config_value_is_not_silently_swapped(_isolated_workspace) -> None:
    """**非法值报错，不静默换数**（否则用户写错数字却毫无察觉）."""
    home = Path(os.environ["SHEPHERD_HOME"])
    _write_shared_yaml(home, "tools:\n  file_read:\n    direct_max_bytes: 0\n")
    with pytest.raises(ValueError, match="direct_max_bytes"):
        RF._read_limits()

    _write_shared_yaml(home, "tools:\n  file_read:\n    range_max_bytes: 100\n")
    with pytest.raises(ValueError, match="direct_max_bytes"):
        RF._read_limits()


# ── ④ 结构级 / AST 断言：不存在「整读 > range_max_bytes」的路径 ───────

def _tree() -> ast.Module:
    return ast.parse(MODULE_PATH.read_text(encoding="utf-8"))


_READ_CALL_NAMES = {"open", "read_text", "read_bytes", "readlines", "readline", "read"}


def _functions(tree: ast.Module) -> dict[str, ast.AST]:
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _read_call_sites(node: ast.AST) -> list[tuple[str, int]]:
    """返回 ``(调用名, 行号)`` —— 会被判为「读取文件内容」的调用点."""
    sites: list[tuple[str, int]] = []
    for sub in ast.walk(node):
        if not isinstance(sub, ast.Call):
            continue
        func = sub.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name in _READ_CALL_NAMES:
            sites.append((name, sub.lineno))
    return sites


def test_ast_read_call_sites_are_confined_to_the_two_tier_functions() -> None:
    """⭐ AST：模块内**所有**读取调用点只出现在 ``_read_direct`` / ``_read_range`` 内
    ⇒ 没有任何「顺手的第三处读取」可以绕过分层."""
    tree = _tree()
    allowed = {"_read_direct": {"read_text"}, "_read_range": {"open"}}
    found: dict[str, set[str]] = {}
    for name, node in _functions(tree).items():
        sites = {call for call, _ in _read_call_sites(node)}
        if sites:
            found[name] = sites
    assert set(found) <= set(allowed), f"分层函数之外出现读取调用：{found}"
    assert found == {k: v for k, v in allowed.items() if v}, found
    # 行号（供交付说明引用）
    lines = {name: sorted({ln for _, ln in _read_call_sites(node)})
             for name, node in _functions(tree).items() if name in found}
    assert all(lines.values()), lines


def test_ast_refusal_path_has_zero_read_calls() -> None:
    """⭐ AST：第 3 层（拒绝 + 引导 + 定层）**零读取调用** ⇒ 结构上不可能整读."""
    tree = _tree()
    funcs = _functions(tree)
    for name in ("_refuse_oversized", "_next_steps", "_guidance_kind", "_read_limits"):
        assert name in funcs, f"缺少 {name}"
        assert _read_call_sites(funcs[name]) == [], f"{name} 不该出现读取调用"


def test_ast_handler_stats_and_classifies_before_any_read() -> None:
    """⭐ AST 顺序断言：``_handler`` 里 **stat / 定层 / 拒绝** 的行号
    **早于**任何 ``_read_direct`` / ``_read_range`` 调用 ——
    「先看多大，再决定读不读」是代码顺序上的事实."""
    handler = _functions(_tree())["_handler"]
    stat_line = [n.lineno for n in ast.walk(handler)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "stat"]
    tier_line = [n.lineno for n in ast.walk(handler)
                 if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "tier"]
    refuse_line = [n.lineno for n in ast.walk(handler)
                   if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "_refuse_oversized"]
    read_line = [n.lineno for n in ast.walk(handler)
                 if isinstance(n, ast.Call)
                 and getattr(n.func, "id", "") in {"_read_direct", "_read_range"}]

    assert stat_line and tier_line and refuse_line and read_line
    assert max(stat_line) < min(read_line), "stat 必须在任何读取之前"
    assert max(tier_line) < min(read_line), "定层必须在任何读取之前"
    assert max(refuse_line) < min(read_line), "拒绝分支必须在读取调用之前"

    # 定层判据本身引用**配置值** range_max_bytes（不是硬编码数字）
    tier_fn = _functions(_tree())["tier"]
    compares = [
        node for node in ast.walk(tier_fn)
        if isinstance(node, ast.Compare) and any(isinstance(op, ast.Gt) for op in node.ops)
    ]
    assert compares, "tier() 必须用 > 比较"
    assert any(
        isinstance(comp, ast.Attribute) and comp.attr == "range_max_bytes"
        for cmp_node in compares
        for comp in ast.walk(cmp_node)
        if isinstance(comp, ast.Attribute)
    ), "tier() 必须拿 range_max_bytes 做比较"


def test_ast_no_full_read_api_and_streaming_loop() -> None:
    """⭐ AST：不存在全文读取 API（``.read()`` / ``read_bytes`` / ``readlines``），
    且区间读是**按行 for 循环**（流式）——内存不随文件大小增长."""
    tree = _tree()
    source = MODULE_PATH.read_text(encoding="utf-8")
    assert ".read()" not in source and "read_bytes(" not in source and "readlines(" not in source

    range_fn = _functions(tree)["_read_range"]
    assert any(isinstance(node, ast.For) for node in ast.walk(range_fn)), "区间读必须是流式 for 循环"
    withs = [node for node in ast.walk(range_fn) if isinstance(node, ast.With)]
    assert withs, "区间读必须用 with 打开（不留句柄）"


def test_ast_bounds_are_not_hardcoded() -> None:
    """⭐ 上界**不写死**：模块源码里没有 100 KB / 5 MB / 100,000 这些字面量，
    而 ``DEFAULT_READ_LIMITS`` 派生自 ``config_loader.DEFAULT_CONFIG``（单一真源）."""
    source = MODULE_PATH.read_text(encoding="utf-8")
    for literal in ("102400", "100000", "5242880", "5_242_880", "100_000", "102_400"):
        assert literal not in source, f"上界字面量 {literal} 不该出现在工具代码里"

    cfg = _config_loader.DEFAULT_CONFIG["tools"]["file_read"]
    assert RF.DEFAULT_READ_LIMITS.direct_max_bytes == cfg["direct_max_bytes"]
    assert RF.DEFAULT_READ_LIMITS.range_max_bytes == cfg["range_max_bytes"]
    # 与设计文档对齐：100 KB / 100,000 字符 / 5 MB
    assert RF.DEFAULT_READ_LIMITS.direct_max_bytes == 100 * 1024
    assert RF.DEFAULT_READ_LIMITS.direct_max_chars == 100_000
    assert RF.DEFAULT_READ_LIMITS.range_max_bytes == 5 * 1024 * 1024


def test_tool_schema_exposes_offset_and_limit() -> None:
    """工具 schema 暴露分页参数（模型必须知道「可以翻页」）."""
    props = RF.read_file["input_schema"]["properties"]
    assert {"path", "offset", "limit"} <= set(props)
    assert "5 MB" in RF.read_file["description"]


# ── ⑤ 跨版本差分 A/B：小文件读取与 baseline 逐字一致 ─────────────────

def _load_baseline_module() -> types.ModuleType | None:
    """从 git 取 baseline（改动前）的 ``read_file.py`` 并**在包上下文里**执行.

    相对导入 ``from ..flow import project_context`` 依赖 ``__package__``，因此给模块对象
    显式设 ``__package__ = "shepherd.tools"``（否则 exec 会 ImportError）。
    """
    proc = subprocess.run(
        ["git", "show", f"{BASELINE_COMMIT}:src/shepherd/tools/read_file.py"],
        cwd=str(REPO), capture_output=True, text=True,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    module = types.ModuleType("_baseline_read_file")
    module.__package__ = "shepherd.tools"
    module.__file__ = str(MODULE_PATH)
    exec(compile(proc.stdout, "<baseline read_file.py>", "exec"), module.__dict__)
    return module


def test_differential_small_files_against_baseline(_isolated_workspace, monkeypatch) -> None:
    """⭐ 正向对照（差分 A/B）：**锚点之内**的正常文件与错误路径，
    改动前 vs 改动后**逐字符相同**（``diff`` 为空）———— 证明第 1 层没有回归.

    ⚠️ 唯一**有意**的差异在「锚点之外」那一支（§十三 不再硬拒、§13.2 改叫「范围未限定」）
    —— 本用例把它**显式列出来单独断言**（声明式差异，不是被放过的回归）。
    """
    baseline = _load_baseline_module()
    if baseline is None:
        pytest.skip(f"git 不可用或缺少基线 commit {BASELINE_COMMIT}")

    # ── 历史 API 垫片（**只在本用例内**，用完即还原）─────────────────────
    # 基线 ``read_file.py``（``dc841de``）用 ``Resolution.allowed_in`` 当硬拒闸门；
    # §13.2 已把这个**边界判据整个删掉**（未绑定 ⇒ 无边界）。
    # 差分测试要跑的正是**历史代码**，所以在测试内部把那个旧判据临时还给它。
    # 🔴 产品代码里**没有**这条判据了 —— 这里只是「让历史代码能跑」的翻译层。
    if not hasattr(pctx.Resolution, "allowed_in"):

        def _legacy_allowed_in(self, workspace_root):
            """历史判据（``dc841de`` 的语义）：无 Project ⇒ 裸 ``startswith`` 判工作区。"""
            if self.context is not None:
                return True
            root = str(Path(workspace_root).resolve())
            return all(t.startswith(root) for t in self.targets)

        monkeypatch.setattr(
            pctx.Resolution, "allowed_in", _legacy_allowed_in, raising=False
        )

    ws = _isolated_workspace
    (ws / "sub").mkdir()
    (ws / "plain.txt").write_text("hello needle\n", encoding="utf-8")
    (ws / "no_nl.txt").write_text("no newline", encoding="utf-8")
    (ws / "unicode.md").write_text("标题 🐑\n正文\n", encoding="utf-8")
    (ws / "empty.txt").write_text("", encoding="utf-8")
    (ws / "crlf.txt").write_bytes(b"a\r\nb\r\n")

    # 锚点内（含错误路径）：必须逐字符一致 —— ``/etc/hostname`` 已移出本清单（§十三 显式改）
    cases = [
        "plain.txt", "no_nl.txt", "unicode.md", "empty.txt", "crlf.txt",
        "missing.txt", "sub", "", "sub/../plain.txt",
    ]
    diffs = []
    for case in cases:
        old = _run(baseline._handler(case))
        new = _run(RF._handler(case))
        if old != new:
            diffs.append((case, old, new))
    assert diffs == [], f"锚点内出现回归（逐字不一致）：{diffs}"
    assert len(cases) == 9

    # ── §13.2 声明式差异：锚点之外 ⇒ 硬拒 → 允许 + 提示「范围未限定」 ──
    old = _run(baseline._handler("/etc/hostname"))
    new = _run(RF._handler("/etc/hostname"))
    assert old == "Error: path escapes workspace: /etc/hostname"      # 改动前：硬拒
    assert new != old                                                 # 改动后：照常读到
    assert new.startswith(Path("/etc/hostname").read_text(encoding="utf-8").strip())
    assert "未绑定项目 ⇒ 范围未限定" in new                             # 不是「越界」，是「未限定」
    assert "超出项目路径范围" not in new
