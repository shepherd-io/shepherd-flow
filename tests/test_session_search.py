"""session_search：跨 profile 只读会话检索 · Cross-profile read-only session search.

设计 · Design: docs/design/session-and-memory.md §2.6

本文件钉三类纪律（对应卡片验收 1–5）：

① **越权** —— ``profile`` 缺省 = 调用者自己；查别人必须命中
   ``capabilities.session_search_allow``，否则**拒绝**且文案点名该键；
   拒绝时**一个字节的内容都不外泄**（同关键词在别人会话里存在也不行）
② **只读** —— 工具没有 SQL 面（``input_schema`` 里没有 ``sql`` / ``db``），
   输入文本像 SQL（语句首词 / 多语句分号）一律拒绝；连接是 ``mode=ro``
③ **裁剪** —— 单次 ≤ 50 条、content ≤ 500 字符（标「已截断」）、总输出 ≤ 8000 字符
④ **装配** —— 归属与名单闭包持有（不进 schema）；声明标 ``conditional``，
   两个注册表都不因它报漂移
⑤ **时间边界** —— 相对时间（today / yesterday / Nh / Nd / Nw）按服务器本地时区解析、
   两端含端点；解析不了的写法**报错并列出可用格式**（不得静默丢成「无过滤」）
"""

from __future__ import annotations

import asyncio
import importlib
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from shepherd.tools import session_search as SS
from shepherd.tools import tool_policy as TP
from shepherd.tools.session_search import (
    CONTENT_LIMIT,
    MAX_OUTPUT_CHARS,
    MAX_RESULTS,
    SESSION_SEARCH_TOOL_DEF_TEMPLATE,
    build_query,
    create_session_search_tool,
)

CALLER = "alpha"
OTHER = "beta"


# ── fixtures ───────────────────────────────────────────────────────────


@pytest.fixture
def runtime_db(tmp_path, monkeypatch) -> str:
    """临时 ``runtime.db``（钉 ``SHEPHERD_RUNTIME_DB_PATH``，不碰生产实例）."""
    path = str(tmp_path / "runtime.db")
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            profile_id TEXT NOT NULL,
            user_id TEXT,
            platform TEXT DEFAULT 'feishu',
            title TEXT,
            message_count INTEGER DEFAULT 0,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            updated_at TEXT DEFAULT (datetime('now', 'localtime'))
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            tool_name TEXT,
            created_at TEXT DEFAULT (datetime('now', 'localtime')),
            origin TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute(
        "INSERT INTO sessions(id, profile_id, title, created_at) VALUES (?,?,?,?)",
        ("s-alpha", CALLER, "上线复盘", "2026-12-01 10:00:00"),
    )
    conn.execute(
        "INSERT INTO sessions(id, profile_id, title, created_at) VALUES (?,?,?,?)",
        ("s-beta", OTHER, "别人的会话", "2026-12-01 11:00:00"),
    )
    conn.executemany(
        "INSERT INTO messages(session_id, role, content, created_at) VALUES (?,?,?,?)",
        [
            ("s-alpha", "user", "上线前记得备份 flow.db", "2026-12-01 10:00:01"),
            ("s-alpha", "assistant", "已备份，生产走裸机", "2026-12-01 10:00:05"),
            ("s-beta", "user", "别人的秘密：备份口令是 42", "2026-12-01 11:00:01"),
        ],
    )
    conn.commit()
    conn.close()
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", path)
    return path


def _run(tool: dict, **kwargs) -> str:
    return asyncio.run(tool["handler"](**kwargs))


# ── ① 查自己 / 越权 ────────────────────────────────────────────────────


def test_self_search_returns_profile_session_time_snippet(runtime_db):
    """验收 1：查自己 → 带 profile_id / session_id / 时间 / 片段。"""
    out = _run(create_session_search_tool(CALLER, []), query="备份")

    assert f"profile={CALLER}" in out
    assert "session=s-alpha" in out
    assert "2026-12-01 10:00:01" in out and "2026-12-01 10:00:05" in out
    assert "上线前记得备份" in out and "已备份，生产走裸机" in out
    # 别人的会话没被带进来（默认范围最小）
    assert "s-beta" not in out and "别人的秘密" not in out


def test_cross_profile_without_grant_is_refused_and_leaks_nothing(runtime_db):
    """验收 2：未授权 profile → 拒绝，说明「不在 session_search_allow 里」。"""
    out = _run(create_session_search_tool(CALLER, []), query="备份", profile=OTHER)

    assert "拒绝" in out and "session_search_allow" in out
    assert OTHER in out                      # 点名被拒的目标
    assert "别人的秘密" not in out             # 一个字节的内容都不外泄
    assert "s-beta" not in out


