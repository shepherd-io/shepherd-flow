"""remember 的装配接线 · The wiring that puts ``remember`` into the main registry.

工具有实现、有契约测试（``tests/test_remember_tool.py``）不等于**通道存在**：
2026-10-07 落地时它在 ``src/`` 内是**零注册点**（``grep create_remember_tool`` 只命中
测试），主 Agent 至今没有主动写记忆的通道。本文件钉的是**接线**这一层：

① **不设全局默认值** —— ``capabilities.remember`` 缺省 ``False``：没有哪个 Profile
   会因为代码落地而凭空多出一个写记忆的入口（灰度口径见设计文档 §4.2）
② **授予即装上** —— 打开了就真的可见、可调，且 schema 里**没有** ``agent_profile``
   （归属锁定 §3.2：模型不能替别人写）
③ **落库契约** —— 经**注册表**（``ToolRegistry.execute``，模型工具调用的同一条路径）
   写出的行：``scope='agent'`` / ``user_id IS NULL`` / ``agent_profile=<调用者>`` /
   ``tier='long_term'`` / ``decay_stopped_at`` 非空 / ``is_shared=0``
④ **两个注册表都不漂移** —— 授予态的注册表 + 审查侧自己那套注册表（
   ``gateway/review_agent.py``）都不因 ``remember`` 报漂移（条件工具的同一纪律）

库路径一律走 ``paths.get_memory_db_path()``（经 ``SHEPHERD_DB_PATH`` 钉到临时目录），
**不碰生产实例**。
"""

from __future__ import annotations

import importlib
import sqlite3

import pytest

from shepherd.config_loader import DEFAULT_CONFIG
from shepherd.tools import tool_policy as TP

AGENT = "agent-wired"
PREDICATE = "deploy_target"
CONTENT = "staging 走 k8s，生产走裸机 —— 别搞反"


# ── fixtures ────────────────────────────────────

@pytest.fixture
def memory_db(tmp_path, monkeypatch) -> str:
    """临时 ``memory.db``（钉在 ``SHEPHERD_DB_PATH`` 上）· Pinned scratch DB."""
    path = str(tmp_path / "memory.db")
    monkeypatch.setenv("SHEPHERD_DB_PATH", path)
    # 后端按库路径缓存（进程内复用）—— 每个用例用的都是新路径，但清一下更直白
    remember_mod = importlib.import_module("shepherd.tools.remember")
    remember_mod._BACKENDS_BY_PATH.clear()  # 测试隔离：不跨用例复用后端
    yield path
    remember_mod._BACKENDS_BY_PATH.clear()

def _registry(config: dict, profile: str | None = AGENT):
    """走**生产装配路径**装一次注册表（``_apply_allowed_tools``）."""
    loop = importlib.import_module("shepherd.core.loop")
    # 被测对象就是这条装配路径（生产装配的唯一入口）
    return loop._apply_allowed_tools(
        loop.build_registry(), config, profile=profile,
    )


def _names(registry) -> set[str]:
    return {str(t["name"]) for t in registry.tool_defs()}


def _remember_schema(registry) -> dict:
    schemas = [s for s in registry.get_schemas() if s["name"] == "remember"]
    assert schemas, "授予后 remember 必须出现在模型可见的 schema 里"
    return schemas[0]


def _rows(memory_db: str, where: str = "1=1", args: tuple = ()) -> list[sqlite3.Row]:
    with sqlite3.connect(memory_db) as conn:
        conn.row_factory = sqlite3.Row
        return conn.execute(
            f"SELECT * FROM memories WHERE {where} ORDER BY id", args,
        ).fetchall()


# ── ① 不设全局默认值 ────────────────────────────

def test_default_is_off_so_no_profile_gains_the_channel(memory_db):
    """缺省配置 ⇒ 工具面与接线前**逐字相同**（灰度 = 只开被点名的那个实例）。"""
    assert DEFAULT_CONFIG["capabilities"]["remember"] is False, (
        "capabilities.remember 的默认值必须是 False —— 注册能力本身不设全局默认值"
    )

    # 完全没有 capabilities 键的配置（老 Profile / 测试夹具）同样不装
    assert "remember" not in _names(_registry({}))
    # 显式空字典同理
    assert "remember" not in _names(_registry({"capabilities": {}}))
    # 显式关闭
    assert "remember" not in _names(_registry({"capabilities": {"remember": False}}))


# ── ② 授予即装上，且归属锁定 ────────────────────

def test_grant_registers_the_tool_without_an_agent_profile_parameter(memory_db):
    """授予 ⇒ 可见；schema 里没有 ``agent_profile``（§3.2 归属锁定）。"""
    registry = _registry({"capabilities": {"remember": True}})

    assert "remember" in _names(registry)
    schema = _remember_schema(registry)
    props = set(schema["input_schema"]["properties"])
    assert "agent_profile" not in props, (
        "agent_profile 不能进 input_schema —— 模型不能指定「替谁写」"
    )
    # ⚠️ 契约变更（0.9.0 M2）：add 新增三个可选参数 entities / keywords / expires_at
    # （事实关键词双通道 + 实体 + 到期时间，见 memory-retrieval-governance §7.8）。
    # 只增不改：原有四个键与归属锁定都不动。
    assert props == {
        "action", "predicate", "content", "confidence",
        "entities", "keywords", "expires_at",
    }


# ── ③ 经注册表落库：契约逐项 ────────────────────

