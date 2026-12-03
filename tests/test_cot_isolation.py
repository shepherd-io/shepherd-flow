"""CoT 运行态隔离 · 测试不许碰实例文件、不许跨用例留会话.

2026-12-03 事故复盘：没隔离 ``SHEPHERD_HOME`` 的用例用 MagicMock 冒充适配器，
``cot_create_sync().get()`` 返回 MagicMock ⇒ 被当成 cot_id 写进
``<实例>/data/feishu-cot-open.json``。此后**每次网关启动**都拿这些假 ID 去补收尾，
稳定刷 WARN 且永远收不掉（实例里实测 ``oc_test`` ×2、``oc_demo`` ×1）。

同一份全局登记表还会让后跑的用例误以为气泡还开着（``tool_start()`` 返回 True），
文本工具组就不发了 —— 表现为 ``test_status_reporter`` 的「一条消息」用例随顺序红绿。

这两条把隔离钉死：状态文件必须在临时目录、登记表每个用例从空开始。
"""

from __future__ import annotations

from pathlib import Path

from shepherd.gateway import feishu_cot as fc


def test_state_file_is_pinned_to_tmp():
    """状态文件不许落在实例数据目录（``~/.shepherd/data``）里."""
    path = fc.state_path()
    assert path, "测试期必须有一个可写状态文件路径（隔离 fixture 负责钉）"
    assert path.endswith("feishu-cot-open.json")
    instance_dir = Path.home() / ".shepherd" / "data"
    assert not Path(path).is_relative_to(instance_dir), (
        f"状态文件落进实例目录了：{path} —— 测试会污染生产孤儿收尾"
    )


def test_registry_starts_empty():
    """每个用例开始时登记表必须是空的（否则会吞掉本用例的工具行）."""
    assert fc.open_sessions() == {}