def test_cross_profile_with_grant_is_allowed(runtime_db):
    """名单命中 ⇒ 放行（且只放行名单里的那个 profile）。"""
    tool = create_session_search_tool(CALLER, [OTHER])
    out = _run(tool, query="备份", profile=OTHER)

    assert f"scope={OTHER}" in out
    assert "s-beta" in out and "别人的秘密" in out

    # 名单之外的第三个 profile 仍然拒绝
    refused = _run(tool, query="备份", profile="gamma")
    assert "拒绝" in refused and "gamma" in refused


def test_profile_argument_is_not_in_schema_and_wildcard_refused(runtime_db):
    """归属/名单不进 schema；profile 名不支持通配符。"""
    schema = SESSION_SEARCH_TOOL_DEF_TEMPLATE["input_schema"]
    assert set(schema["properties"]) == {
        "query", "profile", "role", "since", "until", "limit", "session_id", "mode",
    }
    # 没有 SQL / db 通道
    assert "sql" not in schema["properties"] and "db" not in schema["properties"]

    out = _run(create_session_search_tool(CALLER, [OTHER]), profile="*")
    assert "非法 profile 名" in out


def test_allow_list_shape_garbage_falls_back_to_self_only(tmp_path, monkeypatch, runtime_db):
    """形状读不懂 ⇒ 只能查自己（fail-closed），且装配处吭声。"""
    loop = importlib.import_module("shepherd.core.loop")

    assert loop._session_search_allow({"capabilities": {"session_search_allow": 5}}) == []
    assert loop._session_search_allow({}) == []
    assert loop._session_search_allow(
        {"capabilities": {"session_search_allow": ["beta", " beta ", ""]}}
    ) == ["beta", "beta"]


# ── ② 只读 ─────────────────────────────────────────────────────────────


def test_sql_text_is_refused(runtime_db):
    """验收 3：写操作 / 多语句 → 拒绝（本工具不接受 SQL 文本）。"""
    tool = create_session_search_tool(CALLER, [])

    for payload in (
        "UPDATE messages SET content='x' WHERE 1=1",
        "DELETE FROM messages",
        "DROP TABLE messages",
        "SELECT * FROM messages",
        "备份; DELETE FROM messages",
    ):
        out = _run(tool, query=payload)
        assert "❌" in out and "SQL" in out, payload


def test_natural_language_mentioning_write_word_is_fine(runtime_db):
    """句中出现写关键字不算 SQL（否则「怎么 delete 旧备份」永远查不了）。"""
    out = _run(create_session_search_tool(CALLER, []), query="怎么 delete 旧备份")
    assert "❌" not in out


def test_query_is_forced_to_join_sessions_and_bind_params():
    """强制 profile_id 过滤走 JOIN + 占位符绑定（不是字符串拼接）。"""
    sql, params = build_query(
        target=CALLER, query="备份", role="user",
        since="2026-12-01 00:00:00", until="2026-12-01 23:59:59", limit=7,
    )
    assert "JOIN sessions" in sql
    assert "s.profile_id = ?" in sql
    assert params[0] == CALLER
    assert params[-1] == 8                    # limit + 1（用于判断「还有更多」）
    assert "备份" not in sql                   # 值走占位符，不进 SQL 文本


def test_connection_is_read_only(runtime_db):
    """连接级只读：``mode=ro`` ⇒ 写不进去（不是「本模块承诺不写」）。"""
    from shepherd.tools.session_search import _query_sync

    with pytest.raises(sqlite3.OperationalError):
        _query_sync(runtime_db, "UPDATE messages SET content='x'", [], 10)


def test_invalid_filters_are_rejected(runtime_db):
    tool = create_session_search_tool(CALLER, [])
    assert "非法 role" in _run(tool, role="admin")
    assert "非法 since" in _run(tool, since="昨天")
    assert "非法 until" in _run(tool, until="2026/12/01")
    assert "limit 必须是整数" in _run(tool, limit="many")


# ── ③ 裁剪 ─────────────────────────────────────────────────────────────


def test_long_content_is_truncated_and_says_so(runtime_db):
    """验收 4：content 超 500 字符 ⇒ 截断且标注「已截断」。"""
    long_text = "备份" + "很长的内容" * 300
    conn = sqlite3.connect(runtime_db)
    conn.execute(
        "INSERT INTO messages(session_id, role, content, created_at) VALUES (?,?,?,?)",
        ("s-alpha", "user", long_text, "2026-12-02 09:00:00"),
    )
    conn.commit()
    conn.close()

    out = _run(create_session_search_tool(CALLER, []), query="很长的内容")
    assert "已截断" in out
    # 片段被裁到 CONTENT_LIMIT（+ 标注），不像原来那样整段铺开
    snippet = next(ln for ln in out.splitlines() if ln.startswith("    ")).strip()
    assert snippet.startswith("备份很长的内容")
    assert len(snippet) <= CONTENT_LIMIT + 40


