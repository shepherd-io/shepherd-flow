"""可导入冒烟测试 · import smoke test — every ``src/shepherd/**/*.py`` must import.

为什么存在 · Why this test exists
--------------------------------
2026-09-19 P0：网关（默认 profile ``muyangren``）**启动即崩**（crash loop）——
``run_feishu.py:763``
``_CREATE_VERB_PREFIX_RE = re.compile(...)`` 抛 ``NameError: name 're' is not
defined``（模块顶部缺 ``import re``，由 ``db78180`` 引入）。
整套测试全绿却漏掉它，因为多数测试只做**源码字符串 / AST 断言**
（``assert "..." in src``），**从不真正 import 模块** ⇒ 模块级 ``NameError``
只在 import 时暴露，字符串断言永远看不见。

本测试补上这个盲区：**逐个 import** ``src/shepherd/**/*.py`` 的每个模块，
**每个模块一个独立进程**（模块体副作用很重：建库、起线程、开 WS 长连接；
同进程内 import 会互相污染，还会挂住测试）。

为什么不是「一个模块一个 subprocess」· Why fork instead of subprocess
-------------------------------------------------------------------
实测：``import lark_oapi`` 单价 **~2.8s**，155 个模块逐个起新解释器 ⇒ 全套
≈ **6 分钟**（谁都不会跑，护栏必然腐烂）。改为：**先起一个预热的父进程
（加载第三方重依赖）**，然后 ``os.fork()`` **逐模块** —— 每个模块仍在**自己的
进程**里 import（fork = 独立地址空间，模块之间零污染），但不再重复付解释器 +
``lark_oapi`` 的固定成本。无 ``os.fork`` 的平台自动回退到 subprocess 逐模块。

Hermetic by construction · 隔离保证
-----------------------------------
* ``SHEPHERD_HOME`` → 临时目录（假 ``feishu-creds-<profile>.json`` ＋ 最小
  ``profiles/<profile>/profile.yaml`` ＋ 空 ``data/flow.db``）。
* ``HOME`` → **同一个临时目录**。这一条不可省：``~/.shepherd/data/flow.db`` 家族
  （``approval/engine.py``、``flow/db.py``、``process/requirement_log.py``）的默认
  路径**不看 ``SHEPHERD_HOME``**，而是在 import 期按 ``HOME`` 展开，并且
  ``run_feishu.py:611`` 的 ``ApprovalEngine()`` 会在**模块级**就
  ``sqlite3.connect()`` 这个库。进程 ``HOME`` 一旦指向一个没有 ``.shepherd/data``
  的真实用户态 home（kanban worker / 干净 CI 都是这种），冒烟就会**假红**
  （本次修复的正是这一类）。隔离 HOME 之后，护栏结果与运行者是谁无关。
* ``SHEPHERD_FLOW_DB_PATH`` → 临时目录内的 ``data/flow.db``（显式钉住，双保险）。
  附带收益：import 期不再打开**生产** ``~/.shepherd/data/flow.db``。
* 子进程内 ``socket.connect`` 被禁用 ⇒ **零网络出口**。import 必须能在离线完成
  —— 需要联网才能 import 的模块本身就是缺陷。
* ``lark_oapi.ws.Client`` 换成空壳。``run_feishu.py`` 是**入口脚本**：模块体就是
  程序本体，最后一句 ``client.start()`` 会永久阻塞在飞书 WS 长连接上；不换空壳
  必然挂死。空壳只替换这一个**第三方类**，shepherd 自己的模块体逐行照跑 ——
  P0 的 ``NameError`` 正落在这一段里。

豁免 · Exemptions
-----------------
只允许**点名豁免**（``KNOWN_NON_IMPORTABLE``，键为完整模块名，禁止通配/前缀/正则），
每条必须写清原因；名单腐烂（模块已能 import 却还挂在名单上）会让测试失败。
**当前名单为空**：``src/shepherd/**/*.py`` 共 155 个模块全部能干净 import
（历史上唯一一条 —— 11 字节死桩 ``discoverer_v2.py`` —— 已按根因删除而非长期豁免）。

边界 · Boundary
---------------
本测试**只覆盖 import 期会执行到的（模块级）名字**。只在函数体内使用、且该函数
永不被调用（或被 ``try/except`` 吞掉）的未定义名字，import 冒烟抓不到 ——
该盲区由本文件末尾的 ``test_no_used_but_never_bound_names``（``symtable`` 递归
扫描所有嵌套作用域）补齐，并带正反对照用例。
"""