async def test_write_through_the_registry_lands_on_the_ownership_contract(memory_db):
    """模型工具调用的**同一条路径**（``registry.execute``）写出的行必须合契约。"""
    registry = _registry({"capabilities": {"remember": True}})

    out = await registry.execute(
        "remember", {"action": "add", "predicate": PREDICATE, "content": CONTENT},
    )

    assert "已新增" in out, out
    rows = _rows(memory_db, "predicate = ?", (PREDICATE,))
    assert len(rows) == 1
    row = rows[0]
    assert row["scope"] == "agent"
    assert row["user_id"] is None
    assert row["agent_profile"] == AGENT, "归属必须是装配时的 Profile，不是模型参数"
    assert row["source"] == "agent"
    assert row["tier"] == "long_term"
    assert row["decay_stopped_at"], "锁衰减：decay_stopped_at 必须非空"
    assert row["is_shared"] == 0, "自有记忆不进共享层"
    assert row["status"] == "active"
    assert f"id={row['id']}" in out, "返回值里的 id 应与落库行一致"


async def test_second_write_archives_the_old_row_and_keeps_one_active(memory_db):
    """同一 ``predicate`` 二次写 ⇒ 旧条 archived、新条 active、active 计数不增。"""
    registry = _registry({"capabilities": {"remember": True}})

    await registry.execute(
        "remember", {"action": "add", "predicate": PREDICATE, "content": "旧结论"},
    )
    out = await registry.execute(
        "remember", {"action": "add", "predicate": PREDICATE, "content": "新结论"},
    )

    assert "已替换" in out, out
    rows = _rows(memory_db, "predicate = ?", (PREDICATE,))
    assert len(rows) == 2, "旧条留痕（归档、不物理删除）"
    assert [r["status"] for r in rows] == ["archived", "active"]
    assert rows[1]["object"] == "新结论"


async def test_long_content_is_truncated_and_the_reply_says_so(memory_db):
    """``content`` 超 500 字符 ⇒ 截断 + 返回值明说「已截断」（不静默）。"""
    registry = _registry({"capabilities": {"remember": True}})

    out = await registry.execute(
        "remember",
        {"action": "add", "predicate": "long_one", "content": "字" * 700},
    )

    assert "截断" in out, out
    rows = _rows(memory_db, "predicate = ?", ("long_one",))
    assert len(rows[0]["object"]) == 500


# ── 白名单是另一条独立的收窄轴 ──────────────────

def test_allowlist_still_decides_visibility(memory_db):
    """``capabilities.allowed_tools`` 与授予开关是两条轴：名单没点名 ⇒ 不装。"""
    with_remember = _registry({
        "capabilities": {"remember": True, "allowed_tools": ["remember", "read_file"]},
    })
    assert _names(with_remember) == {"remember", "read_file"}

    without_remember = _registry({
        "capabilities": {"remember": True, "allowed_tools": ["read_file"]},
    })
    assert "remember" not in _names(without_remember), (
        "名单里没有它 ⇒ 不装（装了也会被 restrict_to 摘掉 —— 那会留下半截声明）"
    )


def test_grant_without_a_profile_refuses_and_says_why(memory_db, capsys):
    """授予了却没有归属 ⇒ **不装**且吭声（归属不可定 ⇒ 宁缺勿错）。"""
    registry = _registry({"capabilities": {"remember": True}}, profile=None)

    assert "remember" not in _names(registry)
    err = capsys.readouterr().err
    assert "归属不可定" in err, err


# ── ④ 两个注册表都不漂移 ────────────────────────

def test_no_policy_drift_in_the_main_or_review_registry(memory_db):
    """授予态的主注册表、审查侧那套注册表、以及「第二次装配」都一声不吭。

    第二次装配是最容易漏的一半：第一次 run 里授权生效 ⇒ ``remember`` 被 import
    （声明进进程级表）；第二次 run 的基座装配没有它 ⇒ 没有 ``conditional=True``
    就是**每轮一条**漂移告警（与 ``memory`` 工具同一类噪声）。
    """
    registry = _registry({"capabilities": {"remember": True}})
    # 🔴 守卫的口径是「**全部**注册表」（见 ``tool_policy.validate`` 的 Args）：
    #    按 Profile 收窄后的可见面把默认隐藏的 dangerous 工具摘掉了
    #    （``issue_delete`` / ``story_delete``），那不是漂移 —— 但只喂收窄面就会误报。
    #    所以喂「基座装配面 ∪ 本 Profile 实际装上的」这份并集。
    base = importlib.import_module("shepherd.core.loop").build_registry()
    assert TP.validate(list(base.tool_defs()) + list(registry.tool_defs())) == []

    # 审查侧自己装配一套注册表（gateway/review_agent.py）—— 它永远没有 remember
    from shepherd.tools.memory import create_memory_tool
    from shepherd.tools.registry import ToolRegistry
    from shepherd.tools.skill_manage import create_skill_manage_tool

    review = ToolRegistry()
    review.register(create_memory_tool(lambda: None))
    review.register(create_skill_manage_tool(lambda: None))
    review_problems = TP.validate(review.tool_defs())
    assert not [p for p in review_problems if "remember" in p], (
        f"审查侧注册表不该因 remember 报漂移: {review_problems}"
    )

    # 第二次装配（声明已在进程表里）：基座注册表没有 remember，但必须不报
    _registry({"capabilities": {}})
    second = _registry({"capabilities": {}})
    assert TP.validate(list(base.tool_defs()) + list(second.tool_defs())) == []
