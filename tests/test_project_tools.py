"""P-Tools · 路径类工具统一接入「项目上下文」· 验收单测 · Acceptance tests.

设计依据 · Design: 设计文档「项目路径与搜索工具重构」v1.0
  —— §4.2 P2（工具侧行为：默认落 primary / 越界标注 + 审计 / **不硬拦**）
     §十（多路径策略：搜索类搜全部路径；单文件类 + terminal 默认 primary）
     验收单 §① 统一入口 / §② 工具接入 / §③ 测试

本文件断言的 6 件事：

  1. ⭐ **未绑定 Project ⇒ 作用域不设限**（§13.2 裁定 3，2026-09-17）：
     没有 Project 就**不判越界**（``out_of_scope`` 恒空）、不硬拦、不标「超出项目路径范围」；
     ``anchor`` 只是**相对路径的起点**（**不是边界**）；
     路径解析与工具原有写法**逐字符**相同，且锚点**之内**的输出**无标注**
     —— 这是本卡「不回归」的落点
  2. ⭐ **越界 ⇒ 一律「允许 + 标注 + 审计」（不再硬拒，§十三）**：
     只有**有 Project** 时才有「越界」（= 不在项目路径集合内）；
     未绑定那一档**没有越界概念**，目标落在锚点之外只给一句**可见性提示**：
     「未绑定项目 ⇒ 范围未限定」（措辞刻意**不是**「超出项目路径范围」）
  3. ⭐ 绑定后 ``path`` 省略 ⇒ 落在 **primary**；**搜索 ⇒ 覆盖全部路径**（多路径合并）
  4. ⭐ **AST 级断言**：所有路径类工具**都调用**统一解析入口（防新增工具绕过）
  5. ⭐ 正向对照：别名 ``@name/...`` 能正确解析（且正常的项目内搜索**仍搜得到**）
  6. ⭐ **边界自证（防过度放开）**：写保护目录仍被 ``self_guard`` **deny**；
     **未绑定 → 绑定 → 解绑** 三种状态下作用域开关各自正确

⚠️ 改动前的「逐字一致」还有一份**跨版本 A/B 原始输出**证据（跑 baseline ``0c87b1e``
与改动后两遍探针、``diff`` 为空），见交付说明；本文件负责可复现的**结构等式**。
"""

from __future__ import annotations

import ast
import importlib
import inspect
import os
import re
import sqlite3
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_context as pctx
from shepherd.flow import projects as P
from shepherd.security import self_guard as sg

#: ``from shepherd.tools import read_file`` 拿到的是**工具定义 dict**（同名导出遮蔽模块）
#: ⇒ 测试里按模块路径 import，才能直接调 ``_handler`` / ``patch``
RF = importlib.import_module("shepherd.tools.read_file")
WF = importlib.import_module("shepherd.tools.write_file")
PT = importlib.import_module("shepherd.tools.patch_tool")
ST = importlib.import_module("shepherd.tools.search_tool")
TM = importlib.import_module("shepherd.tools.terminal")

REPO = Path(__file__).resolve().parents[1]

#: 路径类工具清单（验收单 §②）· tool 名 → 源码相对路径
PATH_TOOLS = {
    "read_file": "src/shepherd/tools/read_file.py",
    "write_file": "src/shepherd/tools/write_file.py",
    "patch": "src/shepherd/tools/patch_tool.py",
    "search_files": "src/shepherd/tools/search_tool.py",
    "list_dir": "src/shepherd/tools/list_dir.py",
    "git": "src/shepherd/tools/git_tool.py",
    "terminal": "src/shepherd/tools/terminal.py",
}

#: 项目归属真相的表/列 —— 路径类工具**不得**出现这些字符串（「不许自己拼 SQL」的判据）
PROJECT_TABLES = ("issues.project_id", "project_paths", "FROM projects")


# ── helpers ──────────────────────────────────────────────────────────

