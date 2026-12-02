"""惰性再导出的守卫用例 · Lazy re-export guard.

回归对象：2026-12-03 的 ``ExecStartPost`` 事故。

    线上单元的 ``ExecStartPost`` 跑的是系统 ``/usr/bin/python3``（旧产物）。helper
    ``scripts/startup_notify.py`` → ``shepherd.locales`` → ``context.comparator``
    ⇒ 包 ``__init__``，当时那两个 ``__init__`` 是 eager 的 ⇒
    ``providers/__init__`` → ``adapters`` → ``import httpx`` ⇒ 系统解释器里
    ``ModuleNotFoundError`` ⇒ 控制进程非零退出 ⇒ ``Type=simple`` 的**整个单元 failed、
    主进程被杀**（服务掉线约 70 秒）。

判据（两条，缺一不可）：

  ① ``import shepherd.context.window`` / ``shepherd.locales`` / ``providers.model_catalog``
     **不需要** httpx —— 把 httpx 真的拦掉也必须导入成功；
  ② 拦掉 httpx 后，``shepherd.providers.adapters`` 仍然**按需**才失败 —— 说明惰性
     是「延后」而不是「删掉」（谁要适配器谁付 httpx 的账）。

为什么用**子进程 + meta_path 阻断器**而不是进程内断言 ``'httpx' in sys.modules``：
测试环境自己装了 httpx（本仓依赖），进程内结论会被别的用例 / 插件污染；而「装了
所以这次没导入」与「不装也能导入」是两件事，后者才是本次事故的判据。
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src"

#: 把 httpx 的 import 变成显式失败（比「装没装」更严格：装了也拦）。
_BLOCK_HTTPX = """
import sys

class _BlockHTTPX:
    def find_spec(self, fullname, path=None, target=None):
        if fullname == "httpx" or fullname.startswith("httpx."):
            raise ImportError(f"httpx blocked by guard test: {fullname}")
        return None

sys.meta_path.insert(0, _BlockHTTPX())
"""


def _run(code: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    return subprocess.run(
        [sys.executable, "-c", _BLOCK_HTTPX + code],
        capture_output=True, text=True, check=False, env=env, cwd=str(SRC.parent),
    )


def _assert_ok(proc: subprocess.CompletedProcess) -> None:
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip().endswith("ok"), proc.stdout + proc.stderr


# ── ① 轻消费者不需要 httpx ────────────────────────────────────────────


def test_context_window_import_does_not_need_httpx():
    """``import shepherd.context.window`` 不拉 httpx（窗口解析的判据）。"""
    proc = _run(
        "import shepherd.context.window\n"
        "assert 'httpx' not in sys.modules\n"
        "print('ok')\n"
    )
    _assert_ok(proc)


def test_startup_notify_import_chain_does_not_need_httpx():
    """启动播报的整条 import 链（事故现场）在没有 httpx 的解释器上必须能导入。"""
    proc = _run(
        "from shepherd.locales import LocaleManager\n"
        "from shepherd.paths import get_profile_config_path\n"
        "from shepherd.feishu_credentials import resolve_feishu_credentials\n"
        "import shepherd.context.comparator\n"
        "assert 'httpx' not in sys.modules\n"
        "print('ok')\n"
    )
    _assert_ok(proc)


def test_context_package_alone_does_not_drag_siblings():
    """``import shepherd.context`` 只是门面：不顺手把 budget/builder/window 装进来。"""
    proc = _run(
        "import shepherd.context\n"
        "loaded = sorted(m for m in sys.modules if m.startswith('shepherd.context.'))\n"
        "assert loaded == [], loaded\n"
        "print('ok')\n"
    )
    _assert_ok(proc)


def test_model_catalog_import_does_not_need_httpx():
    """配置校验 / 模型菜单只读名单时不该被适配器依赖拖住。"""
    proc = _run(
        "from shepherd.providers.model_catalog import CATALOG, catalog_window\n"
        "assert 'httpx' not in sys.modules\n"
        "print('ok')\n"
    )
    _assert_ok(proc)


# ── ② 惰性 = 延后，不是删除 ───────────────────────────────────────────


def test_adapter_still_reachable_but_only_when_asked():
    """要适配器时才付 httpx 的账（拦掉 ⇒ 报错；不拦 ⇒ 拿得到）。

    这条同时钉住「门面没被删减」：``from shepherd.providers import get_adapter``
    仍然是对外契约，只是不再由**包被 import** 触发。
    """
    blocked = _run(
        "import shepherd.providers as p\n"
        "try:\n"
        "    p.get_adapter\n"
        "except ImportError as exc:\n"
        "    assert 'httpx' in str(exc), exc\n"
        "    print('ok')\n"
    )
    _assert_ok(blocked)

    # 不拦的进程里，同一个名字照旧拿得到（facade 完整）
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    proc = subprocess.run(
        [
            sys.executable, "-c",
            "from shepherd.providers import get_adapter, Provider, DialectError\n"
            "import shepherd.providers.adapters as a\n"
            "assert callable(get_adapter) and a.get_adapter is get_adapter\n"
            "print('ok')\n",
        ],
        capture_output=True, text=True, check=False, env=env, cwd=str(SRC.parent),
    )
    _assert_ok(proc)


# ── ③ 对外契约（__all__ / 属性 / 缓存）保持不变 ────────────────────────


def test_all_names_resolve_and_are_cached():
    """``__all__`` 里每个名字都取得到；取过一次后**缓存**进模块命名空间。"""
    from shepherd import context as pkg_context
    from shepherd import providers as pkg_providers

    for pkg in (pkg_providers, pkg_context):
        for name in pkg.__all__:
            assert getattr(pkg, name) is not None, f"{pkg.__name__}.{name} 取不到"
            assert name in vars(pkg), f"{pkg.__name__}.{name} 没被缓存"
        assert set(pkg.__all__) <= set(dir(pkg))


def test_unknown_attribute_is_attribute_error():
    """未登记的名字仍然是 ``AttributeError``（``hasattr`` / ``getattr(..., None)`` 不被骗）。"""
    from shepherd import context as pkg_context
    from shepherd import providers as pkg_providers

    for pkg in (pkg_providers, pkg_context):
        assert not hasattr(pkg, "definitely_not_a_name")
        with pytest.raises(AttributeError):
            getattr(pkg, "definitely_not_a_name")