def test_row_limit_is_capped_at_50_and_more_marker_appears(runtime_db):
    conn = sqlite3.connect(runtime_db)
    conn.executemany(
        "INSERT INTO messages(session_id, role, content, created_at) VALUES (?,?,?,?)",
        [("s-alpha", "user", f"批量 {i} · 巡检样本", f"2026-12-03 09:{i % 60:02d}:00") for i in range(60)],
    )
    conn.commit()
    conn.close()

    tool = create_session_search_tool(CALLER, [])
    out = _run(tool, query="巡检样本", limit=999)
    assert f"已按 {MAX_RESULTS} 条执行" in out          # limit 超上限被夹取且明说
    assert "还有更多命中" in out                         # 结果超限被截断且明说
    assert len(out) <= MAX_OUTPUT_CHARS                 # 前置提示行也计入总预算
    assert out.count("[") >= MAX_RESULTS


def test_total_output_is_capped_at_8000_chars(runtime_db):
    conn = sqlite3.connect(runtime_db)
    conn.executemany(
        "INSERT INTO messages(session_id, role, content, created_at) VALUES (?,?,?,?)",
        [
            ("s-alpha", "assistant", f"巡检 {i} " + "内容" * 200, f"2026-12-04 09:{i % 60:02d}:00")
            for i in range(40)
        ],
    )
    conn.commit()
    conn.close()

    out = _run(create_session_search_tool(CALLER, []), query="巡检", limit=50)
    assert len(out) <= MAX_OUTPUT_CHARS          # 硬上限：一个字符都不超
    assert "上限" in out and "截断" in out


# ── ④ 装配 ─────────────────────────────────────────────────────────────


def _registry(config: dict, profile: str | None = CALLER):
    loop = importlib.import_module("shepherd.core.loop")
    return loop._apply_allowed_tools(loop.build_registry(), config, profile=profile)


def _names(registry) -> set[str]:
    return {str(t["name"]) for t in registry.tool_defs()}


def test_tool_is_registered_at_assembly_without_schema_leak():
    reg = _registry({}, profile=CALLER)
    assert "session_search" in _names(reg)

    schema = next(t for t in reg.tool_defs() if t["name"] == "session_search")["input_schema"]
    assert "session_search_allow" not in schema["properties"]

    # 没有归属 ⇒ 不装（可见范围不可定，宁缺勿错）
    assert "session_search" not in _names(_registry({}, profile=None))
    assert "session_search" not in _names(_registry({}, profile="   "))


def test_allow_list_is_read_from_config_not_from_the_model():
    """配置名单进工具；模型看到的 schema 不变。"""
    cfg = {"capabilities": {"session_search_allow": [OTHER]}}
    reg = _registry(cfg)
    handler = next(t for t in reg.tool_defs() if t["name"] == "session_search")["handler"]

    import inspect

    assert inspect.signature(handler) == inspect.signature(
        create_session_search_tool(CALLER, [])["handler"]
    )


def test_allowlist_without_the_tool_does_not_install_it():
    """白名单点名了别的工具 ⇒ 不装（避免「声明落地、注册被摘」的漂移）。"""
    cfg = {"capabilities": {"allowed_tools": ["read_file"]}}
    reg = _registry(cfg)
    assert "session_search" not in _names(reg)

    cfg_named = {"capabilities": {"allowed_tools": ["read_file", "session_search"]}}
    assert "session_search" in _names(_registry(cfg_named))


def test_declaration_is_conditional_read_only():
    decl = TP.declaration("session_search")
    assert decl is not None
    assert decl.get("conditional") is True
    assert decl["actions"]["*"]["risk"] == "read_only"
    assert decl["actions"]["*"]["summary_turn"] is True


def test_no_drift_in_base_or_review_registry():
    """两个注册表都**不**因 session_search 报漂移（条件工具的同一纪律）。"""
    reg = _registry({})
    # 守卫口径 = 「**全部**注册表」（``tool_policy.validate`` 的 Args）：装配后的可见面
    # 把默认隐藏的 dangerous 工具摘掉了（``issue_delete`` / ``story_delete``），
    # 那是可见性设计、不是漂移 ⇒ 喂「基座装配面 ∪ Profile 实际装上的」这份并集。
    base = importlib.import_module("shepherd.core.loop").build_registry()
    assert TP.validate(list(base.tool_defs()) + list(reg.tool_defs())) == []

    # 审查侧自己装配一套注册表（gateway/review_agent.py）—— 它永远没有
    # session_search；条件工具标记必须让守卫不把它当漂移。
    from shepherd.tools.memory import create_memory_tool
    from shepherd.tools.registry import ToolRegistry
    from shepherd.tools.skill_manage import create_skill_manage_tool

    review = ToolRegistry()
    review.register(create_memory_tool(lambda: None))
    review.register(create_skill_manage_tool(lambda: None))
    problems = TP.validate(review.tool_defs())
    assert not [p for p in problems if "session_search" in p], problems


