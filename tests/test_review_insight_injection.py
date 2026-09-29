"""复盘产物回注上下文 — 定向测试（学习复盘的结论 ⇒ 智能体上下文）.

卡片三项要求逐条落测：

① **实测可回注**：复盘产生结论 ⇒ 上下文里能看到这些条目（注入块原文）
② **条数受限**：只回注 Top N —— 超出部分**不进**上下文（留痕里能看见被截断）
③ **走既有通道 + 留痕**：边界标记存在、注入块原文可回放、收件箱行可查
   （注入什么 / 多少条 / 来源）
另测：可开关（``inject_insights=false`` ⇒ 整段不产出）与既有 ``inject.*`` 不回归。
"""

from __future__ import annotations

import ast
import asyncio
import os
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from shepherd.gateway import learning_task as lt
from shepherd.gateway import review_insight_inbox as ri
from shepherd.learning import curator_reflector as cr
from shepherd.learning.curator_reflector import ReflectionReport, SessionPattern
from shepherd.locales import LocaleManager

REPO = Path(__file__).resolve().parents[1]
RUN_FEISHU = REPO / "src/shepherd/gateway/run_feishu.py"
SOURCE = RUN_FEISHU.read_text(encoding="utf-8")
TREE = ast.parse(SOURCE)

#: 回注生产者 + 开关（从 run_feishu 源码提取，避免拉起模块级 WS 依赖）
PRODUCER_NAMES = (
    "_REVIEW_INJECT_FLAG",
    "_REVIEW_INJECT_TOP_N_KEY",
    "_REVIEW_INJECT_TOP_N_DEFAULT",
    "_REVIEW_ITEM_TEXT_LIMIT",
    "_review_inject_settings",
    "_build_review_insight_injection",
)
#: 既有注入块骨架（边界标记 + 成块函数）
BLOCK_NAMES = (
    "_INJECT_MARKER_OPEN_FALLBACK",
    "_INJECT_MARKER_CLOSE_FALLBACK",
    "_inject_markers",
    "_inject_channel_note",
    "_build_injected_block",
)
INJECT_PREFIX = "inject."


# ═══════════════════════════════════════════════════════════
# 源码提取（与既有注入审计测试同款手法）
# ═══════════════════════════════════════════════════════════

def _nodes(*names):
    found = []
    for name in names:
        node = next(
            (
                n
                for n in TREE.body
                if (
                    isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and n.name == name
                )
                or (
                    isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == name for t in n.targets)
                )
            ),
            None,
        )
        if node is None:
            raise NameError(f"{name} not found in {RUN_FEISHU}")
        found.append(node)
    return found


def _load(*names, extra_ns=None):
    body = _nodes(*names)
    ns = {"print": print, **(extra_ns or {})}
    exec(compile(ast.Module(body=body, type_ignores=[]), "<rf:review>", "exec"), ns)
    return ns


def _module_func(name: str) -> ast.AST:
    return _nodes(name)[0]


def _locale_keys(node: ast.AST) -> set[str]:
    """``t("key", …)`` 的键字面量（与注入审计同一收集口径）。"""
    keys: set[str] = set()
    for c in ast.walk(node):
        if not isinstance(c, ast.Call) or not c.args:
            continue
        fn = c.func
        name = fn.id if isinstance(fn, ast.Name) else getattr(fn, "attr", "")
        if name != "t":
            continue
        first = c.args[0]
        if isinstance(first, ast.Constant) and isinstance(first.value, str):
            keys.add(first.value)
    return keys


def _producer_ns(cfg=None, *, profile: str = "agent-a", lang: str = "zh") -> dict:
    """提取回注生产者，注入 profile 配置 / 当前 profile / locale。"""
    return _load(
        *PRODUCER_NAMES,
        *BLOCK_NAMES,
        extra_ns={
            "PROFILE": profile,
            "_profile_config": {
                "deployment": {"learning_review": dict(cfg or {})}
            },
            "reporter": SimpleNamespace(locales=LocaleManager(lang)),
        },
    )


