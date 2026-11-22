"""统一身份体检脚本（``scripts/verify_unified_identity.py``）的守门测试.

真源：``docs/design/unified-uid.md`` §八（迁移与兼容）· §十（验收）
Runbook：``docs/runbooks/identity-uid-cutover.md``

守七件事（每条都能失败）
------------------------
1. 现网形态（账本未建 / 牧笛未升级）下**只读跑通**、退出码 0、三类计数都有输出
2. 只读模式**一个字节都不写**：库文件哈希前后一致，且不会凭空建出 ``identity.db``
3. 值分类：``oc_`` 是群会话键（不要求收敛），``ou_``/``shepherd:`` 才是旧键
4. ``--apply`` 幂等：连跑两次身份条数不变，且账本 0600
5. 收敛判据：窗口内「有 uid 写入 + 旧键新增 0」⇒ ``可以移除旧键``，``--strict`` 退出 0
6. 未收敛：窗口内仍在写旧键 ⇒ ``尚需观察``，``--strict`` 退出 3
7. ``--json`` 可解析（日报 / 自动化用）

全部在临时 ``SHEPHERD_HOME`` 上跑（**不碰真实实例**）。
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from shepherd.identity_store import IdentityStore, get_identity_db_path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "verify_unified_identity.py"


# ══════════════════════════════════════════════════════════════════════
# 脚手架 · Fixtures & helpers
# ══════════════════════════════════════════════════════════════════════


def _load_script_module():
    """把脚本当模块加载（``scripts/`` 不是包，只能按路径加载）."""
    spec = importlib.util.spec_from_file_location("verify_unified_identity", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclass 在 3.14 会按 `sys.modules[cls.__module__]` 解析注解字符串 —— 不登记就 KeyError
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def env(tmp_path, monkeypatch):
    """临时实例：所有库路径都指向 ``tmp_path``（子进程继承同一份 env）."""
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    (home / "profiles").mkdir()
    paths = {
        "SHEPHERD_HOME": str(home),
        "HOME": str(tmp_path),
        "SHEPHERD_IDENTITY_DB": str(home / "data" / "identity.db"),
        "SHEPHERD_RUNTIME_DB_PATH": str(home / "data" / "runtime.db"),
        "SHEPHERD_DB_PATH": str(home / "data" / "memory.db"),
        "SHEPHERD_FLUTE_DB": str(home / "data" / "flute.db"),
        "WEB_DB": str(home / "data" / "web.db"),
    }
    for key, value in paths.items():
        monkeypatch.setenv(key, value)
    return {**os.environ, **paths}


def _run(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )


def _stamp(days_ago: int = 0) -> str:
    return (datetime.now() - timedelta(days=days_ago)).strftime("%Y-%m-%d %H:%M:%S")


def _make_ledger(path: str, *, people: int = 1) -> list[str]:
    """建一张有人类绑定的账本，返回 uid 列表（每个 uid 有 union_id + open_id）."""
    store = IdentityStore(path)
    uids = []
    for index in range(people):
        person = store.create_identity("human", handle=f"demo{index}", display_name=f"Demo {index}")
        store.bind("feishu", "union_id", f"on_demo{index}tenant", person.uid)
        store.bind("feishu", "open_id", f"ou_demo{index}app", person.uid)
        uids.append(person.uid)
    store.close()
    return uids


def _make_runtime(path: str, rows: list[tuple[str, int]], *, bound_at: dict[str, int] | None = None) -> None:
    Path(path).unlink(missing_ok=True)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, profile_id TEXT, user_id TEXT, platform TEXT,
            created_at TEXT, updated_at TEXT
        );
        CREATE TABLE session_bindings (user_id TEXT, session_id TEXT, updated_at TEXT);
        CREATE TABLE story_session_bindings (user_id TEXT, story_id TEXT, bound_at TEXT);
        CREATE TABLE user_bindings (user_id TEXT, profile_name TEXT);
        """
    )
    for index, (user_id, days_ago) in enumerate(rows):
        stamp = _stamp(days_ago)
        conn.execute(
            "INSERT INTO sessions (id, profile_id, user_id, platform, created_at, updated_at)"
            " VALUES (?, 'demo-agent', ?, 'feishu', ?, ?)",
            (f"s{index}", user_id, stamp, stamp),
        )
    for user_id, days in (bound_at or {}).items():
        conn.execute(
            "INSERT INTO session_bindings (user_id, session_id, updated_at) VALUES (?, 's0', ?)",
            (user_id, _stamp(days)),
        )
    conn.commit()
    conn.close()