# ── ⑤ 时间边界（相对时间 · 失败显式化）────────────────────────────────


#: 钉死的一次「现在」（周一 10:30:45，带微秒 —— 微秒必须被截掉）
NOW = datetime(2026, 12, 28, 10, 30, 45, 123456)  # noqa: DTZ001 - 服务器本地朴素口径
SHANGHAI = ZoneInfo("Asia/Shanghai")


def _bound(value, *, end_of_day=False, now=NOW):
    return SS._time_bound(value, end_of_day=end_of_day, now=now)


def test_calendar_words_resolve_to_whole_local_days():
    """today / yesterday：since = 当天 00:00:00，until = 当天 23:59:59（含端点）。"""
    assert _bound("today") == "2026-12-28 00:00:00"
    assert _bound("today", end_of_day=True) == "2026-12-28 23:59:59"
    assert _bound("yesterday") == "2026-12-27 00:00:00"
    assert _bound("yesterday", end_of_day=True) == "2026-12-27 23:59:59"


def test_calendar_words_are_case_insensitive_and_trimmed():
    assert _bound("  TODAY  ") == "2026-12-28 00:00:00"
    assert _bound("\tYesterday\n", end_of_day=True) == "2026-12-27 23:59:59"
    assert _bound(" 7D ") == "2026-12-22 00:00:00"


def test_relative_hours_are_exact_to_the_second():
    """Nh 精确到秒（now - N 小时，截掉微秒）；since / until 取同一刻。"""
    assert _bound("24h") == "2026-12-27 10:30:45"
    assert _bound("24h", end_of_day=True) == "2026-12-27 10:30:45"
    assert _bound("1h") == "2026-12-28 09:30:45"
    assert _bound(" 1H ") == "2026-12-28 09:30:45"


def test_relative_days_and_weeks_align_to_natural_days_including_today():
    """Nd / Nw 按自然日对齐且含今天；since=Nd 与 until=Nd 不重叠也不留缝。"""
    assert _bound("7d") == "2026-12-22 00:00:00"          # 含今天的过去 7 天起点
    assert _bound("7d", end_of_day=True) == "2026-12-21 23:59:59"
    assert _bound(" 7D ") == "2026-12-22 00:00:00"
    # 1d ≡ today（since） / yesterday（until）
    assert _bound("1d") == _bound("today")
    assert _bound("1d", end_of_day=True) == _bound("yesterday", end_of_day=True)
    # 1w = 7d；2w = 14d
    assert _bound("1w") == _bound("7d") == "2026-12-22 00:00:00"
    assert _bound("2w") == "2026-12-15 00:00:00"
    assert _bound("2w", end_of_day=True) == "2026-12-14 23:59:59"
    # 相邻两格：since=7d 的前一秒正落在 until=7d 的端点上
    assert _bound("7d") > _bound("7d", end_of_day=True)


def test_relative_forms_follow_the_injected_clock_across_midnight():
    """跨日：同一写法在不同「现在」下解析到不同日期（时钟注入即验）。"""
    before = datetime(2026, 12, 28, 23, 59, 59)  # noqa: DTZ001 - 同上
    after = datetime(2026, 12, 29, 0, 0, 0)  # noqa: DTZ001
    assert SS._time_bound("today", end_of_day=False, now=before) == "2026-12-28 00:00:00"
    assert SS._time_bound("today", end_of_day=False, now=after) == "2026-12-29 00:00:00"
    assert SS._time_bound("yesterday", end_of_day=True, now=after) == "2026-12-28 23:59:59"


def test_relative_forms_resolve_in_the_given_timezone():
    """时区按传入时钟的时区解析（生产路径取服务器本地时区）。"""
    late = datetime(2026, 12, 29, 0, 30, 0, tzinfo=SHANGHAI)
    assert SS._time_bound("yesterday", end_of_day=True, now=late) == "2026-12-28 23:59:59"
    assert SS._time_bound("24h", end_of_day=False, now=late) == "2026-12-28 00:30:00"


def test_absolute_bounds_unchanged_and_impossible_dates_now_refused():
    """既有绝对写法不回归；不存在的日期 ⇒ None（不再静默当成有效过滤）。"""
    assert _bound("2026-12-01") == "2026-12-01 00:00:00"
    assert _bound("2026-12-01", end_of_day=True) == "2026-12-01 23:59:59"
    assert _bound("2026-12-01 08:30") == "2026-12-01 08:30:00"
    assert _bound("2026-12-01T08:30:15", end_of_day=True) == "2026-12-01 08:30:15"
    assert _bound("2026-02-30") is None
    assert _bound("2026-13-01") is None
    assert _bound("2026-12-01 24:00") is None


