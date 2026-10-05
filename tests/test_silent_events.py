"""F7 单测 · Unit tests for silent-ignore of unimplemented platform events.

背景 · Background:
  飞书 App 后台订阅了若干本网关**不处理**的事件（``im.message.message_read_v1`` /
  ``im.chat.access_event.bot_p2p_chat_entered_v1`` Ω）。lark_oapi 的 WS 客户端
  收到未注册处理器的事件 ⇒ ``dispatcher_handler._do_without_validation()`` 抛
  ``EventException`` ⇒ ``ws/client.py`` 打 ``logger.error("handle message failed …")``。
  实测某实例单日 **1220 条** ERROR ⇒ 真问题被淹没。

被测行为 · Behaviour under test（``docs/design/message-reliability.md`` 附录 §三 · F7）:
  A. 接线前：未注册事件**照旧抛 EventException**（基线，防「本来就是静默的」误判）
  B. 接线后：**清单内**事件 ⇒ 静默返回 ``None``，**不再抛**
  C. 接线后：**清单外**事件 ⇒ **照旧抛**（本层**不掩盖真问题**）
  D. 已有**真实处理器**的事件 ⇒ **绝不覆盖**（先注册者赢）
  E. 开关关掉 ⇒ 整层摘除（回到接线前）
  F. 清单可配（``gateway.silent_events.types``）＋ 归一化（去重 / 去空 / 去 ``p2.`` 前缀）
  G. 失败语义 fail-open：handler 结构不符 ⇒ 返回 ``[]``，**不抛异常**
  H. 接线点源码断言：``run_feishu.py`` 在构建 handler **之后**调用 ``install``

⚠️ 本文件用**真实** lark_oapi 构建 handler 并走**真实**分发路径
   （``_do_without_validation``）——不是替身、不是源码字面量断言，
   因为被测的正是「第三方分发器遇到静默接收器时的行为」。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
import yaml
from lark_oapi.core.exception import EventException
from lark_oapi.event.dispatcher_handler import EventDispatcherHandler

from shepherd.gateway import silent_events

RUN_FEISHU = Path(__file__).resolve().parents[1] / "src/shepherd/gateway/run_feishu.py"

#: 默认清单里的一个类型（= 实测会刷屏的那类）
LISTED = "im.message.message_read_v1"
#: 默认清单里**没有**的类型（用来证明「不掩盖真问题」）
UNLISTED = "im.chat.updated_v1"
#: 网关**真的**注册了处理器的类型（用来证明「绝不覆盖」）
REAL = "im.message.receive_v1"


def _payload(event_type: str) -> bytes:
    """构造一个 p2 事件帧（形状照 lark_oapi 的 ``EventContext``）。

    返回 **bytes** —— WS 客户端丢给分发器的就是帧原始字节（``payload.decode``）。
    """
    return json.dumps(
        {
            "schema": "2.0",
            "header": {
                "event_id": "evt-f7-test",
                "token": "",
                "create_time": "1",
                "event_type": event_type,
                "tenant_key": "tenant-test",
                "app_id": "cli-test",
            },
            "event": {"_f7": "本层不消费任何字段"},
        }
    ).encode("utf-8")


def _handler(on_msg=None):
    builder = EventDispatcherHandler.builder("", "")
    if on_msg is not None:
        builder = builder.register_p2_im_message_receive_v1(on_msg)
    return builder.build()


def _dispatch(handler, event_type: str):
    """走 lark_oapi 的**真实**分发入口（跨版本取方法名）。

    新版 SDK 是 ``_do_without_validation``，旧版是 ``do_without_validation``；
    两个版本的 ``EventException("processor not found, …")`` 语义一致 ——
    WS 客户端正是从这个入口拿异常、再打成 ``logger.error``。
    """
    entry = getattr(handler, "_do_without_validation", None) or handler.do_without_validation
    return entry(_payload(event_type))


@pytest.fixture
def isolated_home(monkeypatch, tmp_path):
    """把实例配置根指到临时目录 —— 绝不读生产 ``~/.shepherd``。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    return tmp_path


def _write_shared(home: Path, types: list) -> None:
    (home / "shared.yaml").write_text(
        yaml.safe_dump({"gateway": {"silent_events": {"types": types}}}),
        encoding="utf-8",
    )


# ── A / B / C ────────────────────────────────────────────────────────────