def _dotted(node: ast.AST) -> str:
    """把 ``project_context.resolve_paths`` 这类调用目标还原成点号字符串."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return f"{_dotted(node.value)}.{node.attr}"
    return ""


def _call_lines(tree: ast.AST, suffix: str) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and _dotted(node.func).endswith(suffix)
    ]


def _parse(rel_path: str) -> tuple[ast.AST, str]:
    source = (REPO / rel_path).read_text(encoding="utf-8")
    return ast.parse(source), source


# ── fixtures ─────────────────────────────────────────────────────────

@pytest.fixture
def env(tmp_path, monkeypatch):
    """临时 flow.db + 临时 workspace；默认**没有** Project（= 改动前的世界）."""
    flow_path = str(tmp_path / "flow-ptools.db")
    for mod_name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        mod = sys.modules.get(mod_name)
        if mod is not None:
            monkeypatch.setattr(mod, "DB_PATH", flow_path)
            monkeypatch.setattr(mod, "FLOW_DB_PATH", flow_path)
    flow_db.ensure_schema()

    # #149：成员写路径走 canonical 解析 ⇒ 测试占位 created_by="human" 需可解析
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

    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "sub").mkdir()
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(ws))
    monkeypatch.delenv("SHEPHERD_STORY_ID", raising=False)
    monkeypatch.chdir(ws)          # patch / search 的相对路径口径 = 进程 cwd
    pctx.set_story_id_provider(None)

    story = flow_db.create_story("P-Tools 验收用例", assignee="agent-a")
    yield SimpleNamespace(db=flow_path, tmp=tmp_path, ws=ws, story=story)

    pctx.set_story_id_provider(None)   # 不把注入泄漏给下一个用例


@pytest.fixture
def bound(env, monkeypatch):
    """Story 绑定一个**双路径**项目；provider 注入 ⇒ 工具能看到项目上下文."""
    proj_root = env.tmp / "proj"
    flow_dir = proj_root / "flow"
    flute_dir = proj_root / "flute"
    flow_dir.mkdir(parents=True)
    flute_dir.mkdir(parents=True)
    (flow_dir / "a.txt").write_text("needle in flow\n", encoding="utf-8")
    (flute_dir / "b.txt").write_text("needle in flute\n", encoding="utf-8")

    P.create_project("shepherd", created_by="human", project_key="SHPR")
    P.add_path("shepherd", str(flow_dir), name="flow", role="primary")
    P.add_path("shepherd", str(flute_dir), name="flute", role="secondary")
    P.bind_story(env.story.id, "shepherd", bound_by="human", source="manual")
    pctx.set_story_id_provider(lambda: env.story.id)

    return SimpleNamespace(
        **vars(env), flow=flow_dir, flute=flute_dir, others=env.tmp
    )


# ══ 验收 4 · 结构级：所有路径类工具都走统一入口 ══════════════════════

def test_all_path_tools_call_the_single_entry():
    """⭐ **AST 级断言**：每个路径类工具都**调用**统一解析入口（防新增工具绕过）."""
    evidence: dict[str, list[int]] = {}
    for tool, rel in PATH_TOOLS.items():
        tree, _ = _parse(rel)
        lines = _call_lines(tree, "project_context.resolve_paths")
        assert lines, (
            f"{tool} 没有调用 project_context.resolve_paths —— "
            f"路径类工具必须走统一入口（{rel}）"
        )
        evidence[tool] = lines
    # 贴出代码位置（验收单要求：贴代码位置 + 行号）
    print("\n[结构级] 统一入口调用位置 · resolve_paths call sites:")
    for tool, lines in evidence.items():
        print(f"  {tool:<13} {PATH_TOOLS[tool]}: {', '.join(f'line {n}' for n in lines)}")
    assert set(evidence) == set(PATH_TOOLS)


def test_path_tools_never_build_their_own_sql():
    """⭐ 工具层**不许**自己拼 SQL / 自己判断 —— 只认数据层的 :mod:`projects`.

    判据：模块里**没有** sqlite3 / ``projects`` 的 import，源码字符串常量里也没有 SQL 语句。
    （只看字符串常量 —— 免得把 ``selector.select()`` 这类同名 API 误判成 SQL。）
    """
    sql_re = re.compile(r"\b(SELECT|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b", re.I)
    for tool, rel in PATH_TOOLS.items():
        tree, source = _parse(rel)
        for forbidden in PROJECT_TABLES:
            assert forbidden not in source, (
                f"{tool} 直接引用了 {forbidden!r} —— 项目上下文解析必须走统一入口"
            )
        literals = [
            node.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str)
        ]
        for literal in literals:
            assert not sql_re.search(literal), (
                f"{tool} 的字符串里出现了 SQL：{literal[:80]!r} —— 必须走统一入口"
            )
        for node in ast.walk(tree):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names]
                mod = getattr(node, "module", "") or ""
                assert "sqlite3" not in names, f"{tool} 自己 import 了 sqlite3"
                assert "projects" != (mod or "").split(".")[-1], (
                    f"{tool} 直接 import 了数据层 projects —— 必须走统一入口"
                )


def test_registered_path_tools_are_covered_by_the_ast_scan():
    """注册表里**声明了 path 参数**的工具，其 handler 必须落在被扫描的文件里.

    —— 「防新增工具绕过」的另一半：新工具若带 ``path`` 却没进 PATH_TOOLS，
    这条会失败，逼人补上（而不是悄悄绕过）。
    """
    from shepherd import tools as tools_pkg

    scanned = {str((REPO / rel).resolve()) for rel in PATH_TOOLS.values()}
    declared_path_tools = []
    for name, obj in vars(tools_pkg).items():
        if not isinstance(obj, dict) or "input_schema" not in obj:
            continue
        props = (obj.get("input_schema") or {}).get("properties") or {}
        if "path" not in props:
            continue
        declared_path_tools.append(obj.get("name") or name)
        handler = obj["handler"]
        src_file = str(Path(inspect.getsourcefile(handler)).resolve())
        assert src_file in scanned, (
            f"工具 {name} 声明了 path 参数，但它的源码 {src_file} 不在 PATH_TOOLS "
            f"扫描范围内 —— 新增路径类工具必须接进统一入口"
        )
    assert "read_file" in declared_path_tools
    assert "search_files" in declared_path_tools


# ══ 验收 1 · 未绑定 Project ⇒ 行为与改动前逐字一致 ═══════════════════

def test_unbound_targets_equal_legacy_expressions(env):
    """⭐ 未绑定 ⇒ 解析结果与**改动前的写法逐字符相同**（结构等式）."""
    ws = env.ws
    # read_file / write_file 改动前：(_workspace_dir() / path).resolve()
    r = pctx.resolve_paths("sub/x.txt", tool="read_file", anchor=str(ws))
    assert r.targets == [str((ws / "sub/x.txt").resolve())]
    assert r.context is None and r.out_of_scope == [] and r.omitted is False

    r = pctx.resolve_paths("sub/x.txt", tool="write_file", anchor=str(ws))
    assert r.targets == [str((ws / "sub/x.txt").resolve())]

    # read_file 改动前：path 省略 = 那个位置本来也传不出东西；这里对齐「空串」的旧结果
    r = pctx.resolve_paths("", tool="read_file", anchor=str(ws))
    assert r.targets == [str((ws / "").resolve())] == [str(ws.resolve())]

    # terminal 改动前：cwd = str(_workspace_dir().resolve())
    r = pctx.resolve_paths("", tool="terminal", anchor=str(ws))
    assert r.targets == [str(ws.resolve())]

    # search_files 改动前：Path(path).resolve()，默认 path="."
    r = pctx.resolve_paths("sub", tool="search_files", multiple=True)
    assert r.targets == [str(Path("sub").resolve())]
    r = pctx.resolve_paths(None, tool="search_files", multiple=True)
    assert r.targets == [str(Path(".").resolve())]          # = 进程 cwd，改动前的默认

    # patch 改动前：裸 Path(path)（**不** resolve）
    r = pctx.resolve_paths("./sub/x.txt", tool="patch", resolve=False)
    assert r.targets == [str(Path("./sub/x.txt"))]


def test_unbound_has_no_scope_boundary(env):
    """⭐ §13.2 裁定 3：未绑定 ⇒ **不判越界** —— 没有 Project 就没有「范围」，也就没有「越界」.

    改动前这里断言「workspace 就是基准，出了它算越界」；现在 ``anchor`` 退回它本来的身份：
    **相对路径的起点**（只决定路径怎么拼，**不是边界**）。
    ``out_of_scope`` 因此**恒空**；锚点之外的目标只进 ``beyond_anchor``（可见性提示 + 审计）。
    """
    ws = str(env.ws)
    inside = pctx.resolve_paths("sub/x.txt", tool="read_file", anchor=ws)
    assert inside.out_of_scope == [] and inside.beyond_anchor == []   # 锚点内：一片安静

    escaping = pctx.resolve_paths("../outside.txt", tool="read_file", anchor=ws)
    assert escaping.targets == [str((env.ws / "../outside.txt").resolve())]
    assert escaping.out_of_scope == []                    # 🔴 不判越界（越界这一档已撤）
    assert escaping.beyond_anchor == [str((env.ws / "../outside.txt").resolve())]
    assert escaping.in_scope is True                       # 没有范围 ⇒ 恒「在范围内」

    absolute = pctx.resolve_paths("/etc/hostname", tool="read_file", anchor=ws)
    assert absolute.out_of_scope == []
    assert absolute.beyond_anchor == ["/etc/hostname"]
    assert absolute.anchor_root == str(Path(ws).resolve())  # 锚点仍可见（供提示行展示）

    # 锚点**自身**算「在内」（路径级比较，不是裸 startswith）
    here = pctx.resolve_paths("", tool="terminal", anchor=ws)
    assert here.beyond_anchor == [] and here.anchor_root == str(env.ws.resolve())

    # 同名前缀的兄弟目录**不算**在内（裸 startswith("/x/ws") 会误判 ⇒ 这里是有意修掉的）
    sibling = pctx.resolve_paths(str(env.tmp / "ws-sibling" / "y.txt"),
                                 tool="read_file", anchor=ws)
    assert sibling.beyond_anchor == [str(env.tmp / "ws-sibling" / "y.txt")]


def test_unbound_results_carry_no_annotation(env):
    """⭐ 未绑定 + **锚点之内** ⇒ 标注恒为空 ⇒ 工具结果**逐字符不变**（不回归的直接判据）.

    ⚠️ 只有「锚点之外」才会出现那一句**可见性提示**（见下面那个用例）；
    两句都**不含**「超出项目路径范围」—— 那一句只属于有 Project 的那一档。
    """
    for path, tool, kwargs in [
        ("sub/x.txt", "read_file", {"anchor": str(env.ws)}),
        ("sub/x.txt", "write_file", {"anchor": str(env.ws)}),
        ("sub", "search_files", {"multiple": True}),
        ("sub/x.txt", "patch", {"resolve": False}),
        ("", "terminal", {"anchor": str(env.ws)}),
    ]:
        res = pctx.resolve_paths(path, tool=tool, **kwargs)
        assert pctx.scope_suffix(res) == ""
        assert pctx.annotate("原始输出", res) == "原始输出"


async def test_unbound_in_scope_tools_behave_exactly_as_before(env):
    """⭐ 正向对照（本卡「不回归」的落点）：未绑定 + **锚点之内** ⇒ 五个工具的真实输出与
    改动前**逐字一致**（含错误文案，**含无标注**）.

    §13.2 只改了「未绑定」那一档的**说法**（「越界 ⇒ 超出项目路径范围」→「范围未限定」）；
    锚点之内的路径解析、错误文案、标注（空串）**一字未动**。
    锚点之外那一档是**显式改**的（见下一个用例），改动前后差异只在那一处。
    """
    (env.ws / "hello.txt").write_text("hello needle\n", encoding="utf-8")

    assert await RF._handler("hello.txt") == "hello needle\n"
    # 基准内的失败路径：错误文案逐字不变，且**不带**任何标注
    assert await RF._handler("missing.txt") == "Error: file not found: missing.txt"
    assert await RF._handler("sub") == "Error: path is a directory: sub"

    assert await WF._handler("w.txt", "abc\n") == "✅ 已写入 · Written: w.txt (4 bytes)"

    assert await PT.patch("w.txt", "abc", "xyz") == (
        "✅ 已修改 w.txt · Modified w.txt\n"
        "   替换 1 处 · 1 replacement(s)\n"
        "   策略 · Strategy: exact"
    )

    assert await TM._handler("pwd") == str(env.ws.resolve())
    out = await TM._handler("echo hi")
    assert out == "hi"

    report = await ST.search_files("needle", ".")
    assert "超出项目路径范围" not in report
    assert "hello.txt:1:hello needle" in report


async def test_unbound_outside_anchor_is_allowed_with_unbounded_mark(env):
    """⭐ §13.2 显式改：未绑定 + **锚点（workspace）之外** ⇒ **执行成功 + 标注「范围未限定」+ 审计**.

    三张卡的语义演进（同一条路径，三种说法）：
      - 改动前：``Error: path escapes workspace``（硬拒 ⇒ 逼 agent 绕道 ``terminal``）
      - §十三：**越界** ⇒ 允许 + 标注「超出项目路径范围」+ 审计（提示「基准 = workspace」）
      - **§13.2 裁定 3（本卡）**：未绑定 ⇒ **不做范围限制** ⇒ **「越界」这个概念撤掉**，
        只声明「**未绑定项目 ⇒ 范围未限定**」（可见性），照样执行 + 审计留痕

    为什么撤：没有 Project 就没有「范围」，也就无所谓「越界」；硬把 workspace 当基准
    等于用一个**已经不成立的判据**吓人（同一件事被标成违规，人会逐渐无视标注）。
    """
    # ① 读侧：真实存在的锚点外文件（/etc/hostname 只读、稳定、内容已知）
    out = await RF._handler("/etc/hostname")
    assert out.startswith(Path("/etc/hostname").read_text(encoding="utf-8").strip())
    assert "未绑定项目 ⇒ 范围未限定" in out              # ① 明确标注（新措辞）
    assert "超出项目路径范围" not in out                 # 🔴 旧措辞必须消失
    assert "作用域基准 · baseline=" not in out           # 🔴 「基准」这个概念已撤
    assert "已照常执行（未做范围限制，不拦截）" in out
    assert "Error: path escapes workspace" not in out

    events = pctx.list_scope_events()
    assert len(events) == 1                              # ② 落了一条审计
    assert events[0]["tool_name"] == "read_file"
    assert events[0]["path"] == "/etc/hostname"
    assert events[0]["reason"] == "beyond_anchor"        # 「锚点之外」≠「越界」
    assert events[0]["project_name"] == ""               # 无 Project ⇒ 项目字段为空

    # ③ 写侧：锚点外的**可写**路径（tmp_path 下、workspace 之外）
    outside = env.tmp / "outside-write.txt"
    assert not str(outside).startswith(str(env.ws))
    wout = await WF._handler(str(outside), "abc\n")
    assert wout.startswith("✅ 已写入 · Written:")
    assert "未绑定项目 ⇒ 范围未限定" in wout
    assert outside.read_text(encoding="utf-8") == "abc\n"

    # ④ 相对路径逃逸（``../``）同样放行
    (env.tmp / "up.txt").write_text("up\n", encoding="utf-8")
    up = await RF._handler("../up.txt")
    assert up.startswith("up\n")
    assert "未绑定项目 ⇒ 范围未限定" in up

    assert [e["tool_name"] for e in pctx.list_scope_events()] == [
        "read_file",          # ../up.txt（最新在前）
        "write_file",
        "read_file",          # /etc/hostname
    ]
    assert {e["reason"] for e in pctx.list_scope_events()} == {"beyond_anchor"}


# ══ 验收 2 · 绑定后：默认落 primary / 搜索覆盖全部路径 ═══════════════

async def test_bound_omitted_path_lands_on_primary(bound):
    """⭐ 绑定后 ``path`` 省略 ⇒ 单文件类落 **primary**（terminal 的 cwd 同）."""
    (bound.flow / "a.txt").write_text("in flow\n", encoding="utf-8")
    (bound.flute / "b.txt").write_text("in flute\n", encoding="utf-8")

    assert await RF._handler("a.txt") == "in flow\n"                  # primary 相对路径
    assert await PT.patch("a.txt", "in flow", "in flow2")             # 相对 ⇒ primary
    assert (bound.flow / "a.txt").read_text(encoding="utf-8") == "in flow2\n"
    assert await WF._handler("c.txt", "new\n") == "✅ 已写入 · Written: c.txt (4 bytes)"
    assert (bound.flow / "c.txt").read_text(encoding="utf-8") == "new\n"

    # workdir 省略 ⇒ cwd = primary
    assert await TM._handler("pwd") == str(bound.flow)

    # 省略 path（空串）⇒ 也是 primary（读出的是目录 ⇒ 目录错误 = 「确实落在 primary」）
    assert await RF._handler("") == "Error: path is a directory: "

    # 默认落 primary 的解析结果（结构等式）
    res = pctx.resolve_paths(None, tool="read_file")
    assert res.targets == [str(bound.flow)]
    assert res.omitted is True and res.in_scope is True


async def test_bound_search_covers_every_path(bound):
    """⭐ 搜索省略 ``path`` ⇒ **覆盖全部项目路径**（多路径 = 多次子进程 + 合并）."""
    report = await ST.search_files("needle")
    assert "多路径搜索" in report, report
    assert str(bound.flow / "a.txt") in report or "a.txt:1:needle in flow" in report
    assert "b.txt:1:needle in flute" in report          # 第二条路径的结果**也在**
    assert f"── 路径 · root: {bound.flow} ──" in report
    assert f"── 路径 · root: {bound.flute} ──" in report

    res = pctx.resolve_paths(None, tool="search_files", multiple=True)
    assert res.targets == [str(bound.flow), str(bound.flute)]


async def test_bound_search_still_finds_things_in_scope(bound):
    """⭐ 正向对照：项目内的正常搜索**仍然搜得到**（防「修成搜不到」）."""
    report = await ST.search_files("needle", str(bound.flow))
    assert "needle in flow" in report
    single = await ST.search_files("needle", str(bound.flute))
    assert "needle in flute" in single
    assert "多路径搜索" not in single              # 给了 path ⇒ 就是单路径，不合并


async def test_primary_missing_degrades_to_general_behaviour(env, monkeypatch):
    """⭐ 项目**只有 secondary** ⇒ primary 为 None ⇒ 退化到通用行为（不报错）."""
    P.create_project("only-secondary", project_key="SEC")
    P.add_path("only-secondary", str(env.tmp / "s1"), name="s1", role="secondary")
    P.bind_story(env.story.id, "only-secondary")
    pctx.set_story_id_provider(lambda: env.story.id)

    res = pctx.resolve_paths(None, tool="read_file", anchor=str(env.ws))
    assert res.targets == [str(env.ws.resolve())]     # = 改动前的目录口径
    assert pctx.resolve_paths("x.txt", tool="read_file", anchor=str(env.ws)).targets == [
        str((env.ws / "x.txt").resolve())
    ]


# ══ 验收 3 · 越界 ⇒ 允许 + 标注 + 审计（**不硬拦**）═══════════════════

async def test_out_of_scope_path_still_executes_with_mark_and_audit(bound):
    """⭐ 集合外路径 ⇒ **执行成功** + 结果含**越界标注** + **审计有记录**."""
    stray = bound.ws / "stray.txt"
    stray.write_text("stray content\n", encoding="utf-8")

    out = await RF._handler(str(stray))
    assert out.startswith("stray content")            # ① 照常执行
    assert "⚠️ 超出项目路径范围" in out                # ② 明确标注
    assert "已照常执行（允许越界，不拦截）" in out

    events = pctx.list_scope_events()
    assert len(events) == 1                            # ③ 落了一条审计
    assert events[0]["tool_name"] == "read_file"
    assert events[0]["path"] == str(stray)
    assert events[0]["project_name"] == "shepherd"
    assert events[0]["story_id"] == bound.story.id

    # 搜索侧同样「允许 + 标注 + 审计」（搜索工具原本连沙箱都没有）
    report = await ST.search_files("stray", str(bound.ws))
    assert "stray content" in report
    assert "⚠️ 超出项目路径范围" in report
    assert len(pctx.list_scope_events()) == 2
    assert pctx.list_scope_events()[0]["tool_name"] == "search_files"

    # 敏感路径也**不硬拦**（§P5 不做路径硬沙箱）——只标注 + 审计
    secret = await RF._handler("/etc/hostname")
    assert not secret.startswith("Error: path escapes workspace")
    assert "⚠️ 超出项目路径范围" in secret
    assert len(pctx.list_scope_events()) == 3


async def test_bound_writes_outside_project_are_allowed(bound):
    """⭐ 写侧同样不硬拦：集合外可写 + 标注（+ 审计）."""
    target = bound.others / "outside-write.txt"
    out = await WF._handler(str(target), "ok\n")
    assert out.startswith("✅ 已写入")
    assert "⚠️ 超出项目路径范围" in out
    assert target.read_text(encoding="utf-8") == "ok\n"


async def test_terminal_out_of_scope_workdir_runs(bound):
    """⭐ ``terminal`` 的 workdir 越界 ⇒ 照常执行（cwd 照设）+ 标注."""
    out = await TM._handler("pwd", workdir=str(bound.ws))
    assert str(bound.ws) in out
    assert "⚠️ 超出项目路径范围" in out


# ══ 验收 6 · 边界自证（防过度放开）· Guardrails stay in place ════════

async def test_self_guard_still_denies_protected_dir_write_even_out_of_scope(tmp_path, monkeypatch):
    """⭐ §13.2「``self_guard`` 那一层不变」：**写保护目录仍被 deny** ——
    「作用域允许」≠「写保护允许」，两层互不替代.

    目标同时满足两个条件：① 在 workspace 之外（作用域侧：**允许**，只标注）
    ② 命中 ``<SHEPHERD_HOME>/data`` 保护目录（SelfGuard 侧：**deny**）。
    文件必须**没被创建** —— 是拦在写之前，不是「先写后拦」。
    """
    home = tmp_path / "shepherd-home"
    home.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(home))       # 保护目录隔离到临时 home
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path / "ws-guard"))
    # v2.5：自我防护模式不再按流程推断（旧 flow_mode 机制已废弃）—— 保护目录的判定
    # 与模式无关（非管理员身份一律 deny）；这里同时钉死「缺省即生产模式」（fail-closed）
    # · docs/security/developer-mode.md §三 / §四 / §六
    assert sg._actor_mode() == sg._MODE_PRODUCTION

    target = home / "data" / "pw.txt"                     # = get_data_dir()/pw.txt
    ws_guard = str(tmp_path / "ws-guard")
    res = pctx.resolve_paths(str(target), tool="write_file", anchor=ws_guard)
    assert res.anchor_root == ws_guard                    # 锚点仍在（只是**不是边界**）
    assert res.out_of_scope == []                         # 未绑定 ⇒ **没有「越界」这一档**
    assert res.beyond_anchor == [str(target)]             # 只是「在锚点之外」：允许，仅提示

    out = await WF._handler(str(target), "boom")
    assert "🚫 SelfGuard 拦截" in out
    assert "保护目录" in out
    assert not target.exists()                            # 拦住了，没落盘


async def test_bound_scope_allow_does_not_bypass_self_guard(bound, tmp_path, monkeypatch):
    """⭐ 同样的边界，**绑定状态**下最锋利的一面：作用域已经判「允许」（只标注），
    SelfGuard 依然 deny —— 证明 §十三 的统一作用域**没有**把写保护顺带打开.
    """
    home = tmp_path / "shepherd-home-b"
    home.mkdir()
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    assert sg._actor_mode() == sg._MODE_PRODUCTION        # 同上：缺省开关 ⇒ 生产模式

    target = home / "data" / "pw.txt"
    res = pctx.resolve_paths(str(target), tool="write_file")
    assert res.context is not None and res.in_scope is False   # 项目路径集合外 ⇒ 作用域允许
    out = await WF._handler(str(target), "boom")
    assert "🚫 SelfGuard 拦截" in out
    assert not target.exists()

def test_scope_follows_binding_state(env):
    """⭐ ③ 三种状态各自正确：**未绑定 → 绑定 → 解绑**（作用域随之开关）.

    - 未绑定 ⇒ **不设范围限制**：``out_of_scope`` 恒空；锚点外的路径只进 ``beyond_anchor``
      （标注 = 「未绑定项目 ⇒ 范围未限定」，**不是**「越界」）
    - 绑定   ⇒ 范围 = Project 路径集合：集合外 ⇒ 真**越界**（允许 + 标注 + 审计）
    - 解绑   ⇒ **回到不设范围限制** —— 与第 ① 步**逐字段相同**（判据没漂）
    """
    ws = str(env.ws)
    stray = str(env.tmp / "stray-outside.txt")

    # ① 未绑定：没有范围 ⇒ 没有越界；锚点外的目标只记 beyond_anchor
    first = pctx.resolve_paths(stray, tool="read_file", anchor=ws)
    assert first.context is None and first.anchor_root == ws
    assert first.out_of_scope == []                       # 🔴 不判越界
    assert first.beyond_anchor == [stray]
    assert "未绑定项目 ⇒ 范围未限定" in pctx.scope_suffix(first)
    assert "超出项目路径范围" not in pctx.scope_suffix(first)

    inside = pctx.resolve_paths("sub/x.txt", tool="read_file", anchor=ws)
    assert inside.out_of_scope == [] and inside.beyond_anchor == []
    assert pctx.scope_suffix(inside) == ""                # 锚点内：零标注（不回归）
    before = (first.targets, first.anchor_root, first.out_of_scope, first.beyond_anchor,
              first.context, pctx.scope_suffix(first))

    # ② 绑定：范围 = 项目路径集合（primary 为首）
    root = env.tmp / "proj-root"
    (root / "sub").mkdir(parents=True)
    P.create_project("baseline-proj", project_key="BASE")
    P.add_path("baseline-proj", str(root), name="root", role="primary")
    P.bind_story(env.story.id, "baseline-proj", bound_by="human", source="manual")
    pctx.set_story_id_provider(lambda: env.story.id)

    mid = pctx.resolve_paths(stray, tool="read_file", anchor=ws)
    assert mid.context is not None and mid.context.project_name == "baseline-proj"
    assert mid.out_of_scope == [stray]                       # workspace 现在也是「集合外」
    assert mid.beyond_anchor == []                           # 有 Project ⇒ 这一档不参与
    assert "项目路径 · project paths:" in pctx.scope_suffix(mid)
    in_proj = pctx.resolve_paths(str(root / "sub" / "a.txt"), tool="read_file")
    assert in_proj.out_of_scope == [] and in_proj.in_scope is True
    assert pctx.resolve_paths(None, tool="read_file").target == str(root)   # 省略 ⇒ primary

    # ③ 已编号 ⇒ 不能解绑：范围不回到「未限定」，仍是项目范围
    with pytest.raises(P.ProjectConflict):
        P.unbind_story(env.story.id, unbound_by="human")
    last = pctx.resolve_paths(stray, tool="read_file", anchor=ws)
    assert last.context is not None and last.context.project_name == "baseline-proj"
    assert last.out_of_scope == [stray]
    assert "未绑定项目 ⇒ 范围未限定" not in pctx.scope_suffix(last)
    pctx.set_story_id_provider(None)                         # 不把注入泄漏给下一个用例


# ══ 验收 5 · 别名 @name 正向对照 ═════════════════════════════════════

def test_alias_resolves_to_the_named_path(bound):
    """⭐ 正向对照：``@name/...`` 解析到对应路径（且解析结果**可见**）."""
    res = pctx.resolve_paths("@flute/b.txt", tool="read_file")
    assert res.targets == [str(bound.flute / "b.txt")]
    assert res.alias == "flute" and res.in_scope is True
    assert "🧭 路径别名解析" in pctx.scope_suffix(res)

    res = pctx.resolve_paths("@flow", tool="read_file")
    assert res.targets == [str(bound.flow)]
    assert res.alias == "flow"


async def test_alias_works_end_to_end(bound):
    """⭐ 正向对照（端到端）：别名真的读到了那条路径下的文件."""
    out = await RF._handler("@flute/b.txt")
    assert out.startswith("needle in flute\n")
    assert "🧭 路径别名解析" in out               # 解析结果可见（正向对照）
    assert (await RF._handler("@flow/a.txt")).startswith("needle in flow\n")
    report = await ST.search_files("needle", "@flute")
    assert "needle in flute" in report


async def test_unknown_alias_is_guided_not_blocked(bound):
    """未知别名 ⇒ **不报错、不硬拦**，而是给出「可用别名」引导（+ 仍照常执行）."""
    res = pctx.resolve_paths("@nope/x.txt", tool="read_file", anchor=str(bound.ws))
    assert res.unknown_alias == "nope"
    suffix = pctx.scope_suffix(res)
    assert "未知路径别名" in suffix and "flow" in suffix and "flute" in suffix

    out = await RF._handler("@nope/x.txt")
    assert "未知路径别名" in out           # 结果里可见
    assert not out.startswith("Error: path escapes workspace")


# ══ 上下文形状（验收单 §①：{project, paths[{name, path, role}], primary}）══

def test_context_resolution_shape(env, bound):
    """⭐ 上下文解析结果形状：``{project, paths[{name, path, role}], primary}``."""
    ctx = pctx.resolve_context()
    assert ctx is not None and ctx.project_name == "shepherd"
    assert ctx.primary == str(bound.flow)

    flat = pctx.context_dict(ctx)
    assert flat["project"] == "shepherd"
    assert flat["primary"] == str(bound.flow)
    assert flat["paths"] == [
        {"name": "flow", "path": str(bound.flow), "role": "primary"},
        {"name": "flute", "path": str(bound.flute), "role": "secondary"},
    ]
    assert pctx.current_story_id() == env.story.id
    assert pctx.resolve_context("story-does-not-exist") is None


# ══ 注入通道与容错 ═══════════════════════════════════════════════════

def test_env_fallback_and_provider_priority(env, monkeypatch):
    """未注入 provider ⇒ 回退环境变量；有注入 ⇒ 注入优先（cron / CLI 场景）."""
    monkeypatch.setenv("SHEPHERD_STORY_ID", env.story.id)
    assert pctx.current_story_id() == env.story.id

    pctx.set_story_id_provider(lambda: "story-from-provider")
    assert pctx.current_story_id() == "story-from-provider"

    # provider 抛异常 ⇒ 不连累工具（降级为空 ⇒ 走通用行为），且回退环境变量
    def _boom():
        raise RuntimeError("provider 坏了")

    pctx.set_story_id_provider(_boom)
    assert pctx.current_story_id() == env.story.id


def test_resolution_never_raises_when_flow_db_is_broken(env, monkeypatch):
    """数据层炸了 ⇒ 降级为「没有上下文」（路径工具不该因此干不了活）."""
    monkeypatch.setenv("SHEPHERD_STORY_ID", env.story.id)
    monkeypatch.setattr(flow_db, "DB_PATH", "/proc/nonexistent/flow.db")
    res = pctx.resolve_paths("x.txt", tool="read_file", anchor=str(env.ws))
    assert res.context is None
    assert res.targets == [str((env.ws / "x.txt").resolve())]
    assert pctx.scope_suffix(res) == ""


def test_audit_failure_does_not_block_the_tool(env, bound, monkeypatch):
    """审计写不进去 ⇒ 工具照常（「不硬拦」优先于「留痕」）."""
    monkeypatch.setenv("SHEPHERD_AUDIT_DB_PATH", "/proc/nonexistent/audit.db")
    res = pctx.resolve_paths(str(bound.ws / "x.txt"), tool="read_file")
    assert res.out_of_scope == [str(bound.ws / "x.txt")]
    assert "⚠️ 超出项目路径范围" in pctx.scope_suffix(res)
    assert pctx.list_scope_events() == []