@pytest.mark.parametrize(
    "bad",
    [
        "0d", "0h", "0w",          # 0 不算时间范围
        "-1d", "-24h",             # 负号
        "1.5d", "0.5h",            # 小数
        "1m", "30s", "1y",         # 不支持的单位
        "7", "d", "d7", "7days",   # 形状不对
        "tomorrow", "昨天", "上周",  # 未知词（中文词不在契约里）
        "", "   ",                 # 空
        "2026/12/01", "2026-12-01 8:30",  # 绝对写法不合规
        "9" * 30 + "d",            # 大得离谱 ⇒ 溢出当作解析不了
    ],
)
def test_unparseable_bounds_return_none_never_silently_ignored(bad):
    assert _bound(bad) is None
    assert _bound(bad, end_of_day=True) is None


def test_invalid_relative_bounds_error_out_with_the_format_list(runtime_db):
    """失败显式化：非法 since/until ⇒ 报错 + 列可用格式，**不是**静默无过滤。"""
    tool = create_session_search_tool(CALLER, [])
    for bad in ("0d", "1m", "-1d", "1.5d", "7", "tomorrow", "2026-02-30"):
        out = _run(tool, since=bad)
        assert f"非法 since: {bad!r}" in out, out
        assert "可用格式" in out and "today" in out and "Nw" in out
        assert "hits=" not in out            # 没有偷偷执行查询
        out_until = _run(tool, until=bad)
        assert f"非法 until: {bad!r}" in out_until
        assert "hits=" not in out_until


def _insert(runtime_db: str, rows: list[tuple[str, str]]) -> None:
    """往临时库塞消息（session=s-alpha）· Insert fixture rows."""
    conn = sqlite3.connect(runtime_db)
    conn.executemany(
        "INSERT INTO messages(session_id, role, content, created_at) VALUES (?,?,?,?)",
        [("s-alpha", "user", content, stamp) for content, stamp in rows],
    )
    conn.commit()
    conn.close()


def test_since_7d_selects_the_last_seven_calendar_days_inclusive(runtime_db, monkeypatch):
    """since="7d"（相对今天含 7 天）把 7 天以内的都命中；边界日 00:00:00 含、前一秒不含。"""
    monkeypatch.setattr(SS, "_local_now", lambda: NOW)
    _insert(runtime_db, [
        ("边界内 巡检样本", "2026-12-22 00:00:00"),
        ("刚出界 巡检样本", "2026-12-21 23:59:59"),
        ("今天 巡检样本", "2026-12-28 09:00:00"),
    ])
    out = _run(create_session_search_tool(CALLER, []), query="巡检样本", since="7d")

    assert "边界内 巡检样本" in out and "今天 巡检样本" in out
    assert "刚出界 巡检样本" not in out
    assert "hits=2" in out


def test_yesterday_and_today_bracket_the_calendar_day(runtime_db, monkeypatch):
    """since=yesterday + until=yesterday ⇒ 只要昨天一整天（两端含端点）。"""
    monkeypatch.setattr(SS, "_local_now", lambda: NOW)
    _insert(runtime_db, [
        ("昨天零点 巡检样本", "2026-12-27 00:00:00"),
        ("昨天末尾 巡检样本", "2026-12-27 23:59:59"),
        ("前天末尾 巡检样本", "2026-12-26 23:59:59"),
        ("今天零点 巡检样本", "2026-12-28 00:00:00"),
    ])
    tool = create_session_search_tool(CALLER, [])

    only_yesterday = _run(tool, query="巡检样本", since="yesterday", until="yesterday")
    assert "昨天零点 巡检样本" in only_yesterday
    assert "昨天末尾 巡检样本" in only_yesterday
    assert "前天末尾 巡检样本" not in only_yesterday
    assert "今天零点 巡检样本" not in only_yesterday
    assert "hits=2" in only_yesterday

    since_today = _run(tool, query="巡检样本", since="today")
    assert "今天零点 巡检样本" in since_today
    assert "昨天末尾 巡检样本" not in since_today


def test_since_24h_is_exact_to_the_second(runtime_db, monkeypatch):
    """since="24h" 精确到秒：恰好 24 小时前（含端点）命中，早 1 秒不命中。"""
    monkeypatch.setattr(SS, "_local_now", lambda: NOW)
    _insert(runtime_db, [
        ("正好24小时 巡检样本", "2026-12-27 10:30:45"),
        ("早了1秒 巡检样本", "2026-12-27 10:30:44"),
    ])
    out = _run(create_session_search_tool(CALLER, []), query="巡检样本", since="24h")

    assert "正好24小时 巡检样本" in out
    assert "早了1秒 巡检样本" not in out
    assert "hits=1" in out