def test_a_unregistered_event_raises_before_wiring():
    """基线：没接静默层时，未注册事件**必须**抛 —— 否则下面几条断言没有意义。"""
    handler = _handler()
    with pytest.raises(EventException) as ei:
        _dispatch(handler, LISTED)
    assert "processor not found" in str(ei.value)


def test_bc_installed_swallows_listed_only(isolated_home):
    """B + C：清单内静默、清单外照旧抛。"""
    handler = _handler()

    installed = silent_events.install(handler, "")

    assert LISTED in installed, f"默认清单应含 {LISTED}，实得 {installed}"
    # B: 清单内 ⇒ 静默返回 None
    assert _dispatch(handler, LISTED) is None
    # C: 清单外 ⇒ 照旧抛（不掩盖真问题）
    with pytest.raises(EventException):
        _dispatch(handler, UNLISTED)


def test_both_default_types_are_silent(isolated_home):
    """两个实测刷屏的类型都应在默认清单里。"""
    handler = _handler()
    silent_events.install(handler, "")

    for event_type in (
        "im.chat.access_event.bot_p2p_chat_entered_v1",
        "im.message.message_read_v1",
    ):
        assert _dispatch(handler, event_type) is None


def test_reaction_events_are_silent_by_default(isolated_home):
    """表情回应事件也必须在默认清单里（网关只**发**表情，从不消费别人的）。

    实证：生产日志 `[Lark] [ERROR] handle message failed, … err: processor not
    found, type: im.message.reaction.created_v1 / deleted_v1` —— 良性事件被记成
    ERROR。判据：这两类事件接线后**静默**，且接线前**确实**没有处理器（不是空转）。
    """
    reaction_types = (
        "im.message.reaction.created_v1",
        "im.message.reaction.deleted_v1",
    )

    # 接线前：确实抛（= 生产那条 ERROR 是真的，本次是补清单而不是重复接线）
    for event_type in reaction_types:
        with pytest.raises(EventException) as ei:
            _dispatch(_handler(), event_type)
        assert "processor not found" in str(ei.value)

    handler = _handler()
    installed = silent_events.install(handler, "")
    for event_type in reaction_types:
        assert event_type in installed, f"默认清单应含 {event_type}，实得 {installed}"
        assert _dispatch(handler, event_type) is None


def test_default_list_and_fallback_list_agree(isolated_home):
    """默认清单（config_loader）与兜底清单（`_FALLBACK_TYPES`）同增同减。

    兜底那份只在「配置整层读不到」时生效 —— 两份漂移 = 同一类事件在两种环境下
    行为不同（一份静默、一份 ERROR），正是本层要消灭的不一致。
    """
    assert silent_events.silent_types("") == silent_events._FALLBACK_TYPES


# ── D ────────────────────────────────────────────────────────────────────

def test_d_real_processor_is_never_overwritten(isolated_home):
    """D：真实处理器不退化为静默器 —— 事件照旧被**处理**。"""
    _write_shared(isolated_home, [REAL, LISTED])  # 故意把真实处理器的事件也列进清单
    calls: list = []
    handler = _handler(on_msg=lambda data: calls.append(data))

    installed = silent_events.install(handler, "")

    assert REAL not in installed, "已有真实处理器的事件不得被静默器覆盖"
    assert installed == [LISTED]

    _dispatch(handler, REAL)
    assert len(calls) == 1, "真实处理器必须仍然收到事件"
    # 清单里那个真·未实现的类型仍然静默
    assert _dispatch(handler, LISTED) is None


def test_install_is_idempotent(isolated_home):
    """重复接线：第二次不再重复挂（返回「本次新挂」= 空），行为仍静默。"""
    handler = _handler()
    first = silent_events.install(handler, "")
    second = silent_events.install(handler, "")

    assert first, "第一次应挂上默认清单"
    assert second == [], "第二次没有新挂的（幂等）"
    assert isinstance(handler._processorMap[f"p2.{LISTED}"], silent_events.SilentEventProcessor)
    assert _dispatch(handler, LISTED) is None


# ── E ────────────────────────────────────────────────────────────────────

def test_e_flag_off_removes_the_whole_layer(isolated_home):
    """E：开关关掉 ⇒ 回到接线前（全部照旧抛）。"""
    (isolated_home / "shared.yaml").write_text(
        yaml.safe_dump({"gateway": {"silent_events": {"enabled": False}}}),
        encoding="utf-8",
    )
    handler = _handler()

    assert silent_events.enabled("") is False
    assert silent_events.install(handler, "") == []
    with pytest.raises(EventException):
        _dispatch(handler, LISTED)