def _make_memory(path: str, rows: list[tuple[str, int]]) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE memories (
            id INTEGER PRIMARY KEY AUTOINCREMENT, scope TEXT, user_id TEXT,
            agent_profile TEXT, category TEXT, predicate TEXT, object TEXT,
            source TEXT, status TEXT, layer TEXT, tier TEXT,
            created_at TEXT, updated_at TEXT
        );
        CREATE TABLE user_profiles (
            id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT, layer TEXT,
            agent_profile TEXT, trait_key TEXT, trait_value TEXT, confidence REAL,
            evidence_ids TEXT, created_at TEXT, updated_at TEXT
        );
        CREATE TABLE skill_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT, profile_id TEXT, user_id TEXT,
            pattern TEXT, title TEXT, trigger_text TEXT, confidence REAL,
            session_count INTEGER, status TEXT, created_at TEXT, updated_at TEXT
        );
        """
    )
    for index, (user_id, days_ago) in enumerate(rows):
        stamp = _stamp(days_ago)
        conn.execute(
            "INSERT INTO memories (scope, user_id, agent_profile, category, predicate, object,"
            " source, status, layer, tier, created_at, updated_at)"
            " VALUES ('user', ?, 'demo-agent', 'fact', 'demo', ?, 'manual', 'active', 'long', 'short', ?, ?)",
            (user_id, f"o{index}", stamp, stamp),
        )
    conn.commit()
    conn.close()


def _make_web(path: str, *, uid: str = "") -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE web_users (
            id INTEGER PRIMARY KEY AUTOINCREMENT, username TEXT UNIQUE NOT NULL,
            created_at REAL NOT NULL, identity_id TEXT NOT NULL DEFAULT '',
            uid TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.execute(
        "INSERT INTO web_users (username, created_at, identity_id, uid) VALUES ('demo', ?, '', ?)",
        (datetime.now().timestamp(), uid),
    )
    conn.commit()
    conn.close()


def _make_flute(path: str, *, upgraded: bool = True) -> None:
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE accounts (uid TEXT PRIMARY KEY, handle TEXT, display_name TEXT,"
        " kind TEXT, framework TEXT, status TEXT)"
    )
    conn.execute(
        "INSERT INTO accounts VALUES ('AAAA1111BBBB2222', 'demo-a', 'Demo', 'agent', 'shepherd', 'active')"
    )
    if upgraded:
        conn.execute(
            "CREATE TABLE account_bindings (channel TEXT, claim TEXT, external_id TEXT, uid TEXT,"
            " scope TEXT, label TEXT, created_by TEXT, created_at TEXT, updated_at TEXT,"
            " revoked_at TEXT, PRIMARY KEY (channel, claim, external_id))"
        )
        conn.execute(
            "CREATE TABLE identity_unresolved (channel TEXT, claim TEXT, external_id TEXT,"
            " first_seen TEXT, last_seen TEXT, hits INTEGER,"
            " PRIMARY KEY (channel, claim, external_id))"
        )
    else:
        conn.execute(
            "CREATE TABLE account_bindings (channel TEXT, external_id TEXT, uid TEXT,"
            " PRIMARY KEY (channel, external_id))"
        )
    conn.commit()
    conn.close()


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ══════════════════════════════════════════════════════════════════════
# 1/2. 只读跑通 & 绝不写库
# ══════════════════════════════════════════════════════════════════════


def test_read_only_run_survives_missing_everything(env):
    """账本 / 牧笛 / 各业务库都不存在时也跑通：退出 0，三类计数都给结论（未就绪）."""
    result = _run(env)
    assert result.returncode == 0, result.stderr
    assert "内核账本" in result.stdout
    assert "跨渠道同一人" in result.stdout
    assert "旧格式反查" in result.stdout
    assert "结论：" in result.stdout
    assert "未就绪" in result.stdout
    # 只读 ≠ 建库：账本文件不该被体检创建出来
    assert not Path(env["SHEPHERD_IDENTITY_DB"]).exists()


def test_read_only_does_not_touch_any_db(env):
    """所有库内容不变：哈希前后一致，且不留下 -wal / -shm（读路径零写入）."""
    runtime = Path(env["SHEPHERD_RUNTIME_DB_PATH"])
    memory = Path(env["SHEPHERD_DB_PATH"])
    web = Path(env["WEB_DB"])
    _make_runtime(str(runtime), [("ou_demoapp", 40)])
    _make_memory(str(memory), [("ou_demoapp", 40)])
    _make_web(str(web))
    before = {p: _digest(p) for p in (runtime, memory, web)}

    result = _run(env, "--days", "7")
    assert result.returncode == 0, result.stderr
    for path, digest in before.items():
        assert _digest(path) == digest, f"{path.name} 被改写"
        assert not Path(str(path) + "-wal").exists()
        assert not Path(str(path) + "-shm").exists()


# ══════════════════════════════════════════════════════════════════════
# 3. 值分类口径
# ══════════════════════════════════════════════════════════════════════


def test_classification_keeps_group_chat_out_of_legacy_bucket():
    module = _load_script_module()
    assert module.classify("oc_0123456789abcdef0123456789abcdef") == module.CLS_CHAT
    assert module.classify("ou_0123456789abcdef0123456789abcdef") == module.CLS_FEISHU
    assert module.classify("on_abc12345") == module.CLS_FEISHU
    assert module.classify("shepherd:example-agent") == module.CLS_ALIAS
    assert module.classify("hermes:example-agent") == module.CLS_ALIAS
    assert module.classify("KPX63VBCSAFCV802") == module.CLS_UID
    assert module.classify("kpx63vbcsvfcv802") == module.CLS_UID_LOWER
    assert module.classify("test_user_005") == module.CLS_OTHER
    assert module.classify("") == module.CLS_EMPTY
    assert module.classify(None) == module.CLS_EMPTY
    # 群键不参与「旧键必须归零」的判据
    assert module.CLS_CHAT not in module.LEGACY_CLASSES


# ══════════════════════════════════════════════════════════════════════
# 4. --apply 幂等
# ══════════════════════════════════════════════════════════════════════


def test_apply_builds_ledger_idempotently(env):
    profiles = Path(env["SHEPHERD_HOME"]) / "profiles"
    for name, uid in (("alpha", "AAAA1111BBBB2222"), ("beta", "CCCC3333DDDD4444")):
        target = profiles / name
        target.mkdir(parents=True)
        (target / "agent.json").write_text(
            json.dumps({"uid": uid, "handle": f"{name}-a", "framework": "shepherd"}),
            encoding="utf-8",
        )

    first = _run(env, "--apply")
    assert first.returncode == 0, first.stderr
    assert "导入身份 2 条" in first.stdout

    second = _run(env, "--apply")
    assert second.returncode == 0, second.stderr
    assert "导入身份 2 条" in second.stdout  # 幂等：重复导入不新增

    ledger = Path(env["SHEPHERD_IDENTITY_DB"])
    conn = sqlite3.connect(ledger)
    assert conn.execute("SELECT count(*) FROM identities").fetchone()[0] == 2
    assert conn.execute("SELECT count(*) FROM identity_legacy_aliases").fetchone()[0] == 2
    conn.close()
    assert (ledger.stat().st_mode & 0o777) == 0o600


# ══════════════════════════════════════════════════════════════════════
# 5/6. 收敛判据
# ══════════════════════════════════════════════════════════════════════


def _converged_env(env: dict[str, str]) -> str:
    uids = _make_ledger(get_identity_db_path(), people=1)
    uid = uids[0]
    _make_runtime(str(env["SHEPHERD_RUNTIME_DB_PATH"]), [(uid, 0), ("ou_demo0app", 40)])
    _make_memory(str(env["SHEPHERD_DB_PATH"]), [(uid, 0), ("shepherd:example-agent", 40)])
    _make_web(str(env["WEB_DB"]), uid=uid)
    _make_flute(env["SHEPHERD_FLUTE_DB"], upgraded=True)
    return uid


def test_verdict_allows_retiring_legacy_keys(env):
    _converged_env(env)
    result = _run(env, "--strict", "--days", "7")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "结论：可以移除旧键" in result.stdout
    assert "近 7 天旧格式新增行数 = 0：0 条" in result.stdout


def test_verdict_waits_while_legacy_keys_are_still_written(env):
    """uid 与旧键同时在写 ⇒ 入口没切干净，必须继续观察（--strict 退出 3）."""
    uid = _converged_env(env)
    _make_runtime(
        str(env["SHEPHERD_RUNTIME_DB_PATH"]),
        [(uid, 0), ("ou_demo0app", 1)],
    )
    result = _run(env, "--strict", "--days", "7")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "结论：尚需观察" in result.stdout
    assert "uid 与旧键在同时写" in result.stdout


def test_flute_not_upgraded_is_pending_not_failure(env):
    """牧笛还是旧主键：结论是「未就绪」而不是「数据不一致」（退出 0）."""
    _make_ledger(get_identity_db_path(), people=1)
    _make_flute(env["SHEPHERD_FLUTE_DB"], upgraded=False)
    result = _run(env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "仍是旧主键" in result.stdout
    assert "未就绪" in result.stdout


# ══════════════════════════════════════════════════════════════════════
# 7. --json
# ══════════════════════════════════════════════════════════════════════


def test_json_output_is_machine_readable(env):
    _converged_env(env)
    result = _run(env, "--json")
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["verdict"] == "可以移除旧键"
    assert payload["ledger"]["bindings_active"] >= 2
    assert payload["scans"] and all("table" in row for row in payload["scans"])
    assert {row["table"] for row in payload["scans"]} >= {"sessions", "memories"}