@pytest.fixture
def inbox_db(tmp_path, monkeypatch):
    """收件箱指向独立库（不碰任何真实 runtime.db）。"""
    path = str(tmp_path / "inbox-runtime.db")
    monkeypatch.setenv(ri.ENV_DB_PATH, path)
    return path


def _conclusions() -> list[dict]:
    return [
        {"kind": "contradiction", "count": 2},
        {"kind": "stale", "count": 1},
        {"kind": "suggestion", "text": "归档闲置技能"},
    ]


# ═══════════════════════════════════════════════════════════
# ① 实测：复盘结论 ⇒ 上下文里能看到（走既有注入通道，带边界标记）
# ═══════════════════════════════════════════════════════════

class TestConclusionReachesContext:

    def test_conclusions_show_up_in_the_injected_block(self, inbox_db):
        """注入块里逐条可见 + 边界标记 + 来源 —— 模型自己拿得到（核心验收）。"""
        rid = ri.deliver("agent-a", _conclusions(), source="2026-W39 · 2026-09-22T01:00:00")
        assert rid > 0
        ns = _producer_ns()
        part = ns["_build_review_insight_injection"]("agent-a", limit=3)
        assert part, "有结论 ⇒ 必须产出注入段（否则「复盘修好了也不会变聪明」）"
        block = ns["_build_injected_block"]([part])
        lm = LocaleManager("zh")
        assert block.startswith(lm.t("inject.marker_open"))
        assert block.rstrip().endswith(lm.t("inject.marker_close"))
        assert lm.t("inject.channel_note") in block
        assert "记忆矛盾 2 处" in block
        assert "1 条结论被标记过时" in block
        assert "归档闲置技能" in block
        # 来源可查：模型看到的这一段自带来源
        assert "2026-W39" in block and "2026-09-22T01:00:00" in block
        assert "不是用户发言" in block

    def test_injected_once_and_only_once(self, inbox_db):
        """取即消费：同一批结论不会在之后每条消息里重复出现（否则是噪声）。"""
        ri.deliver("agent-a", _conclusions(), source="s1")
        ns = _producer_ns()
        first = ns["_build_review_insight_injection"]("agent-a", limit=3)
        second = ns["_build_review_insight_injection"]("agent-a", limit=3)
        assert first
        assert second == ""
        assert ri.pending_count("agent-a") == 0

    def test_other_profile_conclusions_are_not_injected(self, inbox_db):
        """按 profile 取件：别人的结论不进我的上下文。"""
        ri.deliver("agent-b", _conclusions(), source="s1")
        ns = _producer_ns()
        assert ns["_build_review_insight_injection"]("agent-a", limit=3) == ""
        assert ns["_build_review_insight_injection"]("agent-b", limit=3) != ""

    def test_empty_inbox_injects_nothing(self, inbox_db):
        """没有待回注结论 ⇒ 空串（不注入、不报错）。"""
        ns = _producer_ns()
        assert ns["_build_review_insight_injection"]("agent-a", limit=3) == ""

    def test_only_latest_batch_is_injected(self, inbox_db):
        """多批堆积（两次复盘之间没人说话）⇒ 只回注最近一批；旧批留痕为「未回注」。"""
        old_id = ri.deliver("agent-a", [{"kind": "suggestion", "text": "旧建议"}], source="old")
        new_id = ri.deliver("agent-a", [{"kind": "suggestion", "text": "新建议"}], source="new")
        ns = _producer_ns()
        part = ns["_build_review_insight_injection"]("agent-a", limit=3)
        assert "新建议" in part
        assert "旧建议" not in part
        assert ri.lookup(old_id)["shown_count"] == 0
        assert ri.lookup(old_id)["consumed_at"] is not None
        assert ri.lookup(new_id)["shown_count"] == 1


# ═══════════════════════════════════════════════════════════
# ② 条数受限：Top N 生效，超出部分不进上下文（且留痕可证）
# ═══════════════════════════════════════════════════════════

