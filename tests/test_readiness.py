"""启动就绪播报 · `shepherd.readiness` + 兜底脚本 + 网关接线

守四件事（每条都能失败）：

1. **就绪判据** —— 全部平台到齐才算就绪；信号可重复到达但不双发。
2. **标记文件** —— 原子写 / 读回 / 新鲜度（挡上一次运行的残留）。
3. **文案** —— 就绪与超时同一套模板（locales 双基准），超时要指出**卡在哪一步**；
   飞书 SDK 那句日志的判据必须排除 `disconnected to`（同一句话的否定形态）。
4. **接线** —— 网关的就绪播报**走投递层**（不是裸 HTTP 例外那条），且发送异常
   一律吞掉（播报失败不得让网关起不来）；兜底脚本等标记、就绪就不发、超时才告警。
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from shepherd import readiness  # noqa: E402
from shepherd.locales import LocaleManager  # noqa: E402

RUN_FEISHU = ROOT / "src" / "shepherd" / "gateway" / "run_feishu.py"
SCRIPT = ROOT / "scripts" / "startup_notify.py"


# ══════════════════════════════════════════════════════════════════════
# ① 就绪判据
# ══════════════════════════════════════════════════════════════════════


def _tracker(tmp_path, platforms=("feishu", "flute"), **kw):
    return readiness.ReadinessTracker(
        profile="example-profile",
        platforms=list(platforms),
        marker_path=str(tmp_path / "gateway.ready.json"),
        start_time=1000.0,
        clock=lambda: 1009.4,
        **kw,
    )


def test_not_ready_until_every_platform_arrives(tmp_path):
    t = _tracker(tmp_path)
    assert t.is_ready is False
    assert t.mark_ready("feishu") is False
    assert t.is_ready is False, "一个平台到了就说就绪 ⇒ 谎报"
    assert t.mark_ready("flute") is True, "最后一个平台到齐 ⇒ 本次调用触发"
    assert t.is_ready is True


def test_ready_fires_exactly_once_even_if_signals_repeat(tmp_path):
    """重复信号不双发：同一平台再来一次、或整体再来一轮，都不得二次触发。"""
    fired: list[dict] = []
    t = _tracker(tmp_path, on_ready=fired.append)
    t.mark_ready("feishu")
    t.mark_ready("flute")
    for _ in range(3):  # 飞书消息重投 / 牧笛重连后的二次握手
        t.mark_ready("feishu")
        t.mark_ready("flute")
    assert len(fired) == 1
    assert fired[0]["ready"] is True


def test_unknown_platform_signal_does_not_satisfy_the_set(tmp_path):
    t = _tracker(tmp_path)
    assert t.mark_ready("cli") is False
    assert t.is_ready is False
    assert "cli" not in t.snapshot()["platforms"]


def test_no_declared_platform_never_reports_ready(tmp_path):
    """空集合 ⇒ 永不就绪（宁可不发，也不编一个「已就绪」出来）。"""
    t = _tracker(tmp_path, platforms=())
    assert t.is_ready is False
    assert t.snapshot()["ready"] is False


def test_snapshot_carries_real_state(tmp_path):
    t = _tracker(tmp_path)
    t.mark_ready("feishu")
    t.mark_ready("flute")
    snap = t.snapshot()
    json.dumps(snap)  # 必须 JSON 可序列化（它就是标记文件的内容）
    assert snap["profile"] == "example-profile"
    assert snap["pid"] == os.getpid()
    assert snap["ready"] is True
    assert snap["ready_seconds"] == 9.4
    assert snap["expected"] == ["feishu", "flute"]
    assert snap["platforms"] == {"feishu": "ready", "flute": "ready"}
    assert snap["notice_sent"] is False


def test_on_ready_exception_never_escapes(tmp_path):
    """回调炸了不许外溢 —— 就绪播报是旁路，绝不能让连接循环出事。"""
    def boom(_state):
        raise RuntimeError("boom")

    t = _tracker(tmp_path, on_ready=boom)
    t.mark_ready("feishu")
    assert t.mark_ready("flute") is True  # 不抛


def test_concurrent_signals_from_two_threads_still_fire_once(tmp_path):
    """信号来自不同线程（飞书 SDK 线程 / 牧笛连接线程）⇒ 触发仍恰好一次。"""
    fired: list[dict] = []
    t = _tracker(tmp_path, on_ready=fired.append)
    threads = [
        threading.Thread(target=lambda p=p: t.mark_ready(p))
        for p in ("feishu", "flute")
    ]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert t.is_ready is True
    assert len(fired) == 1


# ══════════════════════════════════════════════════════════════════════
# ② 标记文件
# ══════════════════════════════════════════════════════════════════════


def test_marker_roundtrip_and_garbage_tolerance(tmp_path):
    path = str(tmp_path / "m.json")
    assert readiness.read_marker(path) is None  # 不存在
    assert readiness.write_marker(path, {"ready": True, "pid": 1, "started_at": 2.0})
    assert readiness.read_marker(path) == {"ready": True, "pid": 1, "started_at": 2.0}
    Path(path).write_text("{half", encoding="utf-8")
    assert readiness.read_marker(path) is None, "半截 JSON 必须判成「没有标记」，不许抛"


def test_marker_is_written_on_construction_as_pending(tmp_path):
    """初始态也要落盘 —— 正是它让兜底脚本能区分「启动中」与「压根没有网关」。"""
    t = _tracker(tmp_path)
    snap = readiness.read_marker(t.marker_path)
    assert snap is not None and snap["ready"] is False
    assert snap["platforms"] == {"feishu": "pending", "flute": "pending"}


def test_notice_sent_flag_only_set_when_send_succeeded(tmp_path):
    t = _tracker(tmp_path)
    t.mark_ready("feishu")
    t.mark_ready("flute")
    t.note_notice_sent(False)
    assert readiness.read_marker(t.marker_path)["notice_sent"] is False
    t.note_notice_sent(True)
    assert readiness.read_marker(t.marker_path)["notice_sent"] is True


def test_freshness_rejects_stale_marker_and_dead_pid():
    now = 10_000.0
    good = {"pid": 4242, "started_at": now - 5}
    assert readiness.is_fresh_marker(
        good, now=now, pid_alive=lambda _p: True
    ) is True
    # 上一次运行的残留（超出新鲜度窗口）
    assert readiness.is_fresh_marker(
        {"pid": 4242, "started_at": now - 10_000}, now=now, pid_alive=lambda _p: True
    ) is False
    # 残留标记 + 进程已死
    assert readiness.is_fresh_marker(
        good, now=now, pid_alive=lambda _p: False
    ) is False
    assert readiness.is_fresh_marker(None, now=now) is False
    assert readiness.is_fresh_marker({"pid": "x"}, now=now) is False


def test_poll_ready_returns_on_ready_and_none_on_timeout(tmp_path):
    path = str(tmp_path / "m.json")
    assert readiness.poll_ready(path, timeout=0.0, sleep=lambda _s: None) is None

    readiness.write_marker(path, {"ready": False, "pid": 1, "started_at": 1.0})
    assert readiness.poll_ready(path, timeout=0.0, sleep=lambda _s: None) is None

    readiness.write_marker(path, {"ready": True, "pid": 1, "started_at": 1.0})
    snap = readiness.poll_ready(path, timeout=0.0, sleep=lambda _s: None)
    assert snap is not None and snap["ready"] is True


def test_poll_ready_honours_accept_filter(tmp_path):
    """别人家的标记 / 残留标记不算数（调用方用 accept 限定归属与新鲜度）."""
    path = str(tmp_path / "m.json")
    readiness.write_marker(path, {"ready": True, "profile": "other", "pid": 1})
    assert readiness.poll_ready(
        path, timeout=0.0, sleep=lambda _s: None,
        accept=lambda s: s.get("profile") == "example-profile",
    ) is None


# ══════════════════════════════════════════════════════════════════════
# ③ 文案
# ══════════════════════════════════════════════════════════════════════


def _state(**over):
    state = {
        "profile": "example-profile",
        "pid": 4321,
        "started_at": 1000.0,
        "ready": True,
        "ready_at": 1009.4,
        "ready_seconds": 9.4,
        "expected": ["feishu", "flute"],
        "platforms": {"feishu": "ready", "flute": "ready"},
        "notice_sent": True,
    }
    state.update(over)
    return state


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_ready_notice_renders_real_state_without_leftover_placeholders(lang):
    out = readiness.render_ready(_state(), LocaleManager(lang), name="Example", icon="")
    assert "{" not in out and "}" not in out, "占位符没被替换 ⇒ 文案渲染漏了参数"
    assert "example-profile" in out          # 档案
    assert "9.4s" in out                      # 头部：启动用时
    # 行首横杆用 U+2011（ASCII 的 "- " 会被渲染层换成 "•"，见 markdown_compat）
    assert "‑ 时间：1970-01-01 08:16:49" in out.replace("‑ Time: ", "‑ 时间：")
    assert "4321" not in out, "PID 不进这条消息（只留在就绪标记与超时告警里）"


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_ready_notice_keeps_the_pre_change_shape(lang):
    """用户裁定：恢复旧格式 —— 头部「已重启完成（用时）」＋ 档案/平台/时间 三行。"""
    out = readiness.render_ready(_state(), LocaleManager(lang), name="Example", icon="🐏")
    head, *lines = out.splitlines()
    if lang == "zh":
        assert head == "🐏 Example网关已重启完成（9.4s）"
        assert lines == [
            "‑ 档案：example-profile",
            "‑ 平台：飞书正常、牧笛正常",
            "‑ 时间：1970-01-01 08:16:49",
        ]
    else:
        assert head == "🐏 Example gateway restarted (9.4s)"
        assert lines == [
            "‑ Profile: example-profile",
            "‑ Platforms: Feishu OK, Flute OK",
            "‑ Time: 1970-01-01 08:16:49",
        ]


def test_ready_notice_keeps_a_literal_dash_through_the_markdown_layer():
    """线上报文层：行首必须是**横杆**，不是渲染出来的圆点（用户裁定）.

    渲染层 markdown_compat.to_post_format 会把行首 ``- `` 换成 ``•`` ⇒ 文案里必须
    写 ``\\-``。这条测试把「报文里到底是横杆还是圆点」钉死，防止哪天顺手把转义去掉。
    """
    from shepherd.gateway.markdown_compat import MarkdownCompat

    out = readiness.render_ready(_state(), LocaleManager("zh"), name="牧羊人", icon="🐏")
    blocks = MarkdownCompat().to_post_format(out)["zh_cn"]["content"][0]
    wire = "".join(b["text"] for b in blocks)
    assert "•" not in wire, "行首横杆被渲染层换成了圆点"
    assert "‑ 档案：" in wire and "‑ 平台：" in wire and "‑ 时间：" in wire


def test_ready_notice_platform_line_comes_from_the_snapshot():
    """平台一行必须**照实**说 —— 「正常」只在快照里该平台真 ready 时才出现。"""
    pending = _state(ready=False, platforms={"feishu": "ready", "flute": "pending"})
    out = readiness.render_timeout(pending, LocaleManager("zh"), limit=120)
    assert "飞书正常" in out, "已就绪的平台照快照说「正常」"
    assert "牧笛未握手" in out, "超时告警必须指出卡在哪一步"
    assert "120" in out


def test_unknown_platform_falls_back_to_generic_wording():
    state = _state(expected=["slack"], platforms={"slack": "ready"})
    out = readiness.render_ready(state, LocaleManager("zh"), name="Example")
    assert "slack已就绪" in out


def test_lark_connected_line_excludes_the_negative_form():
    """判据必须排除 `disconnected to` —— 子串包含，混淆就是「刚断线报就绪」。"""
    assert readiness.is_lark_connected_line(
        "connected to wss://example.invalid/ws/v2?fpid=1 [conn_id=2]"
    ) is True
    assert readiness.is_lark_connected_line(
        "disconnected to wss://example.invalid/ws/v2?fpid=1"
    ) is False
    assert readiness.is_lark_connected_line("receive message loop exit, err: boom") is False
    assert readiness.is_lark_connected_line("") is False


def test_lark_watcher_fires_on_the_sdk_log_line_only():
    """探针挂在 SDK 日志器上：只有那条「已连」日志能让平台就绪。"""
    import logging

    hits: list[int] = []
    watcher = readiness.LarkConnectionWatcher(lambda: hits.append(1))
    logger = logging.getLogger("LarkReadinessProbeTest")
    logger.addHandler(watcher)
    logger.setLevel(logging.INFO)
    try:
        logger.info("trying to reconnect for the 1st time")
        logger.info("disconnected to wss://example.invalid/ws/v2")
        assert hits == []
        logger.info("connected to wss://example.invalid/ws/v2 [conn_id=1]")
        assert hits == [1]
    finally:
        logger.removeHandler(watcher)


def test_process_start_time_is_in_the_past():
    started = readiness.process_start_time()
    if started is None:      # 非 Linux / 受限环境 ⇒ 有回落，不算失败
        pytest.skip("process start time unavailable on this platform")
    import time

    assert 0 < started <= time.time() + 1


# ══════════════════════════════════════════════════════════════════════
# ④ 兜底脚本
# ══════════════════════════════════════════════════════════════════════


def _load_script():
    """把兜底脚本当模块加载（它有 `__main__` 闸，import 无副作用）。"""
    spec = importlib.util.spec_from_file_location("startup_notify_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _fast_poll(monkeypatch, mod):
    """把兜底脚本的轮询换成**零等待**版（真逻辑仍走 `readiness.poll_ready`）."""
    def _poll(path, *, timeout, interval=1.0, accept=None, **_kw):
        return readiness.poll_ready(
            path, timeout=0.0, sleep=lambda _s: None, accept=accept
        )

    monkeypatch.setattr(mod, "poll_ready", _poll)


def test_fallback_stays_silent_when_the_gateway_is_ready(tmp_path, monkeypatch):
    """就绪 ⇒ **不发**（主路径已发，脚本再发就是双发）。"""
    mod = _load_script()
    marker = tmp_path / "gateway.ready.json"
    marker.write_text(
        json.dumps({
            "profile": mod.PROFILE, "pid": os.getpid(), "started_at": __import__("time").time(),
            "ready": True, "ready_seconds": 1.0, "expected": ["feishu"], "platforms": {"feishu": "ready"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "ready_marker_path", lambda _p: str(marker))
    sent: list[str] = []
    monkeypatch.setattr(mod, "_send_text", lambda text, **kw: sent.append(text) or True)
    _fast_poll(monkeypatch, mod)
    rc = mod._run_fallback(
        app_id="id", app_secret="secret", home_channel="chat", name="Example",
        icon="", platforms=["feishu", "flute"],
    )
    assert rc == 0
    assert sent == [], "主路径已发时兜底又发了一条 ⇒ 双发"


def test_fallback_sends_the_alarm_with_the_stalled_platform(tmp_path, monkeypatch, capsys):
    """未就绪 ⇒ 发**告警版**，并指出卡在哪一步（绝不发「成功」）。"""
    mod = _load_script()
    monkeypatch.setattr(mod, "ready_marker_path", lambda _p: str(tmp_path / "absent.json"))
    sent: list[str] = []
    monkeypatch.setattr(mod, "_send_text", lambda text, **kw: sent.append(text) or True)
    _fast_poll(monkeypatch, mod)
    rc = mod._run_fallback(
        app_id="id", app_secret="secret", home_channel="chat", name="Example",
        icon="", platforms=["feishu", "flute"],
    )
    assert rc == 0
    assert len(sent) == 1
    assert "超时" in sent[0]
    assert "飞书未连接" in sent[0] and "牧笛未握手" in sent[0]
    assert "已就绪" not in sent[0], "超时只能说超时，不得出现「已就绪」"


def test_fallback_alarm_reports_partial_progress_from_the_marker(tmp_path, monkeypatch):
    """网关走到一半就卡住 ⇒ 告警用标记里的**真实进展**，不写死、不猜。"""
    mod = _load_script()
    marker = tmp_path / "gateway.ready.json"
    import time as _time

    marker.write_text(
        json.dumps({
            "profile": mod.PROFILE, "pid": os.getpid(), "started_at": _time.time(),
            "ready": False, "expected": ["feishu", "flute"],
            "platforms": {"feishu": "ready", "flute": "pending"},
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(mod, "ready_marker_path", lambda _p: str(marker))
    sent: list[str] = []
    monkeypatch.setattr(mod, "_send_text", lambda text, **kw: sent.append(text) or True)
    _fast_poll(monkeypatch, mod)
    mod._run_fallback(
        app_id="id", app_secret="secret", home_channel="chat", name="Example",
        icon="", platforms=["feishu", "flute"],
    )
    assert "飞书正常" in sent[0] and "牧笛未握手" in sent[0]


def test_legacy_switch_restores_the_old_direct_send(tmp_path, monkeypatch, capsys):
    """一键回旧行为：开关打开 ⇒ 盲等 + 脚本直发（且不再等标记）。"""
    mod = _load_script()
    monkeypatch.setenv("SHEPHERD_STARTUP_NOTIFY_LEGACY", "1")
    monkeypatch.setattr(mod.time, "sleep", lambda _s: None)

    class _Resp:  # 旧路径会探一次牧笛总线，测试里不打网络
        status_code = 200

    monkeypatch.setattr(mod.requests, "get", lambda *a, **k: _Resp())
    monkeypatch.setattr(mod, "_load_profile", lambda: ("chat", "Example", "🐑", ["feishu"]))
    sent: list[str] = []
    monkeypatch.setattr(mod, "_send_text", lambda text, **kw: sent.append(text) or True)
    monkeypatch.setattr(mod, "_load_credentials", lambda: ("id", "secret"))
    assert mod.main() == 0
    assert len(sent) == 1 and "已重启完成" in sent[0]


def test_main_never_returns_nonzero(monkeypatch):
    """`ExecStartPost` 非零会让 unit 判失败 ⇒ 重启风暴；任何异常都必须吞掉。"""
    mod = _load_script()

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(mod, "_load_credentials", boom)
    assert mod.main() == 0


# ══════════════════════════════════════════════════════════════════════
# ⑤ 网关接线（AST 守门 —— 不用 import 真网关）
# ══════════════════════════════════════════════════════════════════════


def _func_src(name: str) -> str:
    import ast

    src = RUN_FEISHU.read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(src, node) or ""
    raise AssertionError(f"run_feishu.py 里找不到函数 {name}")


def test_notice_goes_through_the_delivery_layer():
    """就绪播报走**投递层**出口，不走进程退出期那条裸 HTTP 例外。"""
    body = _func_src("_announce_ready_sync")
    assert "_DELIVERY_ENGINE.deliver(" in body
    assert "KIND_FRAMEWORK_EVENT" in body
    assert "_send_home_channel_text" not in body, "裸 HTTP 例外会跳过出站身份与系统消息登记"


def test_notice_failure_is_swallowed():
    """播报失败绝不能让网关起不来：发送腿必须有 try/except，且在 finally 记账。"""
    body = _func_src("_announce_ready_sync")
    assert "except Exception" in body
    assert "note_notice_sent" in body


def test_gateway_wires_both_platform_readiness_signals():
    """两个平台都要接：飞书（SDK 日志探针）+ 牧笛（适配器握手回调）。"""
    src = RUN_FEISHU.read_text(encoding="utf-8")
    assert 'watch_lark_connection(lambda: _note_platform_ready("feishu"))' in src
    assert 'flute_adapter.on_connected(' in src
    assert 'ReadinessTracker(' in src
    assert '"feishu"] + (["flute"] if _flute_enabled else [])' in src


def test_flute_adapter_fires_the_handshake_hook():
    """适配器在 `WS confirmed`（握手帧）处触发回调 —— 与计划点名的判据同一位置。"""
    adapter = ROOT / "src" / "shepherd" / "plugins" / "platforms" / "flute" / "adapter.py"
    src = adapter.read_text(encoding="utf-8")
    confirmed = src.index('print(f"[flute] WS confirmed:')
    hook = src.index("self._note_connected()")
    assert 0 < hook - confirmed < 400, "回调必须在 `WS confirmed` 那一处（握手帧）触发"