from __future__ import annotations

import builtins
import json
import os
import sqlite3
import subprocess
import symtable
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
SHEPHERD_PKG_DIR = SRC_DIR / "shepherd"

PROFILE_ID = "muyangren"
SMOKE_API_KEY_ENV = "SHEPHERD_SMOKE_FAKE_KEY"
PER_MODULE_TIMEOUT_SECONDS = 120
FALLBACK_PARALLEL_WORKERS = 4

# 预热父进程里先加载的第三方重依赖（纯库，无 shepherd 副作用）。
# 作用：fork 出来的子进程直接继承，不再每个模块重付 ~2.8s 的 lark_oapi 成本。
PRELOAD = ("lark_oapi",)

# 点名豁免：{模块名: 原因}。禁止通配符 / 前缀 / 正则。
# 当前为**空**：全仓 src/shepherd/**/*.py 都能干净 import（见下方「已知边界」）。
# 机制保留 —— 将来若出现「import 本身就有副作用、无法在护栏里安全执行」的模块，
# 在此点名登记；**必须写清原因，不许用通配 / 前缀 / 正则掩盖**。
#
# 历史：曾有一条豁免 ``shepherd.skills.discoverer_v2``（11 字节死桩，内容只有
# 字面量 'placeholder'，全仓零引用、自初始提交起被 git 跟踪）。它并非「有副作用」，
# 而是**同类缺陷**（模块级用了未定义的名字 ``placeholder``），只是没人 import 它。
# 处置 = 删除死桩（git 可回溯），而不是长期挂豁免 —— 豁免是给「不能跑」的模块，
# 不是给「跑不起来」的模块。删除后本名单归零，冒烟 155/155 全绿、零豁免。
KNOWN_NON_IMPORTABLE: dict[str, str] = {}

# 已知边界 · Known blind spot（本卡的 bug 类）
# ------------------------------------------------------
# 本冒烟只逐模块 import，因此只有**模块级**（import 期执行到）的 NameError 会被抓。
# 只在**函数体**内使用、而该函数又从不被调用（或调用被 try/except 吞掉）的名字，
# 逐模块 import 看不见。
#
# 历史残留（**已修**）：`shepherd/tools/write_signal.py::_sync_to_shared_memories`
#   用了 ``os.path`` 却从未 ``import os`` ⇒ ``NameError`` 被外层
#   ``except Exception: pass`` 静默吞掉 ⇒ v1.2 的 shared_memories 同步实际从未生效，
#   而工具仍返回「✅ 写入成功」（**假成功**）。
#   修法不是补一行 ``import os``：该行还把路径硬编码成 ``~/.shepherd/data/memory.db``，
#   绕过 ``SHEPHERD_DB_PATH`` / ``paths.get_memory_db_path()`` ⇒ 只补 import 会让这条
#   死路径复活并直写**真实生产记忆库**（测试隔离失效）。故改走统一路径出口 +
#   失败记 WARNING（不再静默）；行为层由 ``tests/test_write_signal_shared_memory.py``
#   覆盖。
#
# 静态补充（下方 ``test_no_used_but_never_bound_names``）：stdlib ``symtable`` 递归
# 所有嵌套作用域，找「被引用、是全局引用、但模块顶层从未绑定」的名字 —— 补上逐模块
# import 抓不到的**函数级**未定义名字。**必须递归子表**：module 顶层表只看得到顶层
# 绑定，只在嵌套作用域里引用的名字只在子表里（只扫顶层表会漏掉 write_signal 这一例）。