def test_description_and_schema_advertise_relative_bounds():
    """工具描述 + schema 都要告诉模型「可以直传相对时间」，并写清边界语义。"""
    desc = SESSION_SEARCH_TOOL_DEF_TEMPLATE["description"]
    for token in ("today", "yesterday", "Nh", "Nd", "Nw", "23:59:59"):
        assert token in desc, token

    props = SESSION_SEARCH_TOOL_DEF_TEMPLATE["input_schema"]["properties"]
    for key in ("since", "until"):
        for token in ("today", "yesterday", "Nh", "Nd", "Nw"):
            assert token in props[key]["description"], (key, token)
    assert "23:59:59" in props["until"]["description"]
    assert "since=7d" in props["since"]["description"]
    assert "本地时区" in props["since"]["description"]


# ── ⑥ session 维度（session_id 过滤 + mode=sessions 会话列表）───────────


def _add_session(
    runtime_db: str,
    session_id: str,
    profile_id: str,
    *,
    title: str | None = None,
    platform: str = "feishu",
    created_at: str = "2026-12-01 00:00:00",
    updated_at: str = "2026-12-01 00:00:00",
    messages: tuple[tuple[str, str, str], ...] = (),
) -> None:
    """塞一条会话（可选带消息）· Insert a session row (+messages) for tests."""
    conn = sqlite3.connect(runtime_db)
    conn.execute(
        "INSERT INTO sessions(id, profile_id, platform, title, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?)",
        (session_id, profile_id, platform, title, created_at, updated_at),
    )
    if messages:
        conn.executemany(
            "INSERT INTO messages(session_id, role, content, created_at) VALUES (?,?,?,?)",
            [(session_id, role, content, stamp) for role, content, stamp in messages],
        )
    conn.commit()
    conn.close()


def _blocks(out: str) -> list[str]:
    """取输出里的 ``[N] ...`` 行（按顺序）· Extract numbered block heads."""
    return [
        ln for ln in out.splitlines()
        if ln.startswith("[") and len(ln) > 1 and ln[1].isdigit()
    ]


def test_session_id_filters_exactly_to_that_session(runtime_db):
    """验收 1：``session_id`` 精确过滤 —— 只返回该会话的消息（别的会话不混入）。"""
    _add_session(
        runtime_db, "s-alpha-2", CALLER, title="同 profile 的另一条",
        messages=(("user", "另一条会话里的备份记录", "2026-12-01 12:00:00"),),
    )
    tool = create_session_search_tool(CALLER, [])

    out = _run(tool, query="备份", session_id="s-alpha")
    assert "session=s-alpha" in out
    assert "上线前记得备份" in out and "已备份，生产走裸机" in out
    assert "s-alpha-2" not in out and "另一条会话里的备份记录" not in out
    assert "hits=2" in out

    # 空 query + session_id ⇒ 该会话最近的消息
    only = _run(tool, session_id="s-alpha-2")
    assert "另一条会话里的备份记录" in only and "hits=1" in only
    assert "上线前记得备份" not in only


def test_session_id_cannot_widen_visibility_and_never_leaks_presence(runtime_db):
    """验收 4：跨 profile 的 session_id 不能点名绕过 —— 无匹配、不泄露其存在。"""
    tool = create_session_search_tool(CALLER, [])

    out = _run(tool, query="备份", session_id="s-beta")
    assert "无匹配" in out
    assert "别人的秘密" not in out and "s-beta" not in out
    assert "hits=0" in out

    # 别人的 profile 名 + session_id ⇒ 与既有拒绝策略一致（点名 session_id 不改拒绝）
    refused = _run(tool, profile=OTHER, session_id="s-beta")
    assert "拒绝" in refused and "session_search_allow" in refused
    assert "别人的秘密" not in refused and "s-beta" not in refused

    # 有授权：缺省目标仍是自己 ⇒ 别人的 session_id 依然看不到；显式 profile 才看得到
    granted = create_session_search_tool(CALLER, [OTHER])
    still_self = _run(granted, session_id="s-beta")
    assert "别人的秘密" not in still_self and "hits=0" in still_self
    cross = _run(granted, profile=OTHER, session_id="s-beta")
    assert f"scope={OTHER}" in cross and "别人的秘密" in cross and "hits=1" in cross


def test_session_id_combines_with_relative_time_bound(runtime_db, monkeypatch):
    """验收 5：``session_id`` 与 #459 相对时间（since=7d）可组合。"""
    monkeypatch.setattr(SS, "_local_now", lambda: NOW)
    _insert(runtime_db, [
        ("会话内 7 天内 巡检样本", "2026-12-22 00:00:00"),
        ("会话内 已出界 巡检样本", "2026-12-21 23:59:59"),
    ])
    _add_session(
        runtime_db, "s-alpha-2", CALLER, title="另一条",
        messages=(("user", "另一会话 7 天内 巡检样本", "2026-12-27 09:00:00"),),
    )
    out = _run(
        create_session_search_tool(CALLER, []),
        query="巡检样本", session_id="s-alpha", since="7d",
    )
    assert "会话内 7 天内 巡检样本" in out and "hits=1" in out
    assert "会话内 已出界 巡检样本" not in out
    assert "另一会话 7 天内 巡检样本" not in out


