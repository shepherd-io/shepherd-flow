"""干净子进程里的注册表守卫 · The registry drift guard, evaluated in a clean process.

为什么守卫必须在**干净子进程**里评估 · Why a subprocess
------------------------------------------------------
声明表（``tool_policy._DECLARATIONS``）是**进程级模块级全局**：工具模块**被 import
的那一刻**就把自己登记进去（``declare()`` 的落点）。于是同一场会话里，「声明表里有
什么」取决于**这个进程 import 过谁** —— 而 pytest 的**收集期**会把每个测试模块都
import 一遍，所以读数还取决于**收集顺序**。

实证（2026-10-08）：``tests/test_remember_tool.py`` 一被收进同一次收集，
``shepherd.tools.remember`` 就把 ``remember`` 写进声明表 ⇒ 同一套守卫报
「声明存在，但注册表里没有这个工具」三条红。可是**生产进程的基座装配里根本
没有这条声明**：``remember`` 是**按 Profile 授予**的通道（``capabilities.remember``
⇒ ``core/loop.py::_register_opt_in_tools`` **懒 import** 后才登记声明并注册），
基座 ``build_registry()`` 既没有它、也没 import 过它。
⇒ 那种红是**测试口径**的假红：它掩盖了真漂移，还让守卫的结论随收集顺序漂移。

判据（``docs/design/tool-system.md`` §5.2「防漂移守卫」）：**守卫判据必须与生产同构**
—— 生产进程 import 什么，评估进程就 import 什么。本模块提供一个**新进程**，只
import 装配路径上的模块（``shepherd.core.loop`` ＋ ``tool_policy`` ＋
``flow.summary_mode``），在**里面**装配注册表再跑守卫。子进程先自检
「``shepherd.tools.remember`` 不在 ``sys.modules`` 里」—— 口径被污染时**结论不作数**，
直接报错而不是给一个「碰巧通过」的绿灯。

用法 · How to run
-----------------
``python -m pytest tests/test_tool_policy.py tests/test_summary_turn.py -q``
（两个文件都经由 :func:`run_clean_guard` 拿**同一个**子进程读数。）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: 仓库根（子进程的 cwd —— 与「人在仓库根跑 pytest」同一个口径）
REPO_ROOT = Path(__file__).resolve().parents[1]

#: 子进程输出的边界标记（前面可能有 import 期的杂项打印，按标记取载荷）
JSON_MARK = "<<<clean-registry-guard>>>"

#: 子进程默认超时（import ``core.loop`` 是重活：给它足够时间）
DEFAULT_TIMEOUT_SECONDS = 180

#: 探针程序：**干净进程**里装配真注册表 + 跑真守卫，末段吐一行 JSON。
#: 🔴 只 import 生产装配路径上的模块；多 import 一个都可能把声明塞进表里，
#:    那时「干净」就成了自说自话（口径自检会把它抓出来）。
CLEAN_REGISTRY_PROGRAM = r'''
import contextlib
import io
import json
import sys

from shepherd.core import loop
from shepherd.flow import summary_mode as SM
from shepherd.tools import tool_policy as TP

POLLUTION = "shepherd.tools.remember"
mark = sys.argv[1]
# 可选：**植入一条幽灵声明**（自证有效用 —— 见 test_clean_guard_bites_on_a_planted_ghost）。
# 空 = 正常口径。
plant = sys.argv[2] if len(sys.argv) > 2 else ""

# 口径自检：被污染的进程里，下面每一个读数都不作数 —— 直接失败，别给假绿灯。
if POLLUTION in sys.modules:
    raise SystemExit("口径不干净：%s 已被 import（本探针的结论不作数）" % POLLUTION)

if plant:
    # 声明了、但**没有任何装配点**把它注册进注册表 —— 正是本守卫要抓的那类幽灵。
    TP.declare(tool=plant, sole={
        "risk": TP.RISK_SAFE_WRITE, "summary_turn": False, "class": TP.CLASS_EXECUTE,
    })

registry = loop.build_registry()
tool_defs = registry.tool_defs()
registered = sorted({str(t.get("name") or "") for t in tool_defs})

# 守卫的**生产形态**（report_drift：大声报、不抛）单独收一次 stderr，
# 免得把 import 期其它模块的噪声算进来。
stderr_buf = io.StringIO()
with contextlib.redirect_stderr(stderr_buf):
    drift = TP.report_drift(tool_defs)

payload = {
    "n_tools": len(tool_defs),
    "n_schemas": len(registry.get_schemas()),
    "n_declarations": len(TP.declarations()),
    "remember_imported": POLLUTION in sys.modules,
    "registered": registered,
    "dispatch_tools": sorted(SM.dispatch_tools()),
    "validate": list(TP.validate(tool_defs)),
    "declared_not_registered": sorted(TP.declared_not_registered(registered)),
    "allowlist_not_registered": sorted(SM.allowlist_not_registered(registered)),
    "report_drift": list(drift),
    "report_drift_stderr": stderr_buf.getvalue(),
}
sys.stdout.write(mark + json.dumps(payload, ensure_ascii=False) + mark)
'''


@dataclass(frozen=True)
class CleanRegistryReport:
    """干净进程里跑出来的守卫读数 · The guard readings from the clean process."""

    n_tools: int
    n_schemas: int
    n_declarations: int
    remember_imported: bool
    registered: list[str]
    dispatch_tools: list[str]
    validate: list[str]
    declared_not_registered: list[str]
    allowlist_not_registered: list[str]
    report_drift: list[str]
    report_drift_stderr: str
    stdout: str = ""
    stderr: str = ""
    returncode: int = 0


_CACHE: CleanRegistryReport | None = None


def _load(payload: dict[str, Any], proc: subprocess.CompletedProcess) -> CleanRegistryReport:
    return CleanRegistryReport(
        n_tools=int(payload["n_tools"]),
        n_schemas=int(payload["n_schemas"]),
        n_declarations=int(payload["n_declarations"]),
        remember_imported=bool(payload["remember_imported"]),
        registered=list(payload["registered"]),
        dispatch_tools=list(payload["dispatch_tools"]),
        validate=list(payload["validate"]),
        declared_not_registered=list(payload["declared_not_registered"]),
        allowlist_not_registered=list(payload["allowlist_not_registered"]),
        report_drift=list(payload["report_drift"]),
        report_drift_stderr=str(payload["report_drift_stderr"]),
        stdout=proc.stdout or "",
        stderr=proc.stderr or "",
        returncode=proc.returncode,
    )


def run_clean_guard(
    *,
    plant: str = "",
    fresh: bool = False,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
) -> CleanRegistryReport:
    """在**干净子进程**里跑一遍注册表守卫 · Run the guard in a clean process.

    Args:
        plant: 非空 ⇒ 在子进程里**植入一条幽灵声明**（声明了但没有任何装配点注册它），
            用来**自证探针会咬人**（否则「读数全绿」也可能只是判据空转）。
            植入模式下不走缓存。
        fresh: ``True`` ⇒ 忽略缓存，**真的再起一个进程**（hermeticity 判据用它：
            调用方先在本进程 import 污染源，再看干净口径是否照旧为真）。
            默认复用本会话第一次的读数 —— 子进程是确定性的，没必要每条判据都
            重新付一次 import 代价。
        timeout: 子进程超时（秒）。

    Raises:
        AssertionError: 子进程非零退出 / 没吐出载荷 —— 报错里带子进程的
            stdout ＋ stderr（否则「探针自己坏了」会被误读成「守卫发现漂移」）。
    """
    global _CACHE
    if _CACHE is not None and not fresh and not plant:
        return _CACHE

    argv = [sys.executable, "-c", CLEAN_REGISTRY_PROGRAM, JSON_MARK]
    if plant:
        argv.append(plant)
    proc = subprocess.run(
        argv,
        cwd=str(REPO_ROOT),
        env=dict(os.environ),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(
            f"干净子进程跑守卫失败（rc={proc.returncode}）—— 这不是漂移读数，"
            f"是探针本身没跑起来：\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
    chunks = (proc.stdout or "").split(JSON_MARK)
    if len(chunks) < 3:
        raise AssertionError(
            f"干净子进程没有吐出载荷（标记 {JSON_MARK!r} 不成对）—— 探针坏了，"
            f"读数不可信：\n--- stdout ---\n{proc.stdout}\n--- stderr ---\n{proc.stderr}"
        )
    report = _load(json.loads(chunks[1]), proc)
    if not fresh and not plant:
        _CACHE = report
    return report
