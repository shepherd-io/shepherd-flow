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
    assert set(schema["properties"]) == {"query", "profile", "role", "since", "until", "limit"}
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