def test_invalid_session_id_errors_out(runtime_db):
    """验收 6：非法 session_id 显式报错（不偷偷当成无过滤）。"""
    tool = create_session_search_tool(CALLER, [])
    for bad in ("s-alpha 2", "bad\nid", "%", "s-alpha*", "' OR 1=1 --", "9" * 200):
        out = _run(tool, session_id=bad)
        assert "非法 session_id" in out, (bad, out)
        assert "hits=" not in out


def test_default_mode_is_messages_and_explicit_messages_is_identical(runtime_db):
    """验收 3：缺省仍是 messages（无 query 仍按时间列消息），mode=messages 等价。"""
    tool = create_session_search_tool(CALLER, [])
    default_out = _run(tool)
    explicit_out = _run(tool, mode="messages")
    assert default_out == explicit_out
    assert "mode=sessions" not in default_out
    assert "hits=2" in default_out and "上线前记得备份" in default_out
    # 无 query 的既有语义没被改成会话列表
    assert "[1] profile=alpha · session=s-alpha · msg=" in default_out


def test_sessions_mode_lists_visible_profile_summaries_sorted_by_recent_activity(runtime_db):
    """验收 2：sessions 列表形状 / 字段 / 按最近活跃倒序 / 只含可见 profile。"""
    conn = sqlite3.connect(runtime_db)
    conn.execute(
        "UPDATE sessions SET updated_at=? WHERE id='s-alpha'",
        ("2026-12-05 12:00:00",),
    )
    conn.commit()
    conn.close()
    _add_session(
        runtime_db, "s-alpha-2", CALLER, title="最近的会话", platform="flute",
        created_at="2026-12-04 09:00:00", updated_at="2026-12-09 08:00:00",
        messages=(
            ("user", "a", "2026-12-09 08:00:00"),
            ("assistant", "b", "2026-12-09 08:01:00"),
        ),
    )
    _add_session(
        runtime_db, "s-alpha-3", CALLER, title=None, platform="cli",
        created_at="2026-12-02 09:00:00", updated_at="2026-12-03 08:00:00",
    )

    out = _run(create_session_search_tool(CALLER, []), mode="sessions")

    assert "mode=sessions" in out and f"scope={CALLER}" in out
    assert "sessions=3" in out
    heads = _blocks(out)
    assert len(heads) == 3
    # 最近活跃倒序：s-alpha-2 (12-09) → s-alpha (12-05) → s-alpha-3 (12-03)
    assert "session=s-alpha-2" in heads[0]
    assert "session=s-alpha ·" in heads[1]
    assert "session=s-alpha-3" in heads[2]
    # 字段：profile_id / platform / message_count / created_at / updated_at / title
    assert f"profile={CALLER}" in heads[0] and "platform=flute" in heads[0]
    assert "msgs=2" in heads[0]
    assert "created=2026-12-04 09:00:00" in heads[0]
    assert "updated=2026-12-09 08:00:00" in heads[0]
    assert "title: 最近的会话" in out
    assert "msgs=0" in heads[2] and "title: -" in out
    # 别人的会话不在列表里
    assert "s-beta" not in out and "别人的会话" not in out


def test_sessions_mode_respects_limit_and_caps_at_50(runtime_db):
    """验收 2：limit 生效 + 超上限夹取到 50 且明说「还有更多会话」。"""
    conn = sqlite3.connect(runtime_db)
    conn.execute(
        "UPDATE sessions SET updated_at=? WHERE id='s-alpha'",
        ("2026-12-01 10:00:00",),
    )
    conn.commit()
    conn.close()
    for i in range(5):
        _add_session(
            runtime_db, f"s-many-{i}", CALLER, title=f"批量会话 {i}",
            updated_at=f"2026-12-10 09:0{i}:00",
        )
    tool = create_session_search_tool(CALLER, [])

    limited = _run(tool, mode="sessions", limit=2)
    assert "sessions=2" in limited
    assert "还有更多会话" in limited
    heads = _blocks(limited)
    assert len(heads) == 2
    assert "session=s-many-4" in heads[0] and "session=s-many-3" in heads[1]
    assert "s-many-0" not in limited

    capped = _run(tool, mode="sessions", limit=999)
    assert f"已按 {MAX_RESULTS} 条执行" in capped
    assert len(_blocks(capped)) == 6          # 6 = 5 新增 + s-alpha（fixture）
    assert len(capped) <= MAX_OUTPUT_CHARS


def test_sessions_mode_follows_profile_visibility_rules(runtime_db):
    """验收 2：sessions 列表同样受 session_search_allow 门禁（拒绝 + 零泄露）。"""
    refused = _run(create_session_search_tool(CALLER, []), mode="sessions", profile=OTHER)
    assert "拒绝" in refused and "session_search_allow" in refused
    assert "s-beta" not in refused and "别人的会话" not in refused
    assert "sessions=" not in refused

    granted = create_session_search_tool(CALLER, [OTHER])
    out = _run(granted, mode="sessions", profile=OTHER)
    assert f"scope={OTHER}" in out and "s-beta" in out and "别人的会话" in out