# ── 子进程沙箱前奏（离线 + WS 空壳）──────────────────────────────
# 参数：sys.argv[1] = src 根目录
_SANDBOX = textwrap.dedent(
    '''
    """离线 + 隔离的 import 沙箱前奏。"""
    import socket
    import sys

    _src_root = sys.argv[1]
    if _src_root not in sys.path:
        sys.path.insert(0, _src_root)


    def _deny_connect(self, addr, *args, **kwargs):
        raise OSError("import smoke test: network disabled")


    def _deny_create_connection(addr, *args, **kwargs):
        raise OSError("import smoke test: network disabled")


    socket.socket.connect = _deny_connect
    socket.socket.connect_ex = _deny_connect
    socket.create_connection = _deny_create_connection

    # run_feishu.py 是入口脚本：模块体最后一句 client.start() 会阻塞在 WS 长连接上。
    # 只替换这一个第三方类，shepherd 自己模块体的每一行照常执行。
    try:
        import lark_oapi.ws as _ws

        class _StubWSClient:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                return None

            def __getattr__(self, name):
                return lambda *args, **kwargs: None

        _ws.Client = _StubWSClient
    except Exception:
        pass
    '''
).strip()

# 单模块 import（供对照测试 + 无 fork 平台使用）
# 参数：argv[1]=src 根, argv[2]=模块名
_SINGLE_PROGRAM = _SANDBOX + textwrap.dedent(
    '''

    try:
        __import__(sys.argv[2])
    except BaseException:
        import traceback

        traceback.print_exc()
        sys.exit(1)
    sys.exit(0)
    '''
)

# fork 扫描器：一个预热父进程，逐模块 fork 出独立子进程 import。
# 参数：argv[1]=src 根, argv[2]=模块清单文件, argv[3]=单模块超时秒数
# 输出：每模块一行 JSON {"module","code","detail"}
_FORK_SWEEP_PROGRAM = _SANDBOX + textwrap.dedent(
    '''

    import io
    import json as _json
    import os
    import signal
    import tempfile
    import time
    import traceback

    _preload = _json.loads(os.environ.get("SHEPHERD_SMOKE_PRELOAD", "[]"))
    _preload_errors = []
    for _name in _preload:
        try:
            __import__(_name)
        except BaseException:
            _preload_errors.append((_name, traceback.format_exc()))

    _modules = [
        ln.strip()
        for ln in open(sys.argv[2], encoding="utf-8").read().splitlines()
        if ln.strip()
    ]
    _timeout = float(sys.argv[3])

    for _name, _tb in _preload_errors:
        print(_json.dumps({"module": _name, "code": 1, "detail": _tb}), flush=True)

    for _module in _modules:
        _out = tempfile.TemporaryFile()
        sys.stdout.flush()
        sys.stderr.flush()
        _pid = os.fork()
        if _pid == 0:
            # 子进程：本模块独占一个进程（fork = 独立地址空间，互不污染）
            os.dup2(_out.fileno(), 1)
            os.dup2(_out.fileno(), 2)
            _buf = io.StringIO()
            _code = 0
            try:
                __import__(_module)
            except BaseException:
                traceback.print_exc(file=_buf)
                _code = 1
            try:
                os.write(_out.fileno(), _buf.getvalue().encode("utf-8", "replace"))
            except Exception:
                pass
            os._exit(_code)

        _deadline = time.monotonic() + _timeout
        _timed_out = False
        while True:
            _wpid, _status = os.waitpid(_pid, os.WNOHANG)
            if _wpid:
                break
            if time.monotonic() >= _deadline:
                os.kill(_pid, signal.SIGKILL)
                os.waitpid(_pid, 0)
                _timed_out = True
                break
            time.sleep(0.02)

        _out.seek(0)
        _detail = _out.read().decode("utf-8", "replace")
        _out.close()
        if _timed_out:
            _code = 124
            _detail = f"TIMEOUT: import 未在 {_timeout:.0f}s 内结束（疑似 import 期阻塞/挂死）"
        else:
            _code = os.waitstatus_to_exitcode(_status)
        print(
            _json.dumps({"module": _module, "code": _code, "detail": _detail[-4000:]}),
            flush=True,
        )
    '''
)