def test_per_profile_override_grays_out_one_agent(isolated_home):
    """灰度：Profile 层可单独关掉某个本体（实例层仍开）。"""
    profile_dir = isolated_home / "profiles" / "some-agent"
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(
        yaml.safe_dump({"gateway": {"silent_events": {"enabled": False}}}),
        encoding="utf-8",
    )

    assert silent_events.enabled("") is True
    assert silent_events.enabled("some-agent") is False


# ── F ────────────────────────────────────────────────────────────────────

def test_f_types_are_configurable(isolated_home):
    """F：清单来自配置 —— 改配置即改行为，不用改代码。"""
    _write_shared(isolated_home, [UNLISTED])
    handler = _handler()

    installed = silent_events.install(handler, "")

    assert installed == [UNLISTED]
    assert _dispatch(handler, UNLISTED) is None
    # 清单里没写的（原默认项）⇒ 照旧抛
    with pytest.raises(EventException):
        _dispatch(handler, LISTED)


@pytest.mark.parametrize(
    "raw,expected",
    [
        (["a", "a", "b"], ("a", "b")),                        # 去重
        (["a", "", "  ", "b"], ("a", "b")),                   # 去空
        (["p2.a", "b"], ("a", "b")),                          # 去 p2. 前缀
        ("a\nb\n", ("a", "b")),                               # 字符串多行
        ("a, b", ("a", "b")),                                 # 字符串逗号
        (None, None),                                         # 非序列 ⇒ 兜底
        ({"a": 1}, None),                                     # dict 可迭代但非字符串序列
    ],
)
def test_f_normalize_types(raw, expected):
    got = silent_events._normalize_types(raw)
    if expected is None:
        assert got == silent_events._FALLBACK_TYPES
    else:
        assert got == expected


# ── G ────────────────────────────────────────────────────────────────────

def test_g_fail_open_when_handler_shape_is_unexpected(isolated_home):
    """G：handler 结构不符 ⇒ 返回 []，**不抛**（接线失败只降级）。"""
    class _NoMap:
        pass

    assert silent_events.install(_NoMap(), "") == []


def test_g_fail_open_when_config_is_broken(isolated_home, monkeypatch):
    """G：配置读取整个炸掉 ⇒ 按「关」处理（照旧 ERROR，而不是吞事件）。"""
    import shepherd.config_loader as cl

    def _boom(*_a, **_k):
        raise RuntimeError("config exploded")

    monkeypatch.setattr(cl, "load_feature_flag", _boom)
    assert silent_events.enabled("") is False
    assert silent_events.install(_handler(), "") == []


# ── H ────────────────────────────────────────────────────────────────────

def test_h_run_feishu_wires_install_after_handler_build():
    """H：``run_feishu.py`` 必须在**构建 handler 之后**接线（源码断言）。

    该模块级有重依赖（LLM / MemoryGate / WS Client），import 会超时，
    所以这里做 AST 断言，与 ``test_run_feishu_card_action.py`` 同款。
    """
    tree = ast.parse(RUN_FEISHU.read_text(encoding="utf-8"))

    # 锚定 **handler 构建点** —— `handler = (...).build()`。
    # 不能取「任意 `.build()` 的最后一个」：`run_feishu.py` 里 handler 之后还有别处
    # 调用 `.build()`（牧笛接线归工厂后新增 `run_feishu.py:4393 _flute_entry.build(...)`），
    # 取最后一个会把「另一个对象的构建点」误当成 handler，判出接线顺序反了 ——
    # 被锚定对象变了、被断言的语义（先建 handler 再接线）没变。
    build_line = install_line = None
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr == "build"
            and any(isinstance(t, ast.Name) and t.id == "handler" for t in node.targets)
        ):
            build_line = node.value.lineno
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute):
            continue
        if func.attr == "install":
            owner = func.value
            if isinstance(owner, ast.Name) and owner.id == "silent_events":
                install_line = node.lineno

    assert build_line is not None, "找不到 handler 构建点"
    assert install_line is not None, "找不到 silent_events.install(...) 接线点"
    assert install_line > build_line, "接线必须在 handler 构建之后"

    source = RUN_FEISHU.read_text(encoding="utf-8")
    assert "from shepherd.gateway import silent_events" in source
    assert "silent_events.install(handler, PROFILE)" in source