def test_sessions_mode_rejects_query_role_session_id_and_unknown_mode(runtime_db):
    """验收 3：mode=sessions 与 query/role/session_id 同给 ⇒ 按契约拒绝；未知 mode 报错。"""
    tool = create_session_search_tool(CALLER, [])

    for kwargs, expected in (
        ({"mode": "sessions", "query": "备份"}, "不接受 query"),
        ({"mode": "sessions", "role": "user"}, "不接受 role"),
        ({"mode": "sessions", "session_id": "s-alpha"}, "不接受 session_id"),
        ({"mode": "all"}, "非法 mode"),
        ({"mode": "session"}, "非法 mode"),
    ):
        out = _run(tool, **kwargs)
        assert expected in out, (kwargs, out)
        assert "sessions=" not in out and "hits=" not in out


def test_sessions_mode_time_bounds_compare_updated_at(runtime_db, monkeypatch):
    """验收 5：sessions 模式的 since/until 比 updated_at（相对时间同样可组合）。"""
    monkeypatch.setattr(SS, "_local_now", lambda: NOW)
    conn = sqlite3.connect(runtime_db)
    conn.execute(
        "UPDATE sessions SET updated_at=? WHERE id='s-alpha'",
        ("2026-12-27 10:00:00",),
    )
    conn.commit()
    conn.close()
    _add_session(runtime_db, "s-old", CALLER, title="老会话", updated_at="2026-12-21 23:59:59")
    _add_session(runtime_db, "s-new", CALLER, title="新会话", updated_at="2026-12-22 00:00:00")
    _add_session(runtime_db, "s-off", OTHER, title="别人的", updated_at="2026-12-27 11:00:00")

    out = _run(create_session_search_tool(CALLER, []), mode="sessions", since="7d")
    assert "sessions=2" in out
    assert "s-new" in out and "s-alpha" in out
    assert "s-old" not in out and "s-off" not in out


def test_sessions_mode_long_title_is_truncated_and_says_so(runtime_db):
    """验收 4：title 超 TITLE_LIMIT ⇒ 截断且明说。"""
    conn = sqlite3.connect(runtime_db)
    conn.execute(
        "UPDATE sessions SET updated_at=? WHERE id='s-alpha'",
        ("2026-12-01 10:00:00",),
    )
    conn.commit()
    conn.close()
    _add_session(
        runtime_db, "s-long", CALLER, title="长标题" + "很长" * 200,
        updated_at="2026-12-15 09:00:00",
    )
    out = _run(create_session_search_tool(CALLER, []), mode="sessions", limit=1)
    assert "已截断" in out and "title truncated" in out
    title_line = next(ln for ln in out.splitlines() if ln.strip().startswith("title:"))
    assert len(title_line) <= SS.TITLE_LIMIT + 40
    assert "长标题" in title_line


def test_sessions_mode_output_capped_at_8000_chars(runtime_db):
    """验收 4：sessions 输出总长同样 ≤ 8000 字符（裁剪明说）。"""
    for i in range(40):
        _add_session(
            runtime_db, f"s-bulk-{i}", CALLER, title=f"批量标题 {i} " + "内容" * 60,
            updated_at=f"2026-12-11 09:{i:02d}:00",
        )
    out = _run(create_session_search_tool(CALLER, []), mode="sessions", limit=50)
    assert len(out) <= MAX_OUTPUT_CHARS
    assert "上限" in out and "截断" in out


def test_description_and_schema_advertise_session_id_and_mode():
    """验收 4：description + input_schema 同步说明 session_id 与 mode。"""
    desc = SESSION_SEARCH_TOOL_DEF_TEMPLATE["description"]
    assert "session_id" in desc and "mode=sessions" in desc
    assert "updated_at" in desc

    props = SESSION_SEARCH_TOOL_DEF_TEMPLATE["input_schema"]["properties"]
    assert props["mode"]["enum"] == ["messages", "sessions"]
    assert props["mode"]["default"] == "messages"
    assert "updated_at" in props["mode"]["description"]
    assert "messages" in props["session_id"]["description"]
    assert "可见范围" in props["session_id"]["description"]


def test_concurrency_classifier_knows_the_new_arguments():
    """新参数进并发分类器的白名单（形状非法 ⇒ 独占，不乐观并行）。"""
    from shepherd.tools.concurrency import session_search_is_concurrency_safe as safe

    assert safe({"mode": "sessions"})
    assert safe({"session_id": "s-alpha", "mode": "messages"})
    assert not safe({"mode": "all"})
    assert not safe({"session_id": 5})