class TestTopNBound:

    def test_only_top_n_items_enter_the_context(self, inbox_db):
        """5 条结论 + Top N=2 ⇒ 只有 2 条进上下文，其余 3 条**不在**注入段里。"""
        items = [{"kind": "suggestion", "text": f"建议{i}"} for i in range(5)]
        rid = ri.deliver("agent-a", items, source="2026-W39")
        ns = _producer_ns({"inject_top_n": 2})
        limit = ns["_review_inject_settings"]()[1]
        assert limit == 2
        part = ns["_build_review_insight_injection"]("agent-a", limit=limit)
        assert "建议0" in part and "建议1" in part
        for dropped in ("建议2", "建议3", "建议4"):
            assert dropped not in part, "超出 Top N 的条目不得进上下文"
        # 条数证据写在注入段里：回注 2 条 / 该轮共 5 条
        assert "2 条" in part and "5 条结论" in part
        # 留痕证据：收件箱记着「产出 5 条、实际回注 2 条」
        row = ri.lookup(rid)
        assert row["item_count"] == 5
        assert row["shown_count"] == 2
        assert len(row["items"]) == 5

    def test_default_top_n_is_three(self, inbox_db):
        """缺省 Top N = 3（卡片口径），且配置可改。"""
        ns = _producer_ns()
        assert ns["_review_inject_settings"]() == (True, 3)
        ns2 = _producer_ns({"inject_top_n": 1})
        assert ns2["_review_inject_settings"]() == (True, 1)

    def test_bad_config_falls_back_to_defaults(self, inbox_db):
        """配置读不到 / 取值非法 ⇒ 按缺省（不因配置错误丢功能）。"""
        assert _producer_ns({"inject_top_n": "bad"})["_review_inject_settings"]() == (True, 3)
        assert _producer_ns({"inject_top_n": 0})["_review_inject_settings"]() == (True, 3)
        empty = _load(
            *PRODUCER_NAMES,
            *BLOCK_NAMES,
            extra_ns={"reporter": SimpleNamespace(locales=LocaleManager("zh"))},
        )
        assert empty["_review_inject_settings"]() == (True, 3)

    def test_batch_is_bounded_at_write_time(self, inbox_db):
        """落库侧同样有界（一批结论不该无限长），且**只收结论**（指标不进收件箱）。"""
        items = [{"kind": "suggestion", "text": f"s{i}"} for i in range(ri.MAX_ITEMS + 5)]
        items.append({"kind": "metric", "count": 99})
        rid = ri.deliver("agent-a", items, source="s1")
        row = ri.lookup(rid)
        assert row["item_count"] == ri.MAX_ITEMS
        assert all(i["kind"] == "suggestion" for i in row["items"])


# ═══════════════════════════════════════════════════════════
# ③ 留痕：注入什么 / 多少条 / 来源 必须可查
# ═══════════════════════════════════════════════════════════

