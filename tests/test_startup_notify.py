"""启动播报的图标形态 · `readiness.resolve_icon` + `scripts/startup_notify.py`

图标规则的**实现**已抽到 `shepherd.readiness.resolve_icon` —— 网关主路径（就绪后
自己发）与脚本兜底（超时告警）**共用同一处**，形态才不会两侧各写一套。故本文件
原本「从脚本 AST 里取 `if profile_icon` 块来跑」的做法随之改为守那个纯函数。

用户裁定（逐字保留）：
  ① profile.yaml 配了 icon ⇒ 只用它自己的图标（不再叠加固定图标）
  ② 未配 icon            ⇒ 回落默认羊图标
"""
import ast
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from shepherd.readiness import DEFAULT_ICON, render_ready, render_timeout, resolve_icon  # noqa: E402
from shepherd.locales import LocaleManager  # noqa: E402

SCRIPT = ROOT / "scripts" / "startup_notify.py"

GATEWAY_ICON = "\U0001F4E1"   # 固定网关图标（用户明确移除的前缀）
SHEEP_ICON = "\U0001F411"     # 默认羊图标
FOX_ICON = "\U0001F98A"


def test_icon_set_uses_agent_icon_only():
    """配了 icon ⇒ 只用它自己的图标，不附加任何固定图标。"""
    assert resolve_icon(FOX_ICON) == FOX_ICON
    assert resolve_icon(FOX_ICON) != GATEWAY_ICON


def test_no_icon_falls_back_to_sheep():
    """未配 icon ⇒ 默认羊图标。"""
    assert resolve_icon("") == SHEEP_ICON == DEFAULT_ICON
    assert resolve_icon(None) == SHEEP_ICON


def _state(**over):
    state = {
        "profile": "example-profile",
        "pid": 4321,
        "started_at": 0.0,
        "ready": True,
        "ready_at": 10.0,
        "ready_seconds": 9.4,
        "expected": ["feishu", "flute"],
        "platforms": {"feishu": "ready", "flute": "ready"},
        "notice_sent": True,
    }
    state.update(over)
    return state


def test_ready_notice_shows_the_configured_icon_exactly_once():
    """就绪播报里图标出现**恰好一次**（不叠加固定图标），且带真实状态。"""
    t = LocaleManager("zh")
    out = render_ready(_state(), t, name="\u793a\u4f8b\u7f8a", icon=FOX_ICON)
    assert out.count(FOX_ICON) == 1
    assert GATEWAY_ICON not in out
    assert SHEEP_ICON not in out
    assert "\u7f51\u5173\u5df2\u91cd\u542f\u5b8c\u6210" in out


def test_timeout_notice_uses_the_same_icon_rule():
    """超时告警与就绪播报**同一套图标规则**（兜底与主路径形态一致）。"""
    t = LocaleManager("zh")
    pending = _state(
        ready=False, ready_at=0.0, ready_seconds=0.0,
        platforms={"feishu": "ready", "flute": "pending"}, notice_sent=False,
    )
    assert render_timeout(pending, t, name="\u793a\u4f8b\u7f8a", icon=FOX_ICON).count(FOX_ICON) == 1
    assert SHEEP_ICON in render_timeout(pending, t, name="\u793a\u4f8b\u7f8a", icon="")


def test_script_routes_its_message_through_the_shared_renderer():
    """脚本不得自己拼播报文案 —— 图标规则与措辞只在 readiness 一处定义。

    判据：脚本源码里出现 `render_timeout(`（共用渲染器）与 `icon=`（把 profile.yaml
    的图标交给共用渲染器去判），且**不**出现固定网关图标。
    """
    src = SCRIPT.read_text(encoding="utf-8")
    assert "render_timeout(" in src
    assert "icon=icon" in src
    assert GATEWAY_ICON not in src
    # 旧行为的盲等只允许留在回滚路径里（开关后面），不得出现在主路径函数中
    tree = ast.parse(src)
    fallback = next(
        n for n in tree.body
        if isinstance(n, ast.FunctionDef) and n.name == "_run_fallback"
    )
    assert "sleep" not in ast.dump(fallback), "主路径不得再盲等"


# ══════════════════════════════════════════════════════════════════════
# $MAINPID 止损：主进程已退出 ⇒ 不等 120 s
# ══════════════════════════════════════════════════════════════════════


def _load_script_module():
    """把 ``scripts/startup_notify.py`` 当模块载入（它自带 ``__main__`` 守卫）。"""
    import importlib.util

    spec = importlib.util.spec_from_file_location("startup_notify_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def _dead_pid() -> int:
    """拿一个**确定已退出**的进程号（fork 一个立刻退出的子进程并 wait 掉）。"""
    import subprocess

    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=60)
    return proc.pid


def test_main_pid_unset_keeps_old_behaviour(monkeypatch):
    """手工运行（无 ``$MAINPID``）⇒ 不误判，照常等标记。"""
    mod = _load_script_module()
    monkeypatch.delenv("MAINPID", raising=False)
    assert mod._main_pid() is None
    assert mod._main_pid_gone() is None


def test_main_pid_alive_is_not_treated_as_gone(monkeypatch):
    mod = _load_script_module()
    monkeypatch.setenv("MAINPID", str(os.getpid()))
    assert mod._main_pid_gone() is None


def test_run_fallback_returns_immediately_when_main_pid_is_gone(monkeypatch, capsys):
    """主进程已退出 ⇒ 立即收工（退出码 0），**不**去轮询就绪标记。"""
    mod = _load_script_module()
    monkeypatch.setenv("MAINPID", str(_dead_pid()))

    def _boom(*args, **kwargs):  # pragma: no cover - 调用即失败
        raise AssertionError("主进程都没了，不该等就绪标记")

    monkeypatch.setattr(mod, "poll_ready", _boom)
    rc = mod._run_fallback(
        app_id="", app_secret="", home_channel="", name="demo", icon="", platforms=[]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert "已退出" in captured.out
