"""terminal 调用分类与度量脚本（``scripts/tool_call_audit.py``）的守门测试.

真源：``docs/design/terminal-alternatives.md`` §二（分类法）/ §六（度量）/ §七（M1）/
§八（8.1 分类法）。

守四件事（每条都能真的失败）
----------------------------
1. **§8.1 的 golden 集**：逐条断言桶 + 七个形状信号（≥30 条命令，含
   ``cd … && grep``、``echo "==="; ls -la | head``、``for`` 循环、``timeout 60 pytest``、
   heredoc、``2>&1 | tail``、``sqlite3 … SELECT``、``git status`` / ``git commit``、
   ``xargs`` 盲区）；
2. **同一份 fixture 两次运行输出逐字节一致**（确定性：桶按计数降序 + 桶名字典序）；
3. **只读**：``audit.db`` 跑完哈希不变、不留 ``-wal`` / ``-shm``，连接拒绝写入；
4. **空库 / 旧库 / 缺库行为明确**：缺表 / 缺 ``created_at`` / 路径不存在分别给人话与退出码，
   不抛 traceback。

全部在临时目录上跑（**不碰真实实例**）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import sqlite3
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "tool_call_audit.py"


@pytest.fixture(scope="module")
def audit():
    spec = importlib.util.spec_from_file_location("tool_call_audit", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclass 解析字符串注解需要模块已在 sys.modules
    spec.loader.exec_module(module)
    return module


# ══════════════════════════════════════════════════════════════════════
# §8.1 golden 集：命令 → 期望桶（+ 必填形状信号）
# ══════════════════════════════════════════════════════════════════════

# 每条 (命令, 期望桶, 期望为 True 的信号, 期望为 False 的信号)
GOLDEN: list[tuple[str, str, tuple[str, ...]]] = [
    # (命令, 期望桶, 期望为 True 的形状信号 —— 其余信号必须为 False)
    ("cd /srv/app && grep -rn foo .", "file_inspect", ("cd_prefix", "simple_readonly")),
    ('echo "==="; ls -la | head', "file_inspect", ("pipe", "simple_readonly")),
    ('for f in *.py; do python3 "$f"; done', "shell_scripting", ()),
    ("timeout 60 pytest -q", "build_test", ()),
    ("cat <<'EOF' > notes.txt\nhello\nEOF", "file_inspect", ("heredoc",)),
    ('python3 -c "print(1)"', "python", ()),
    ('sqlite3 data.db "SELECT count(*) FROM t"', "sqlite3_cli", ()),
    ("git log --oneline -5", "git", ()),
    ("cd repo && git commit -m x", "git", ("cd_prefix",)),
    ("xargs rm", "shell_misc", ("simple_readonly",)),
    ('find . -name "*.py" | xargs grep -l foo', "file_inspect", ("pipe", "simple_readonly")),
    ("ls -la", "file_inspect", ("simple_readonly",)),
    ("echo hello", "banner_only", ("simple_readonly",)),
    ("cd /tmp", "banner_only", ("simple_readonly",)),
    ("date +%s", "banner_only", ("simple_readonly",)),
    ("sleep 5 && ls", "file_inspect", ("simple_readonly",)),
    ("true && curl -s https://example.com", "http", ()),
    ("export FOO=1; ls", "file_inspect", ("simple_readonly",)),
    ("FOO=bar BAZ=qux python3 script.py", "python", ()),
    ("sudo systemctl status nginx", "process_service", ()),
    ("mkdir -p a/b && cp x y", "fs_mutate", ()),
    ("npm install", "build_test", ()),
    ("shepherd profile list", "shepherd_cli", ()),
    ("which python3", "shell_misc", ()),
    ("[ -f /etc/hosts ] && cat /etc/hosts", "shell_misc", ()),
    ('while read line; do echo "$line"; done < f', "shell_scripting", ()),
    ("bash -c 'ls'", "shell_misc", ()),
    ("git status --porcelain | head -30", "git", ("pipe",)),
    ("cat file.txt 2>&1 | tail -5", "file_inspect", ("pipe", "tail_or_err", "simple_readonly")),
    ("cat > out.txt", "file_inspect", ()),
    ("python3 -m pytest tests -q", "python", ()),
    ("python3 <<EOF\nprint(1)\nEOF", "python", ("heredoc",)),
    ("timeout 60 xvfb-run node app.js", "other", ()),
    ("jq '.a' file.json", "file_inspect", ("simple_readonly",)),
    ("docker ps", "process_service", ()),
    ("wget https://example.com/x.tgz", "http", ()),
    ("sed -n '1,10p' f", "file_inspect", ("simple_readonly",)),
    ("tar xzf a.tgz", "fs_mutate", ()),
    ("lark-cli api GET /open-apis/im/v1/messages", "shepherd_cli", ()),
    ("journalctl -u foo --since today", "process_service", ()),
    ("echo a; echo b; echo c; echo d; echo e", "banner_only", ("ge5seg",)),
    ("ls /tmp && ls /srv && ls /var && ls /etc && ls /opt", "file_inspect", ("ge5seg",)),
]


@pytest.mark.parametrize("command,expected_bucket,true_signals", GOLDEN, ids=range(len(GOLDEN)))
def test_golden_bucket_and_signals(audit, command, expected_bucket, true_signals):
    result = audit.classify_command(command)
    assert result.bucket == expected_bucket, f"{command!r} → {result.bucket} (verb={result.verb!r})"
    assert set(result.signals) == set(audit.SIGNAL_NAMES), "七个形状信号必须一个不多一个不少"
    for name in audit.SIGNAL_NAMES:
        expected = name in true_signals
        assert result.signals[name] is expected, f"{command!r} 的 {name} 应为 {expected}"


def test_golden_set_size_and_coverage():
    """§7 M1 要求 ≥30 条命令，且覆盖文档点名的十类。"""
    assert len(GOLDEN) >= 30
    commands = "\n".join(item[0] for item in GOLDEN)
    for needle in ("cd ", "grep", "ls -la", "for ", "timeout 60 pytest", "<<", "2>&1", "sqlite3",
                   "git status", "git commit", "xargs"):
        assert needle in commands, f"golden 集缺 {needle!r} 覆盖"


def test_shell_scripting_keyword_block(audit):
    """块关键字 ⇒ shellkw ⇒ shell_scripting（`while` 分支）。"""
    result = audit.classify_command("while true; do sleep 1; done")
    assert result.bucket == "shell_scripting"
    assert result.verb == "shellkw"


def test_if_condition_prefix_is_calibrated(audit):
    """校准项：``if <cmd>`` 取 ``<cmd>`` 的承重动词（复现 §2.5 的表所必需，见脚本模块文档）。"""
    result = audit.classify_command("if grep -q foo bar; then echo yes; fi")
    assert result.bucket == "file_inspect"
    assert result.verb == "grep"


def test_xargs_is_blind_spot_not_file_inspect(audit):
    """§2.6 盲区：``xargs rm`` 里的 ``rm`` 不在 R3 视野里，落在 shell_misc（不是 fs_mutate）。"""
    result = audit.classify_command("xargs rm")
    assert result.bucket == "shell_misc"
    assert result.verb == "xargs"


def test_timeout_takes_command_verb(audit):
    """``timeout DURATION CMD`` ⇒ 承重动词取 ``CMD``（而不是 ``timeout`` 自己）。"""
    assert audit.classify_command("timeout 30 grep -n foo bar").verb == "grep"
    assert audit.classify_command("timeout -s KILL 30 curl -s https://example.com").verb == "curl"


def test_python_forms(audit):
    cases = {
        'python3 -c "print(1)"': "c",
        "python3 -m pytest tests -q": "module",
        "python3 <<EOF\nprint(1)\nEOF": "heredoc",
        "python3 script.py": "script",
    }
    for command, form in cases.items():
        result = audit.classify_command(command)
        assert result.bucket == "python" and result.python_form == form, command


def test_git_subcommand_read_write_split(audit):
    read = audit.classify_command("git log --oneline -5")
    write = audit.classify_command("cd repo && git commit -m x")
    assert (read.git_subcommand, audit.git_access_kind(read.git_subcommand)) == ("log", "read")
    assert (write.git_subcommand, audit.git_access_kind(write.git_subcommand)) == ("commit", "write")
    # --git-dir=… 这类全局选项不吃掉子命令
    global_opt = audit.classify_command("git --git-dir=.git -C repo status --short")
    assert global_opt.git_subcommand == "status"


def test_gt500_signal(audit):
    long_command = "ls " + " ".join(f"/tmp/file{i}" for i in range(120))
    assert len(long_command) > 500
    result = audit.classify_command(long_command)
    assert result.signals["gt500"] is True
    assert result.bucket == "file_inspect"


def test_simple_readonly_never_matches_write_redirect(audit):
    """写重定向（``>`` / ``>>``）让 ``simple_readonly`` 为 False，但 ``2>&1`` 不算写。"""
    assert audit.classify_command("ls -la > /tmp/out.txt").signals["simple_readonly"] is False
    assert audit.classify_command("ls -la 2>&1").signals["simple_readonly"] is True
    # 超过 2 段也不算「纯只读管道」
    assert audit.classify_command("ls a; ls b; ls c").signals["simple_readonly"] is False


# ══════════════════════════════════════════════════════════════════════
# fixture 库（临时目录，不碰真实实例）
# ══════════════════════════════════════════════════════════════════════

END_TS = 1_800_000_000.0
DAY = 86400.0


def _make_audit_db(path: Path, rows: list[tuple], *, with_created_at: bool = True) -> None:
    conn = sqlite3.connect(path)
    if with_created_at:
        conn.execute(
            """CREATE TABLE tool_audit (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL DEFAULT '',
                tool_name TEXT NOT NULL,
                params_json TEXT NOT NULL DEFAULT '{}',
                risk_level TEXT NOT NULL DEFAULT 'unknown',
                approved INTEGER NOT NULL DEFAULT 0,
                approved_by TEXT NOT NULL DEFAULT '',
                duration_ms REAL,
                result_preview TEXT DEFAULT '',
                error_msg TEXT DEFAULT '',
                created_at REAL NOT NULL
            )"""
        )
        conn.executemany(
            "INSERT INTO tool_audit (session_id, tool_name, params_json, result_preview, error_msg, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.execute(
            """CREATE TABLE self_guard_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                tool_name TEXT NOT NULL,
                target TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                decision TEXT NOT NULL DEFAULT 'deny',
                flow_mode TEXT NOT NULL DEFAULT 'forbidden',
                matched TEXT DEFAULT '',
                created_at REAL NOT NULL
            )"""
        )
        conn.execute(
            "INSERT INTO self_guard_events (tool_name, decision, created_at) VALUES ('terminal', 'approval', ?)",
            (END_TS - 1.0,),
        )
        conn.execute(
            "INSERT INTO self_guard_events (tool_name, decision, created_at) VALUES ('terminal', 'deny', ?)",
            (END_TS - 2.0,),
        )
    else:
        # 「旧库」：tool_audit 没有 created_at 列
        conn.execute(
            "CREATE TABLE tool_audit (id INTEGER PRIMARY KEY, tool_name TEXT NOT NULL, params_json TEXT DEFAULT '{}')"
        )
        conn.executemany(
            "INSERT INTO tool_audit (tool_name, params_json) VALUES (?, ?)",
            [(tool, params) for tool, params, *_ in rows],
        )
    conn.commit()
    conn.close()


def _t(session: str, tool: str, params: dict | str, *, offset: float = 0.0, preview: str = "", error: str = "") -> tuple:
    payload = params if isinstance(params, str) else json.dumps(params, ensure_ascii=False)
    return (session, tool, payload, preview, error, END_TS - offset)


@pytest.fixture()
def fixture_db(tmp_path: Path) -> Path:
    """一份小库：terminal 8 条（含 1 条 unparsed）+ search_files 2 条 + git 工具 1 条（失败）+ 窗口外 1 条。"""
    rows = [
        _t("s1", "terminal", {"command": "cd /srv/app && grep -rn foo ."}, offset=600),
        _t("s1", "terminal", {"command": 'echo "==="; ls -la | head'}, offset=601),
        _t("s1", "terminal", {"command": "git commit -m x"}, offset=602),
        _t("s1", "terminal", {"command": "sqlite3 data.db \"SELECT 1\""}, offset=603),
        _t("s1", "terminal", {"command": "python3 -c \"print(1)\""}, offset=604),
        _t("s1", "terminal", {"command": "xargs rm"}, offset=605),
        _t("s1", "terminal", "{not json", offset=606),  # unparsed
        _t("s2", "terminal", {"command": "cat file.txt 2>&1 | tail -5"}, offset=700),
        _t("s1", "search_files", {"pattern": "foo"}, offset=610),
        _t("s2", "search_files", {"pattern": "bar"}, offset=611),
        _t("s2", "git", {"action": "log", "limit": 5}, offset=612, preview="Error: git log failed", error="boom"),
        _t("s1", "terminal", {"command": "ls"}, offset=DAY * 10),  # 窗口外（10 天前）
    ]
    path = tmp_path / "audit.db"
    _make_audit_db(path, rows)
    return path


def _run_cli(audit, argv: list[str]) -> int:
    return audit.main(argv)


def test_cli_json_report_on_fixture(audit, fixture_db: Path, capsys):
    rc = _run_cli(audit, ["--db", str(fixture_db), "--window", "7d", "--end", str(END_TS), "--json"])
    assert rc == 0
    report = json.loads(capsys.readouterr().out)

    assert report["schema"] == "tool_call_audit/v1"
    assert report["db_status"]["status"] == "ok"
    rows = report["rows"]
    assert rows["total"] == 11, "窗口内 11 行（12 行里 1 行在窗口外）"
    assert rows["terminal"] == 8
    assert rows["terminal_unparsed"] == 1, "缺 command 的 terminal 行必须单列报数，不得静默丢"
    assert rows["sessions"] == 2

    buckets = {item["bucket"]: item["n"] for item in report["buckets"]}
    assert {name: n for name, n in buckets.items() if n} == {
        "file_inspect": 3,  # grep / ls / cat
        "git": 1,
        "sqlite3_cli": 1,
        "python": 1,
        "shell_misc": 1,
    }
    assert set(buckets) == {
        "file_inspect", "python", "git", "process_service", "http", "fs_mutate", "build_test",
        "sqlite3_cli", "shepherd_cli", "shell_misc", "shell_scripting", "other", "banner_only",
    }, "桶表必须是 §2.3 的 13 个闭集"
    assert sum(buckets.values()) == rows["terminal"] - rows["terminal_unparsed"]

    # 桶按计数降序 + 桶名字典序（确定性排序）
    ordered = [(item["n"], item["bucket"]) for item in report["buckets"]]
    assert ordered == sorted(ordered, key=lambda pair: (-pair[0], pair[1]))

    # 每个百分比都带分母
    assert report["terminal_share"] == {"numerator": 8, "denominator": 11, "value": 0.727, "pct": 72.7}
    rdr = report["metrics"]["readonly_direct_rate"]
    assert rdr["components"] == {
        "search_files": 2,
        "list_dir": 0,
        "git_tool": 1,
        "terminal_file_inspect": 3,
        "terminal_git": 1,
    }
    assert (rdr["numerator"], rdr["denominator"]) == (3, 7), "3 次直通调用 / (3 + file_inspect 3 + git 桶 1)"

    # 护栏：self_guard_events 只数 decision='approval'
    guard = report["guardrails"]["self_guard_events_decision_approval"]
    assert guard["available"] is True and guard["total"] == 1
    # 新工具失败率：git 工具 1 次调用、1 次失败
    assert report["guardrails"]["new_tool_failure_rate"]["git"] == {
        "calls": 1,
        "failures": 1,
        "rate_pct": 100.0,
    }
    assert report["guardrails"]["new_tool_failure_rate"]["list_dir"]["calls"] == 0


def test_report_is_deterministic(audit, fixture_db: Path, capsys):
    argv = ["--db", str(fixture_db), "--window", "7d", "--end", str(END_TS), "--json"]
    assert _run_cli(audit, argv) == 0
    first = capsys.readouterr().out
    assert _run_cli(audit, argv) == 0
    second = capsys.readouterr().out
    assert first == second


def test_markdown_mode_has_required_sections(audit, fixture_db: Path, capsys):
    assert _run_cli(audit, ["--db", str(fixture_db), "--window", "7d", "--end", str(END_TS)]) == 0
    text = capsys.readouterr().out
    for heading in ("## 2. terminal 桶分布", "## 4. 形状信号", "## 5. §6.3 指标与基线", "## 6. 护栏", "## 8. 已知盲区"):
        assert heading in text, heading
    assert "unparsed **1**" in text
    assert "分母" in text


def test_readonly_does_not_touch_db(audit, fixture_db: Path, capsys):
    before_hash = hashlib.sha256(fixture_db.read_bytes()).hexdigest()
    before_files = sorted(p.name for p in fixture_db.parent.iterdir())
    assert _run_cli(audit, ["--db", str(fixture_db), "--window", "7d", "--end", str(END_TS), "--json"]) == 0
    capsys.readouterr()
    assert hashlib.sha256(fixture_db.read_bytes()).hexdigest() == before_hash
    assert sorted(p.name for p in fixture_db.parent.iterdir()) == before_files, "不得留下 -wal / -shm"


def test_readonly_connection_refuses_writes(audit, fixture_db: Path):
    conn = audit.connect_readonly(str(fixture_db))
    try:
        with pytest.raises(sqlite3.Error):
            conn.execute("INSERT INTO tool_audit (tool_name, created_at) VALUES ('x', 1)")
    finally:
        conn.close()


def test_empty_db_reports_no_table(audit, tmp_path: Path, capsys):
    empty = tmp_path / "empty.db"
    sqlite3.connect(empty).close()
    assert _run_cli(audit, ["--db", str(empty), "--window", "7d", "--end", str(END_TS), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["db_status"]["status"] == "no_table"
    assert report["rows"]["total"] == 0
    assert report["terminal_share"]["pct"] is None, "分母 0 ⇒ n/a，不补数"
    assert all(item["n"] == 0 for item in report["buckets"])

    # Markdown 模式要明说「没有这张表」
    assert _run_cli(audit, ["--db", str(empty), "--window", "7d", "--end", str(END_TS)]) == 0
    text = capsys.readouterr().out
    assert "没有 tool_audit 表" in text


def test_legacy_db_without_created_at(audit, tmp_path: Path, capsys):
    legacy = tmp_path / "legacy.db"
    _make_audit_db(
        legacy,
        [("terminal", json.dumps({"command": "ls -la"}), None, "", "", None)],
        with_created_at=False,
    )
    assert _run_cli(audit, ["--db", str(legacy), "--window", "7d", "--end", str(END_TS), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["db_status"]["status"] == "legacy_schema"
    assert report["rows"]["total"] == 1
    assert report["rows"]["terminal"] == 1
    assert {item["bucket"]: item["n"] for item in report["buckets"]}["file_inspect"] == 1


def test_missing_db_is_a_clean_error(audit, tmp_path: Path, capsys):
    rc = _run_cli(audit, ["--db", str(tmp_path / "nope.db"), "--window", "7d"])
    assert rc == 2
    assert "audit.db 不存在" in capsys.readouterr().err


@pytest.mark.parametrize("bad", ["", "week", "-1d", "7days", "0d"])
def test_bad_window_is_a_clean_error(audit, fixture_db: Path, capsys, bad):
    rc = _run_cli(audit, ["--db", str(fixture_db), "--window", bad])
    assert rc == 2
    assert "--window" in capsys.readouterr().err


def test_arbitrary_day_window_is_accepted(audit, fixture_db: Path, capsys):
    """``Nd`` 是 7d / 30d 的泛化（正整数的天数），设计只点名的两个用法是子集。"""
    assert audit.parse_window("5d") == __import__("datetime").timedelta(days=5)
    assert _run_cli(audit, ["--db", str(fixture_db), "--window", "5d", "--end", str(END_TS), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["window"]["days"] == 5.0


def test_window_30d_and_all(audit, fixture_db: Path, capsys):
    assert _run_cli(audit, ["--db", str(fixture_db), "--window", "30d", "--end", str(END_TS), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["rows"]["total"] == 12  # 10 天前那条进窗
    assert report["window"]["start_ts"] == pytest.approx(END_TS - 30 * DAY)

    assert _run_cli(audit, ["--db", str(fixture_db), "--window", "all", "--end", str(END_TS), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["window"]["start_ts"] is None
    assert report["rows"]["total"] == 12


def test_end_accepts_iso_timestamp(audit):
    assert audit.parse_end("2026-12-19T10:46:00") == pytest.approx(audit.parse_end("2026-12-19 10:46:00"))
    assert audit.parse_end("1800000000") == pytest.approx(END_TS)
    with pytest.raises(ValueError):
        audit.parse_end("not-a-time")


def test_guardrail_flow_db_missing_is_reported_not_guessed(audit, fixture_db: Path, capsys, tmp_path: Path):
    argv = ["--db", str(fixture_db), "--window", "7d", "--end", str(END_TS), "--json",
            "--flow-db", str(tmp_path / "no-flow.db")]
    assert _run_cli(audit, argv) == 0
    report = json.loads(capsys.readouterr().out)
    item = report["guardrails"]["approval_requests_action_code_modify"]
    assert item["available"] is False
    assert "flow.db" in item["reason"]
    assert item["per_week"] == []


def test_guardrail_flow_db_counts_code_modify_weekly(audit, fixture_db: Path, capsys, tmp_path: Path):
    flow = tmp_path / "flow.db"
    conn = sqlite3.connect(flow)
    conn.execute(
        "CREATE TABLE approval_requests (id TEXT PRIMARY KEY, action TEXT NOT NULL,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now','localtime')))"
    )
    import time as _time

    stamp = _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(END_TS - 3600))
    old = _time.strftime("%Y-%m-%d %H:%M:%S", _time.localtime(END_TS - 20 * DAY))
    conn.execute("INSERT INTO approval_requests (id, action, created_at) VALUES ('a1', 'code.modify', ?)", (stamp,))
    conn.execute("INSERT INTO approval_requests (id, action, created_at) VALUES ('a2', 'story.delete', ?)", (stamp,))
    conn.execute("INSERT INTO approval_requests (id, action, created_at) VALUES ('a3', 'code.modify', ?)", (old,))
    conn.commit()
    conn.close()

    argv = ["--db", str(fixture_db), "--window", "7d", "--end", str(END_TS), "--json", "--flow-db", str(flow)]
    assert _run_cli(audit, argv) == 0
    report = json.loads(capsys.readouterr().out)
    item = report["guardrails"]["approval_requests_action_code_modify"]
    assert item["available"] is True
    assert item["total"] == 1, "只数窗口内的 action='code.modify'"


def test_collect_report_default_end_is_now(audit, fixture_db: Path):
    report = audit.collect_report(db_path=str(fixture_db), window="all")
    assert report["window"]["end_ts"] == pytest.approx(__import__("time").time(), abs=60)