class TestAuditTrail:

    def test_inbox_row_records_what_when_and_source(self, inbox_db):
        """收件箱行 = 复盘产出全量 + 回注条数 + 来源 + 回注时刻，四项可查。"""
        rid = ri.deliver("agent-a", _conclusions(), source="2026-W39 · 2026-09-22T01:00:00")
        ns = _producer_ns()
        before = ri.lookup(rid)
        assert before["consumed_at"] is None and before["shown_count"] == 0
        ns["_build_review_insight_injection"]("agent-a", limit=2)
        after = ri.lookup(rid)
        assert after["consumed_at"] is not None
        assert after["shown_count"] == 2
        assert after["source"] == "2026-W39 · 2026-09-22T01:00:00"
        assert [i["kind"] for i in after["items"]] == [
            "contradiction", "stale", "suggestion",
        ]

    def test_injection_audit_tag_marks_the_review_source(self):
        """注入审计的 tag 里带 ``review`` —— 审计里可筛「哪一轮注入了复盘结论」。"""
        fn = _module_func("_process_message")
        calls = [
            c
            for c in ast.walk(fn)
            if isinstance(c, ast.Call) and getattr(c.func, "id", "") == "_injection_audit"
        ]
        assert len(calls) == 1, "注入留痕必须只有一个入口（先成块再审计）"
        tag = ast.unparse(calls[0].args[2]).replace(" ", "")
        assert "join(_tags)" in tag
        assert "','" in tag or '","' in tag
        tags_decl = next(
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "_tags" for t in n.targets)
        )
        source = ast.unparse(tags_decl).replace('"', "'")
        assert "'review'" in source and "'quote'" in source
        assert "_review_part" in source

    def test_review_part_joins_the_single_injection_entry(self):
        """回注段走 ``prefix_parts`` ⇒ 唯一样式入口（不另造第二套注入机制）。"""
        fn = _module_func("_process_message")
        appended = {
            ast.unparse(c.args[0])
            for c in ast.walk(fn)
            if isinstance(c, ast.Call)
            and isinstance(c.func, ast.Attribute)
            and c.func.attr == "append"
            and isinstance(c.func.value, ast.Name)
            and c.func.value.id == "prefix_parts"
            and c.args
        }
        assert "_review_part" in appended
        assert "_build_review_insight_injection" in SOURCE

    def test_producer_only_speaks_the_inject_namespace(self):
        """回注文案只引用 ``inject.*``（不得复用给人看的 ``commands.*``）。"""
        keys = _locale_keys(_module_func("_build_review_insight_injection"))
        assert keys, "回注段必须引用 inject.* 文案"
        assert all(k.startswith(INJECT_PREFIX) for k in keys), sorted(keys)
        assert {
            "inject.review_insight_header",
            "inject.review_item_contradiction",
            "inject.review_item_stale",
            "inject.review_item_suggestion",
            "inject.review_insight_footer",
        } <= keys


# ═══════════════════════════════════════════════════════════
# 可开关：inject_insights=false ⇒ 整段不产出
# ═══════════════════════════════════════════════════════════

class TestSwitch:

    def test_off_switch_reports_disabled(self, inbox_db):
        ns = _producer_ns({"inject_insights": False})
        enabled, top_n = ns["_review_inject_settings"]()
        assert enabled is False and top_n == 3

    def test_process_message_skips_producer_when_disabled(self):
        """``_process_message`` 里回注段由开关短路（关掉即回到接线前）。"""
        fn = _module_func("_process_message")
        guard = next(
            n
            for n in ast.walk(fn)
            if isinstance(n, ast.Assign)
            and any(isinstance(t, ast.Name) and t.id == "_review_part" for t in n.targets)
        )
        source = ast.unparse(guard)
        assert "_review_enabled" in source
        assert "_build_review_insight_injection" in source

    def test_unreadable_config_keeps_the_feature_on(self):
        """配置读取抛异常 ⇒ 按「开」处理（旁路功能的默认纪律：不因配置错误丢功能）。"""
        class _Boom(dict):
            def get(self, *args, **kwargs):  # noqa: D401 - 刻意抛
                raise RuntimeError("config down")

        ns = _load(
            *PRODUCER_NAMES,
            *BLOCK_NAMES,
            extra_ns={
                "reporter": SimpleNamespace(locales=LocaleManager("zh")),
                "_profile_config": _Boom(),
            },
        )
        assert ns["_review_inject_settings"]() == (True, 3)


# ═══════════════════════════════════════════════════════════
# 不回归：既有 inject.* 形态逐字不变
# ═══════════════════════════════════════════════════════════