_FAKE_CREDS = '{"app_id": "cli_smoke", "app_secret": "smoke_secret"}\n'

# 最小 DB 前提（见模块顶部「隔离保证」）：``flow.db`` 家族会在 **import 期**就连接这个库，
# 而它的默认路径按 ``HOME`` 展开 ⇒ 隔离环境必须**先有库文件**，否则
# ``sqlite3.OperationalError: unable to open database file``（假红）。
# 两个候选位置都预建：``$SHEPHERD_HOME/data/flow.db`` 是 ``child_env()`` 显式钉住的
# ``SHEPHERD_FLOW_DB_PATH``；``$HOME/.shepherd/data/flow.db`` 是 HOME 展开的默认值兜底。
_SMOKE_FLOW_DB_RELATIVE = Path("data") / "flow.db"
_SMOKE_HOME_FLOW_DB_RELATIVE = Path(".shepherd") / "data" / "flow.db"
_FAKE_PROFILE_YAML = textwrap.dedent(
    f"""
    model:
      default: smoke-model
      provider: smoke
      base_url: http://127.0.0.1:9/v1
      api_key_env: {SMOKE_API_KEY_ENV}
    """
).lstrip()


@dataclass(frozen=True)
class ImportResult:
    module: str
    ok: bool
    detail: str

    @property
    def tail(self) -> str:
        lines = [ln for ln in self.detail.strip().splitlines() if ln.strip()]
        return "\n      ".join(lines[-4:]) if lines else "<no output>"