class TestNoRegression:

    def test_existing_block_shape_is_verbatim(self, inbox_db):
        """没有回注段时，注入块 = 原有形态（标记 + 说明 + 既有正文 + 标记）。"""
        extra = {
            "flow_db": SimpleNamespace(
                get_story_opt=lambda sid: SimpleNamespace(id=sid, status="in_progress")
            ),
            "reporter": SimpleNamespace(locales=LocaleManager("zh")),
        }
        ns = _load("_build_story_bound_injection", *BLOCK_NAMES, extra_ns=extra)
        lm = LocaleManager("zh")
        fact = ns["_build_story_bound_injection"]("story-abc12345")
        block = ns["_build_injected_block"]([fact])
        expected = (
            f"{lm.t('inject.marker_open')}\n"
            f"{lm.t('inject.channel_note')}\n\n"
            f"{fact}\n"
            f"{lm.t('inject.marker_close')}"
        )
        assert block == expected
        assert "学习复盘" not in block

    def test_inject_locales_declare_the_new_keys_only(self):
        """zh/en 的 ``inject.*`` 键位同步（新键两侧都在，无单边键）。"""
        def subtree(lang: str) -> set[str]:
            import yaml

            data = yaml.safe_load(
                (REPO / f"locales/{lang}.yaml").read_text(encoding="utf-8")
            ) or {}
            from shepherd.locales import flatten_keys

            return {k for k in flatten_keys(data) if k.startswith(INJECT_PREFIX)}

        assert subtree("zh") == subtree("en")


# ═══════════════════════════════════════════════════════════
# 生产侧：复盘跑完 ⇒ 结论落进收件箱（含真人形态的端到端）
# ═══════════════════════════════════════════════════════════

def _make_runtime_db(path: str, *, days_ago: int = 7) -> str:
    """最小 runtime.db（sessions / messages / cron_run_log）。

    这里的 ``cron_run_log`` 行是**旧 cron 回路的遗迹**：新回路的会话窗口取
    持久化复盘时钟（``_seed_due_tick`` 写的 ``learning_events``），不是这一行。
    """
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id            TEXT PRIMARY KEY,
            profile_id    TEXT,
            created_at    TEXT,
            message_count INTEGER DEFAULT 0
        );
        CREATE TABLE messages (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  TEXT,
            role        TEXT,
            content     TEXT,
            turn_number INTEGER,
            created_at  TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE cron_run_log (
            id           INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id       TEXT,
            status       TEXT,
            started_at   TEXT,
            completed_at TEXT
        );
        """
    )
    stamp = (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO cron_run_log(job_id, status, started_at, completed_at)"
        " VALUES ('sys-curator', 'ok', ?, ?)",
        (stamp, stamp),
    )
    conn.commit()
    conn.close()
    return path


def _add_session(path: str, sid: str, turns: int = 2) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO sessions(id, profile_id, created_at) VALUES (?, 'agent-a', ?)",
        (sid, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
    )
    for i in range(turns):
        conn.execute(
            "INSERT INTO messages(session_id, role, content) VALUES (?, 'user', ?)",
            (sid, f"u{i}"),
        )
    conn.commit()
    conn.close()


def _seed_due_tick(path: str, profile: str = "agent-a") -> None:
    """写一条「上一轮复盘」的时钟记录（到点：interval + 1min 之前）。"""
    conn = sqlite3.connect(path)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS learning_events (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type    TEXT NOT NULL,
            profile_id    TEXT,
            summary_json  TEXT,
            created_at    TEXT DEFAULT (datetime('now', 'localtime'))
        )"""
    )
    when = (
        datetime.now() - timedelta(hours=lt.LEARNING_INTERVAL_HOURS, minutes=1)
    ).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        "INSERT INTO learning_events(event_type, profile_id, summary_json, created_at)"
        " VALUES (?, ?, '', ?)",
        (lt.REVIEW_CLOCK_EVENT, profile, when),
    )
    conn.commit()
    conn.close()


async def _drive_one_cycle(adapter, backend, skills_dir, *, store_insights=True):
    task = asyncio.create_task(
        lt.run_learning_loop(
            adapter=adapter,
            chat_id="oc_fake_chat",
            backend=backend,
            skills_dir=skills_dir,
            profile_id="agent-a",
            interval_hours=lt.LEARNING_INTERVAL_HOURS,
            store_insights=store_insights,
        )
    )
    await asyncio.sleep(0.8)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass


@pytest.fixture
def loop_env(tmp_path, monkeypatch, inbox_db):
    """独立 runtime.db + 到点时钟 + 桩复盘器（返回有结论的报告）。"""
    path = _make_runtime_db(str(tmp_path / "runtime.db"))
    monkeypatch.setattr(lt, "RUNTIME_DB_PATH", path)
    lt._LAST_TICK_IN_PROCESS.clear()
    _seed_due_tick(path)
    for i in range(3):  # 触发阈值：有新会话
        _add_session(path, f"s-{i}")

    holder: dict[str, ReflectionReport] = {}

    class _StubCurator:
        def __init__(self, **kwargs):
            pass

        async def reflect(self, **kwargs):
            return holder["report"]

    monkeypatch.setattr(cr, "CuratorReflector", _StubCurator)
    holder["report"] = ReflectionReport(
        profile_id="agent-a",
        period="2026-W39",
        generated_at="2026-09-22T01:00:00",
        session_patterns=SessionPattern(total_sessions=3, avg_turns=2.0),
        contradictions_detected=2,
        stale_items=1,
        suggestions=["归档闲置技能"],
    )
    yield holder, path
    lt._LAST_TICK_IN_PROCESS.clear()


class TestLearningLoopDelivery:

    async def test_review_run_queues_conclusions(self, loop_env, tmp_path, inbox_db):
        """复盘跑完 ⇒ 结论进收件箱 ⇒ 下一条消息的上下文里看得见（端到端）。"""
        adapter = MagicMock()
        adapter.send_message = AsyncMock()
        await _drive_one_cycle(adapter, MagicMock(spec=[]), str(tmp_path))

        assert ri.pending_count("agent-a") == 1
        ns = _producer_ns()
        part = ns["_build_review_insight_injection"]("agent-a", limit=3)
        assert "记忆矛盾 2 处" in part
        assert "1 条结论被标记过时" in part
        assert "归档闲置技能" in part
        assert "2026-W39" in part

    async def test_off_switch_does_not_write_the_inbox(self, loop_env, tmp_path, inbox_db):
        """``store_insights=false`` ⇒ 不写收件箱（关掉即回到接线前）。"""
        adapter = MagicMock()
        adapter.send_message = AsyncMock()
        await _drive_one_cycle(
            adapter, MagicMock(spec=[]), str(tmp_path), store_insights=False
        )
        assert ri.pending_count("agent-a") == 0
        assert _producer_ns()["_build_review_insight_injection"]("agent-a", limit=3) == ""

    def test_metrics_are_not_conclusions(self):
        """指标（会话数 / 平均轮次 / 技能正常数）不进结论列表 —— 只留三类结论。"""
        report = ReflectionReport(
            profile_id="agent-a",
            session_patterns=SessionPattern(total_sessions=9, avg_turns=4.2),
            contradictions_detected=2,
            stale_items=1,
            suggestions=["建议甲"],
        )
        items = lt.review_conclusion_items(report)
        assert [i["kind"] for i in items] == ["contradiction", "stale", "suggestion"]
        assert items[0] == {"kind": "contradiction", "count": 2}
        assert items[2] == {"kind": "suggestion", "text": "建议甲"}
        # 数字（9 次会话 / 4.2 轮）一个都不许出现在结论里
        assert not any("9" in str(i) or "4.2" in str(i) for i in items)

    def test_clean_report_produces_no_conclusions(self):
        """没有问题的一轮 ⇒ 没有结论 ⇒ 不写收件箱、不打扰（沉默即无事）。"""
        assert lt.review_conclusion_items(None) == []
        assert lt.review_conclusion_items(ReflectionReport(profile_id="agent-a")) == []

    def test_source_stamp_carries_period_and_timestamp(self):
        report = ReflectionReport(
            profile_id="agent-a",
            period="2026-W39",
            generated_at="2026-09-22T01:00:00.123456",
        )
        assert lt._insight_source(report) == "2026-W39 · 2026-09-22T01:00:00"
        assert lt._insight_source(None) == ""


# ═══════════════════════════════════════════════════════════
# 旁路纪律：读写失败都不得影响主链路
# ═══════════════════════════════════════════════════════════