def discover_modules() -> list[str]:
    """``src/shepherd`` 下全部模块的 dotted name（``__init__`` 归到包名）。"""
    names: set[str] = set()
    for path in sorted(SHEPHERD_PKG_DIR.rglob("*.py")):
        parts = list(path.relative_to(SRC_DIR).with_suffix("").parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        if parts:
            names.add(".".join(parts))
    return sorted(names)


def create_empty_sqlite_db(path: Path) -> Path:
    """预建一个**空但合法**的 sqlite 库文件，返回其路径。

    只保证 ``sqlite3.connect()`` 不因「父目录不存在 / 文件无法创建」抛
    ``OperationalError: unable to open database file``。**不预置任何表** —— schema
    仍由被测代码自己 ``ensure_schema()`` 建（预置表会掩盖 schema 缺陷）。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    sqlite3.connect(path).close()
    return path


def make_hermetic_home(root: Path) -> Path:
    """在 *root* 下造一个假的 SHEPHERD_HOME **兼 HOME**（假凭据 + 最小 profile + 空 flow.db）。"""
    home = root / "shepherd-home"
    (home / "profiles" / PROFILE_ID).mkdir(parents=True, exist_ok=True)
    (home / f"feishu-creds-{PROFILE_ID}.json").write_text(_FAKE_CREDS, encoding="utf-8")
    (home / "profiles" / PROFILE_ID / "profile.yaml").write_text(
        _FAKE_PROFILE_YAML, encoding="utf-8"
    )
    # import 期就会连接 flow.db ⇒ 隔离环境要先有库文件（否则是「假红」，非缺陷）。
    for relative in (_SMOKE_FLOW_DB_RELATIVE, _SMOKE_HOME_FLOW_DB_RELATIVE):
        create_empty_sqlite_db(home / relative)
    return home


def child_env(shepherd_home: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["SHEPHERD_HOME"] = str(shepherd_home)
    # HOME 也必须隔离：``~/.shepherd/data/flow.db`` 家族只认 HOME（不看 SHEPHERD_HOME），
    # 而他们在 import 期就会被连接 ⇒ 不隔离 HOME，护栏结果取决于「跑的人是谁」。
    env["HOME"] = str(shepherd_home)
    # 显式钉住 flow.db：双保险，且保证 import 期不会打开生产 ``~/.shepherd/data/flow.db``。
    env["SHEPHERD_FLOW_DB_PATH"] = str(shepherd_home / _SMOKE_FLOW_DB_RELATIVE)
    env["SHEPHERD_PROFILE"] = PROFILE_ID
    env[SMOKE_API_KEY_ENV] = "sk-smoke-not-a-real-key"
    env["SHEPHERD_SMOKE_PRELOAD"] = json.dumps(list(PRELOAD))
    env.pop("PYTHONPATH", None)  # sys.path 由子进程自己设，不依赖外部环境
    return env


def run_import(module: str, *, src_root: Path, env: dict[str, str], cwd: Path) -> ImportResult:
    """单模块：独立 subprocess 里 import（对照测试 + 无 fork 平台的回退路径）。"""
    proc = subprocess.run(
        [sys.executable, "-c", _SINGLE_PROGRAM, str(src_root), module],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=PER_MODULE_TIMEOUT_SECONDS,
    )
    return ImportResult(
        module=module,
        ok=proc.returncode == 0,
        detail=(proc.stderr or "") + (proc.stdout or ""),
    )


def run_sweep(
    modules: list[str], *, src_root: Path, env: dict[str, str], cwd: Path
) -> list[ImportResult]:
    """全量扫描：有 ``os.fork`` 就走 fork 扫描器，否则回退到逐模块 subprocess。"""
    if not hasattr(os, "fork"):
        with ThreadPoolExecutor(max_workers=FALLBACK_PARALLEL_WORKERS) as pool:
            return list(
                pool.map(lambda m: run_import(m, src_root=src_root, env=env, cwd=cwd), modules)
            )

    listing = cwd / "modules.txt"
    listing.write_text("\n".join(modules) + "\n", encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            _FORK_SWEEP_PROGRAM,
            str(src_root),
            str(listing),
            str(PER_MODULE_TIMEOUT_SECONDS),
        ],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=PER_MODULE_TIMEOUT_SECONDS * 3 + 120,
    )

    results: list[ImportResult] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        results.append(
            ImportResult(module=row["module"], ok=row["code"] == 0, detail=row.get("detail", ""))
        )

    seen = {r.module for r in results}
    missing = [m for m in modules if m not in seen]
    if missing:
        raise AssertionError(
            "fork 扫描器没给出这些模块的结果（扫描器本身可能崩了）: "
            f"{missing[:10]} … 共 {len(missing)} 个\n"
            f"--- 扫描器 stderr ---\n{proc.stderr[-2000:]}"
        )
    return results


# ── 测试 ─────────────────────────────────────────────────────────


def test_every_shepherd_module_imports(tmp_path):
    """全量可导入冒烟：``src/shepherd/**/*.py`` 逐个 import，0 失败。"""
    modules = discover_modules()
    # 防空跑：枚举本身必须有意义（当前 ~155 个模块）。
    assert len(modules) > 100, f"模块枚举可疑地少（{len(modules)} 个），冒烟会假绿"

    env = child_env(make_hermetic_home(tmp_path))
    started = time.monotonic()
    results = run_sweep(modules, src_root=SRC_DIR, env=env, cwd=tmp_path)
    elapsed = time.monotonic() - started

    failures = [r for r in results if not r.ok]
    failing = {r.module for r in failures}
    exempt = {name for name in KNOWN_NON_IMPORTABLE if name in set(modules)}
    unexpected = [r for r in failures if r.module not in exempt]

    report = "\n".join(f"  ✗ {r.module}\n      {r.tail}" for r in unexpected)
    assert not unexpected, (
        f"{len(unexpected)}/{len(modules)} 个模块 import 失败（同类事故：模块级用了未 "
        f"import 的名字 / 语法错误 / 坏依赖）:\n{report}\n"
        f"豁免名单（点名，非通配）: {sorted(KNOWN_NON_IMPORTABLE)}"
    )

    # 豁免必须仍然“豁免得对”：真被修好了就该从名单里删掉，否则名单会腐烂。
    stale = sorted(name for name in exempt if name not in failing)
    assert not stale, (
        f"这些模块已能正常 import，请从 KNOWN_NON_IMPORTABLE 移除（豁免名单不得腐烂）：{stale}"
    )

    # 护栏本身要够快才有人跑：超过 3 分钟说明 fork 扫描器退化了。
    assert elapsed < 180, f"冒烟扫描过慢（{elapsed:.0f}s），护栏会被绕过 —— 检查 fork 路径"


def test_smoke_harness_detects_the_p0_bug_class(tmp_path):
    """阴性/阳性对照：同一套沙箱必须能抓出「模块级用了未 import 的名字」。

    构造两个模块：一个故意复现 P0（``re.compile`` 但没 ``import re``），一个健康。
    断言沙箱判前者失败、后者通过 —— 证明上面的冒烟真的会报错，而不是永远绿。
    """
    pkg = tmp_path / "smoke_broken"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "bad_module.py").write_text(
        "# 复现 P0：模块级用 re 但从未 import（run_feishu.py:763 同款）\n"
        '_BROKEN = re.compile(r"^\\\\s*(?:create|new)")  # noqa: F821\n',
        encoding="utf-8",
    )
    (pkg / "ok_module.py").write_text(
        'import re\n\n_OK = re.compile(r"^\\\\s*(?:create|new)")\n', encoding="utf-8"
    )

    env = child_env(make_hermetic_home(tmp_path))
    bad = run_import("smoke_broken.bad_module", src_root=tmp_path, env=env, cwd=tmp_path)
    ok = run_import("smoke_broken.ok_module", src_root=tmp_path, env=env, cwd=tmp_path)

    assert ok.ok, f"对照组（健康模块）不该失败：\n{ok.detail}"
    assert not bad.ok, "沙箱漏报！带 NameError 的模块被判成通过 —— 冒烟测试是假的"
    assert "NameError" in bad.detail and "'re' is not defined" in bad.detail, (
        f"失败原因不是预期的 NameError:\n{bad.detail}"
    )


def test_hermetic_env_is_self_contained(tmp_path):
    """隔离环境自足：``HOME`` / ``SHEPHERD_HOME`` / ``flow.db`` 全落在 tmp 内且库已预建。

    钉住本卡修掉的那类「假红」根因：``flow.db`` 家族的默认路径按 ``HOME`` 在 **import 期**
    展开并立刻被 ``sqlite3.connect()``（``run_feishu.py`` 模块级的 ``ApprovalEngine()``）
    ⇒ 只要 ``HOME`` 没隔离、或隔离目录里没预建库文件，冒烟就会把
    ``unable to open database file`` 误报成「模块 import 失败」。
    """
    home = make_hermetic_home(tmp_path)
    env = child_env(home)

    assert Path(env["HOME"]) == home, "HOME 未隔离 ⇒ 冒烟结果取决于运行者是谁"
    assert Path(env["SHEPHERD_HOME"]) == home
    flow_db = Path(env["SHEPHERD_FLOW_DB_PATH"])
    assert flow_db.is_relative_to(home), f"flow.db 落到隔离目录外: {flow_db}"
    assert flow_db.exists(), "隔离环境必须先备好最小 flow.db（import 期就会连它）"

    # 两个候选位置都落在 tmp 内 ⇒ import 期不会碰到真实用户态的 ~/.shepherd。
    for relative in (_SMOKE_FLOW_DB_RELATIVE, _SMOKE_HOME_FLOW_DB_RELATIVE):
        candidate = home / relative
        assert candidate.is_relative_to(tmp_path), f"{relative} 跑到 tmp 外: {candidate}"
        assert candidate.exists(), f"{relative} 未预建"


# ── 静态补充：函数级「用了但从未绑定」的名字（symtable 递归）──────────


def _iter_symtables(table: symtable.SymbolTable):
    """深度优先遍历 symtable 作用域树（含函数 / lambda / 推导式等嵌套子表）。"""
    yield table
    for child in table.get_children():
        yield from _iter_symtables(child)


def find_used_but_never_bound_names(root: Path) -> list[str]:
    """``root`` 下每个 ``*.py``：找「被引用、是全局引用、但模块顶层从未绑定」的名字。

    返回 ``["<仓库相对路径>:<作用域>:<名字>", ...]``（排序稳定）。

    比逐模块 import 更强的一点：**递归所有嵌套作用域** —— 只在函数体里出现、
    且该函数从不被调用（或调用被 ``try/except`` 吞掉）的名字也能抓到。
    排除 ``__dunder__``（``__file__`` / ``__name__`` 等由运行期注入，不是缺陷）
    与 ``builtins`` 成员。
    """
    builtin_names = set(dir(builtins))
    findings: list[str] = []
    for path in sorted(root.rglob("*.py")):
        top = symtable.symtable(path.read_text(encoding="utf-8"), str(path), "exec")
        # module 顶层表只含「顶层绑定」（import / 赋值 / 形参），先收集。
        module_bound = {
            sym.get_name()
            for sym in top.get_symbols()
            if sym.is_assigned() or sym.is_imported() or sym.is_parameter()
        }
        try:
            rel = path.relative_to(REPO_ROOT)
        except ValueError:
            rel = path
        for table in _iter_symtables(top):
            for sym in table.get_symbols():
                name = sym.get_name()
                if name in builtin_names or name in module_bound:
                    continue
                if name.startswith("__") and name.endswith("__"):
                    continue
                if not sym.is_referenced() or not sym.is_global():
                    continue
                if (
                    sym.is_assigned()
                    or sym.is_imported()
                    or sym.is_parameter()
                    or sym.is_free()
                ):
                    continue
                findings.append(f"{rel}:{table.get_name()}:{name}")
    return findings


def test_no_used_but_never_bound_names():
    """``src/shepherd/**`` 不得有「被引用但模块从未绑定」的名字。

    补上逐模块 import 冒烟的盲区：**函数级** NameError（历史上
    ``tools/write_signal.py`` 的 ``os`` 就属这一族 —— 被 ``except: pass`` 吞掉后
    表现为「工具报成功、功能从未生效」）。
    """
    assert list(SHEPHERD_PKG_DIR.rglob("*.py")), "扫描目录为空 —— 护栏会假绿"
    findings = find_used_but_never_bound_names(SHEPHERD_PKG_DIR)
    assert not findings, (
        "这些名字在函数/嵌套作用域里被引用，但模块从未 import/绑定 ⇒ 调用即 "
        "NameError（若再被 except 吞掉就是静默假成功）：\n  " + "\n  ".join(findings)
    )


def test_symtable_guard_detects_function_body_nameerror(tmp_path):
    """阴性/阳性对照：静态护栏必须抓「只在函数体里用了未定义名字」，且不误报健康模块。"""
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "mod.py").write_text(
        "def f():\n    return zzz_not_defined  # noqa: F821\n", encoding="utf-8"
    )
    healthy = tmp_path / "healthy"
    healthy.mkdir()
    (healthy / "mod.py").write_text(
        "import re\n\n\ndef f():\n    return re.compile('x')\n", encoding="utf-8"
    )

    assert any(
        "zzz_not_defined" in f for f in find_used_but_never_bound_names(broken)
    ), "静态护栏漏报函数级 NameError —— 护栏是假的"
    assert find_used_but_never_bound_names(healthy) == [], "健康模块被误报"