class TestFailSilent:

    def test_unopenable_inbox_is_silent(self, tmp_path, monkeypatch):
        """库不可用（路径是目录）⇒ 写入 0、取件空、计数 0，**不抛异常**。"""
        monkeypatch.setenv(ri.ENV_DB_PATH, str(tmp_path))
        assert ri.deliver("agent-a", _conclusions(), source="s1") == 0
        assert ri.take_pending("agent-a", limit=3)["items"] == []
        assert ri.pending_count("agent-a") == 0
        assert ri.lookup(1) is None
        assert _producer_ns()["_build_review_insight_injection"]("agent-a", limit=3) == ""

    def test_broken_inbox_does_not_break_the_message_path(self, inbox_db, monkeypatch):
        """取件抛异常 ⇒ 注入段为空（消息照常处理）。"""
        def _boom(*args, **kwargs):
            raise sqlite3.OperationalError("db locked")

        monkeypatch.setattr(ri, "take_pending", _boom)
        assert _producer_ns()["_build_review_insight_injection"]("agent-a", limit=3) == ""

    def test_expired_batches_are_pruned_and_never_injected(self, inbox_db):
        """过期结论不再回注（陈年结论回注进上下文只会误导）。"""
        rid = ri.deliver(
            "agent-a",
            _conclusions(),
            source="old",
            now=time.time() - ri.TTL_SECONDS - 60,
        )
        ri.prune(force=True)
        assert ri.lookup(rid) is None
        assert _producer_ns()["_build_review_insight_injection"]("agent-a", limit=3) == ""

    def test_bad_batch_is_not_stored(self, inbox_db):
        """全是不合法条目（指标 / 空建议）⇒ 不落库。"""
        assert ri.deliver("agent-a", [{"kind": "metric", "count": 3}]) == 0
        assert ri.deliver("agent-a", [{"kind": "suggestion", "text": "  "}]) == 0
        assert ri.deliver("", _conclusions()) == 0
        assert ri.pending_count("agent-a") == 0


# ═══════════════════════════════════════════════════════════
# 🔁 入队去重：同一结论不重复入队（否则每 6h 把同一句话塞回上下文）
# ═══════════════════════════════════════════════════════════
#
# 实测生产：`review_insight_inbox` 里 5 行 `items_json` **完全相同**（每 6h 一行），
# 同一句「闲置技能建议归档」至少回注进上下文 2 次，后面还排着 3 条。
# 判据：按**内容指纹**（profile + kind + 正文）去重 —— 已存在 ⇒ 不重复入队，
# 日志记 `duplicate`；内容变了 ⇒ 指纹变了 ⇒ 照常入队。

def _inbox_rows() -> int:
    """收件箱行数（库路径与 deliver 同源：``ri.ENV_DB_PATH``）。"""
    conn = sqlite3.connect(os.environ[ri.ENV_DB_PATH])
    try:
        return int(
            conn.execute("SELECT COUNT(*) FROM review_insight_inbox").fetchone()[0]
        )
    except sqlite3.OperationalError:      # 还没建表 = 零行
        return 0
    finally:
        conn.close()


class TestInboxDedup:

    def test_same_batch_is_not_queued_twice(self, inbox_db):
        """🔴 同一批结论再来一次 ⇒ 不入队（行数不增），返回值 0。"""
        first = ri.deliver("agent-a", _conclusions(), source="第一轮")
        assert first > 0
        assert _inbox_rows() == 1

        assert ri.deliver("agent-a", _conclusions(), source="第二轮") == 0
        assert _inbox_rows() == 1
        assert ri.pending_count("agent-a") == 1

    def test_duplicate_count_is_the_same_judgement(self, inbox_db):
        """``duplicate_count`` 与 deliver 同一判据：3 条全重 / 新批次 0 条。"""
        ri.deliver("agent-a", _conclusions(), source="s1")
        assert ri.duplicate_count("agent-a", _conclusions()) == 3
        assert ri.duplicate_count(
            "agent-a", [{"kind": "suggestion", "text": "另一条建议"}]
        ) == 0

    def test_consumed_conclusion_is_still_deduplicated(self, inbox_db):
        """**已回注过**的结论也不许再入队 —— 回注两次就是重复打扰。"""
        ri.deliver("agent-a", _conclusions(), source="s1")
        taken = ri.take_pending("agent-a", limit=3)
        assert taken["total"] == 3
        assert ri.pending_count("agent-a") == 0

        assert ri.deliver("agent-a", _conclusions(), source="s2") == 0
        assert ri.pending_count("agent-a") == 0
        assert _inbox_rows() == 1

    def test_changed_content_is_queued_again(self, inbox_db):
        """内容变了 ⇒ 指纹变了 ⇒ **照常入队**（保留「变了就重新入队」的语义）。"""
        ri.deliver(
            "agent-a", [{"kind": "suggestion", "text": "建议归档 agent-restart"}]
        )
        changed = [{"kind": "suggestion", "text": "建议归档 agent-restart（已升级为阻塞）"}]
        assert ri.deliver("agent-a", changed) > 0
        assert _inbox_rows() == 2
        # 计数类：数字变了也是新结论
        assert ri.deliver("agent-a", [{"kind": "contradiction", "count": 2}]) > 0
        assert ri.deliver("agent-a", [{"kind": "contradiction", "count": 2}]) == 0
        assert ri.deliver("agent-a", [{"kind": "contradiction", "count": 3}]) > 0

    def test_partial_overlap_queues_only_the_new_items(self, inbox_db):
        """半重叠批次：只入队**新**条目（旧条目不再重复占位）。"""
        ri.deliver(
            "agent-a",
            [{"kind": "stale", "count": 1}, {"kind": "suggestion", "text": "甲"}],
        )
        rid = ri.deliver(
            "agent-a",
            [{"kind": "suggestion", "text": "甲"}, {"kind": "suggestion", "text": "乙"}],
        )
        assert rid > 0
        assert ri.lookup(rid)["items"] == [{"kind": "suggestion", "text": "乙"}]

    def test_fingerprint_is_profile_scoped(self, inbox_db):
        """同一句话对**另一个 Agent** 是新结论（指纹含 profile）。"""
        ri.deliver("agent-a", _conclusions())
        assert ri.deliver("agent-b", _conclusions()) > 0
        assert _inbox_rows() == 2

    def test_whitespace_differences_are_not_new_conclusions(self, inbox_db):
        """指纹用规范化后的条目：多打个空格不算新结论。"""
        ri.deliver("agent-a", [{"kind": "suggestion", "text": "归档闲置技能"}])
        assert ri.deliver(
            "agent-a", [{"kind": "suggestion", "text": "  归档闲置技能  "}]
        ) == 0


class TestSecondReviewRoundDedup:
    """判据 5（端到端）：同一批结论跑**第二轮** ⇒ 收件箱行数不增。"""

    async def test_second_round_does_not_grow_the_inbox(
        self, loop_env, tmp_path, capsys
    ):
        holder, path = loop_env
        adapter = MagicMock()
        adapter.send_message = AsyncMock()

        await _drive_one_cycle(adapter, MagicMock(spec=[]), str(tmp_path))
        capsys.readouterr()
        assert _inbox_rows() == 1
        assert ri.pending_count("agent-a") == 1

        # 第二轮：清掉本轮刚落的水位线 + 进程内时钟，重新造「到点 + 有新会话」
        conn = sqlite3.connect(path)
        conn.execute("DELETE FROM learning_events")
        conn.commit()
        conn.close()
        lt._LAST_TICK_IN_PROCESS.clear()
        _seed_due_tick(path)
        for i in range(3):
            _add_session(path, f"s-round2-{i}")

        await _drive_one_cycle(adapter, MagicMock(spec=[]), str(tmp_path))

        assert _inbox_rows() == 1, "同一批结论不得重复入队"
        assert "duplicate" in capsys.readouterr().out, "去重要留痕（日志记 duplicate）"
