"""身份上线脚本（``scripts/identity_rollout.py``）的守门测试 · Rollout CLI guards.

真源：``docs/design/account-identity.md`` §八（迁移）/ ``docs/runbooks/identity-rollout.md``

守七件事（每条都能失败）
------------------------
1. ``--check`` 在未注册状态列出全部 profile、退出码 0
2. ``--register`` 连跑两次幂等：第一次注册 N 个，第二次全部「已注册，跳过」，
   且 ``agent.json`` 字节不变（**不改写**已注册的身份）
3. 注册后的 uid 全集：全部匹配 ``^[0-9A-HJKMNP-TV-Z]{16}$`` 且互不重复
4. ``--verify`` 端到端成功：真实 HTTP，打印的 ``resolved_target`` 等于自身 uid
5. ``--rollback`` 后 ``--check`` 显示未注册，且客户端回落 ``shepherd:<profile>``
6. ``--legacy-report`` 能读命中数（有命中 / 0 命中 / 库缺 / 旧库无身份表都不崩）
7. 「牧笛未启动」「口令缺失」给人话 + 非 0 退出码，**不抛 traceback**

全部在临时 ``SHEPHERD_HOME`` 上跑（**不碰真实实例**）；牧笛是本地假服务
（同 ``tests/test_identity_client.py`` 的做法），断言的是脚本自己的判据。
"""

from __future__ import annotations

import contextlib
import hashlib
import http.server
import json
import os
import re
import stat
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from shepherd import identity

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "identity_rollout.py"
UID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{16}$")
UID_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
INVITE = "invite-" + "0123456789abcdef" * 2


# ══════════════════════════════════════════════════════════════════════
# 假牧笛服务 · Fake flute
# ══════════════════════════════════════════════════════════════════════


class FakeFlute:
    """最小可用的牧笛：注册 / 目录 / 点对点投递。

    只实现脚本真正用到的那三条语义：
      · ``POST /api/v1/agents``：邀请码校验 + handle 唯一（409）
      · ``GET /api/v1/agents/<uid>``：按 uid 回读（404 = 不认识这个 uid）
      · ``POST /api/v1/messages/to``：凭据定发送方、uid 寻址、禁止自发送（400）
    """

    def __init__(self) -> None:
        self.accounts: dict[str, dict] = {}  # uid -> account
        self.by_handle: dict[str, str] = {}
        self.keys: dict[str, str] = {}  # agent_key -> uid
        self.messages: list[dict] = []
        self._seq = 0
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _json(self, status: int, payload: dict) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _body(self) -> dict:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    data = json.loads(raw or b"{}")
                except json.JSONDecodeError:
                    data = {}
                return data if isinstance(data, dict) else {}

            def _principal_uid(self) -> str:
                header = self.headers.get("Authorization") or ""
                if not header.startswith("Bearer "):
                    return ""
                return fake.keys.get(header[len("Bearer "):].strip(), "")

            def do_GET(self) -> None:
                match = re.fullmatch(r"/api/v1/agents/([^/]+)", self.path)
                if not match:
                    return self._json(404, {"error": "not found"})
                wanted = match.group(1).upper()
                account = fake.accounts.get(wanted)
                if not account:
                    return self._json(404, {"error": f"Agent '{wanted}' not found."})
                return self._json(
                    200,
                    {
                        "uid": account["uid"],
                        "handle": account["handle"],
                        "display_name": account["display_name"],
                        "agent_id": account["uid"],
                        "matched_by": "uid",
                    },
                )

            def do_POST(self) -> None:
                body = self._body()
                if self.path == "/api/v1/agents":
                    if str(body.get("invite") or "") != INVITE:
                        return self._json(403, {"error": "Admin token or invite code required."})
                    handle = str(body.get("handle") or "").strip()
                    if not handle or not re.fullmatch(r"[a-z0-9][a-z0-9-]{2,31}", handle):
                        return self._json(400, {"error": "handle 形状不合格"})
                    if handle in fake.by_handle:
                        return self._json(409, {"reason": f"handle 已被占用（{handle}）"})
                    fake._seq += 1
                    uid = "".join(
                        UID_ALPHABET[(fake._seq * 7 + i * 3) % len(UID_ALPHABET)]
                        for i in range(16)
                    )
                    key = f"flute_ak_test{fake._seq}"
                    account = {
                        "uid": uid,
                        "handle": handle,
                        "display_name": str(body.get("display_name") or handle),
                    }
                    fake.accounts[uid] = account
                    fake.by_handle[handle] = uid
                    fake.keys[key] = uid
                    return self._json(
                        201,
                        {
                            "uid": uid,
                            "handle": handle,
                            "display_name": account["display_name"],
                            "agent_id": uid,
                            "agent_key": key,
                        },
                    )
                if self.path == "/api/v1/messages/to":
                    sender = self._principal_uid()
                    if not sender:
                        return self._json(401, {"error": "凭据无效（Authorization: Bearer ***）"})
                    target_value = str(body.get("to") or "").strip()
                    target = fake.accounts.get(target_value.upper()) or fake.accounts.get(
                        fake.by_handle.get(target_value, ""), {}
                    )
                    if not target:
                        return self._json(404, {"error": f"Agent '{target_value}' not found."})
                    if target["uid"] == sender:
                        return self._json(400, {"error": "不能给自己发消息 · Cannot send to self"})
                    fake.messages.append(
                        {"sender": sender, "to": target["uid"], "content": body.get("content")}
                    )
                    return self._json(
                        201,
                        {
                            "message_id": len(fake.messages),
                            "status": "pending",
                            "resolved_target": target["uid"],
                            "resolved_target_handle": target["handle"],
                            "sender_uid": sender,
                        },
                    )
                return self._json(404, {"error": "not found"})

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.httpd.server_address[1])
        self.endpoint = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.httpd.shutdown()
        with contextlib.suppress(Exception):
            self.httpd.server_close()


@pytest.fixture
def flute():
    server = FakeFlute()
    try:
        yield server
    finally:
        server.close()


# ══════════════════════════════════════════════════════════════════════
# 实例夹具 · Instance fixture
# ══════════════════════════════════════════════════════════════════════


@pytest.fixture
def home(tmp_path):
    """两个 profile 的临时实例（+ 一个只启飞书的 profile，验证「跳过」分支）。"""
    base = tmp_path / "shepherd-home"
    for pid, platforms in (
        ("probe-a", "  - flute"),
        ("probe-b", "  - flute"),
        ("feishu-only", "  - feishu"),
    ):
        profile_dir = base / "profiles" / pid
        profile_dir.mkdir(parents=True)
        (profile_dir / "profile.yaml").write_text(
            f"profile:\n  name: {pid} 号探针\ndeployment:\n  platforms:\n{platforms}\n"
            "  flute:\n    endpoint: http://127.0.0.1:9\n",
            encoding="utf-8",
        )
    (base / "agent-invite").write_text(INVITE + "\n", encoding="utf-8")
    os.chmod(base / "agent-invite", 0o600)
    return base


def run_script(home: Path, *args: str, endpoint: str | None = None) -> subprocess.CompletedProcess:
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHONPATH": str(ROOT / "src"),
        "SHEPHERD_HOME": str(home),
        "SHEPHERD_PROFILE": "probe-a",
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    if endpoint:
        env["SHEPHERD_FLUTE_ENDPOINT"] = endpoint
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )


def _uids_in(text: str) -> list[str]:
    return [tok for tok in re.findall(r"[0-9A-Z]{16}", text) if UID_RE.match(tok)]


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ══════════════════════════════════════════════════════════════════════
# ① --check 未注册 · ③ 注册后 uid 形状
# ══════════════════════════════════════════════════════════════════════


def test_check_lists_every_profile_when_unregistered(home):
    result = run_script(home, "--check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "traceback" not in result.stderr.lower()
    for pid in ("probe-a", "probe-b", "feishu-only"):
        assert pid in result.stdout
        assert f"shepherd:{pid}" in result.stdout
    assert "未注册" in result.stdout
    assert "3 个 profile / 0 已注册 / 3 未注册" in result.stdout


def test_register_then_check_shows_valid_unique_uids(home, flute):
    registered = run_script(home, "--register", endpoint=flute.endpoint)
    assert registered.returncode == 0, registered.stdout + registered.stderr
    # 只启飞书的 profile 不注册
    assert not (home / "profiles" / "feishu-only" / "agent.json").exists()

    checked = run_script(home, "--check")
    assert checked.returncode == 0, checked.stdout + checked.stderr
    uids = _uids_in(checked.stdout)
    assert len(uids) == 2, checked.stdout
    assert all(UID_RE.match(u) for u in uids), uids
    assert len(set(uids)) == len(uids), uids
    for pid in ("probe-a", "probe-b"):
        path = home / "profiles" / pid / "agent.json"
        assert path.exists()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


# ══════════════════════════════════════════════════════════════════════
# ② --register 幂等
# ══════════════════════════════════════════════════════════════════════


def test_register_is_idempotent_and_never_rewrites(home, flute):
    first = run_script(home, "--register", endpoint=flute.endpoint)
    assert first.returncode == 0, first.stdout + first.stderr
    files = {pid: home / "profiles" / pid / "agent.json" for pid in ("probe-a", "probe-b")}
    before = {pid: _digest(path) for pid, path in files.items()}
    messages_before = len(flute.messages)

    second = run_script(home, "--register", endpoint=flute.endpoint)
    assert second.returncode == 0, second.stdout + second.stderr
    assert second.stdout.count("已注册，跳过") == 2, second.stdout
    assert "没有需要注册的 profile（全部已注册）" in second.stdout
    # 第二次一次注册请求都没发（幂等不是「再注册一次」）
    assert len(flute.accounts) == 2
    assert len(flute.messages) == messages_before
    assert {pid: _digest(path) for pid, path in files.items()} == before


# ══════════════════════════════════════════════════════════════════════
# ④ --verify 端到端
# ══════════════════════════════════════════════════════════════════════


def test_verify_reports_resolved_target_equal_to_own_uid(home, flute):
    assert run_script(home, "--register", endpoint=flute.endpoint).returncode == 0
    verified = run_script(home, "--verify", endpoint=flute.endpoint)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert "resolved_target=" in verified.stdout
    assert "== 自身 uid" in verified.stdout
    # 每条自测都真的投递到了牧笛（不是本地假判）
    assert len(flute.messages) == 2
    for message in flute.messages:
        assert message["sender"] != message["to"]
    assert "0 失败" in verified.stdout or "汇总：2 通过" in verified.stdout


def test_verify_single_profile_uses_self_send_rejection(home, flute):
    """只有一个已注册 profile 时，用「自发送被拒 400」当 uid 解析判据。"""
    assert run_script(home, "--register", endpoint=flute.endpoint).returncode == 0
    # 回退一个 profile ⇒ 只剩一个已注册
    assert run_script(home, "--rollback", "probe-b").returncode == 0
    verified = run_script(home, "--verify", endpoint=flute.endpoint)
    assert verified.returncode == 0, verified.stdout + verified.stderr
    assert "只有 1 个已注册 profile" in verified.stdout
    assert "uid 解析到自己" in verified.stdout


# ══════════════════════════════════════════════════════════════════════
# ⑤ --rollback
# ══════════════════════════════════════════════════════════════════════


def test_rollback_renames_and_falls_back_to_legacy(home, flute, monkeypatch):
    assert run_script(home, "--register", endpoint=flute.endpoint).returncode == 0
    path = home / "profiles" / "probe-a" / "agent.json"
    backup = home / "profiles" / "probe-a" / "agent.json.bak"
    digest = _digest(path)

    rolled = run_script(home, "--rollback", "probe-a")
    assert rolled.returncode == 0, rolled.stdout + rolled.stderr
    assert "已回退" in rolled.stdout
    assert "重启网关生效" in rolled.stdout
    assert not path.exists()
    assert backup.exists() and stat.S_IMODE(backup.stat().st_mode) == 0o600
    # 凭据不丢：备份内容与回退前逐字节一致
    assert _digest(backup) == digest

    checked = run_script(home, "--check")
    assert "未注册" in checked.stdout
    line = next(ln for ln in checked.stdout.splitlines() if ln.startswith("probe-a"))
    assert "未注册" in line

    # 客户端（真实代码路径）回落 legacy id
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.setenv("SHEPHERD_PROFILE", "probe-a")
    for var in ("SHEPHERD_AGENT_UID", "SHEPHERD_AGENT_KEY"):
        monkeypatch.delenv(var, raising=False)
    assert identity.agent_id("probe-a") == "shepherd:probe-a"
    # 二次回退把上一份备份留档，不覆盖（凭据一份都不丢）
    again = run_script(home, "--rollback", "probe-a")
    assert again.returncode == 0
    assert backup.exists()


def test_rollback_unknown_profile_is_human_error(home):
    result = run_script(home, "--rollback", "no-such-profile")
    assert result.returncode == 2
    assert "没有这个 profile" in result.stdout
    assert "Traceback" not in result.stderr


# ══════════════════════════════════════════════════════════════════════
# ⑥ --legacy-report
# ══════════════════════════════════════════════════════════════════════


def _make_flute_db(
    path: Path, *, with_identity: bool = True, rows: list[tuple[str, str, str, int]] | None = None
) -> None:
    import sqlite3

    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.executescript(
        "CREATE TABLE flute_messages (id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " channel_id TEXT NOT NULL DEFAULT '', sender TEXT NOT NULL DEFAULT '',"
        " content TEXT NOT NULL DEFAULT '', to_name TEXT NOT NULL DEFAULT '',"
        " created_at TEXT DEFAULT (datetime('now','localtime')));"
    )
    if with_identity:
        conn.executescript(
            "CREATE TABLE agent_aliases (alias TEXT PRIMARY KEY, uid TEXT NOT NULL,"
            " note TEXT NOT NULL DEFAULT '', created_at TEXT DEFAULT CURRENT_TIMESTAMP);"
        )
        for alias, uid, note in (
            ("shepherd:probe-a", "9F2KQ7M4XPRT6VWZ", "legacy agent_id（迁移自动登记）"),
            ("probe-a", "9F2KQ7M4XPRT6VWZ", "handle（注册时登记）"),
            ("probe-b-old", "3M8NPQR2TVWX4ZAB", "旧 handle（改名自动登记）"),
        ):
            conn.execute(
                "INSERT INTO agent_aliases (alias, uid, note) VALUES (?,?,?)", (alias, uid, note)
            )
    for sender, to_name, channel_id, days_ago in rows or []:
        conn.execute(
            "INSERT INTO flute_messages (sender, to_name, channel_id, created_at)"
            " VALUES (?, ?, ?, datetime('now','localtime',?))",
            (sender, to_name, channel_id, f"-{days_ago} days"),
        )
    conn.commit()
    conn.close()


def test_legacy_report_counts_hits_and_recommends(home, tmp_path):
    db = tmp_path / "flute" / "flute.db"
    _make_flute_db(
        db,
        rows=[
            # probe-a 的旧 id 两天前还被用（sender 侧）⇒ 保留
            ("shepherd:probe-a", "x", "dm:shepherd:probe-a:dm:x", 2),
            # probe-b-old 只在 20 天前有过一次（近 7 天 0 命中）⇒ 可删
            ("someone", "probe-b-old", "", 20),
            # 私聊频道里出现旧 id 也算命中（端点位置锚定）
            ("someone", "x", "dm:shepherd:probe-a:shepherd:probe-a", 3),
        ],
    )

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--legacy-report", "--json"],
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "PYTHONPATH": str(ROOT / "src"),
            "SHEPHERD_HOME": str(home),
            "SHEPHERD_FLUTE_DB": str(db),
            "PYTHONDONTWRITEBYTECODE": "1",
        },
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "shepherd:probe-a" in result.stdout
    assert "probe-b-old" in result.stdout
    # 有命中的保留、零命中的可删
    assert "可删别名" in result.stdout
    assert "保留" in result.stdout
    assert "连续 7 天 0 命中" in result.stdout
    # 机读副本可解析
    json_lines = [
        json.loads(ln) for ln in result.stdout.splitlines() if ln.strip().startswith("{")
    ]
    assert {row["alias"] for row in json_lines} == {"shepherd:probe-a", "probe-a", "probe-b-old"}
    by_alias = {row["alias"]: row for row in json_lines}
    # 精确匹配：sender/to_name 逐字相等 + dm 频道端点锚定（共 2 条）
    assert by_alias["shepherd:probe-a"]["hits_7d"] == 2
    assert by_alias["shepherd:probe-a"]["deletable"] is False
    # handle 别名不能被 shepherd:probe-a 的消息「蹭」到命中（子串匹配是错的）
    assert by_alias["probe-a"]["hits_7d"] == 0
    assert by_alias["probe-a"]["hits_all"] == 0
    assert by_alias["probe-b-old"]["hits_7d"] == 0
    assert by_alias["probe-b-old"]["hits_30d"] == 1
    assert by_alias["probe-b-old"]["deletable"] is True


def test_legacy_report_flags_zero_traffic_window(home, tmp_path):
    """近 7 天没有任何消息 ⇒ 「0 命中」证据不足，必须明说（别据此删别名）。"""
    db = tmp_path / "quiet" / "flute.db"
    _make_flute_db(db, rows=[("shepherd:probe-a", "x", "", 40)])

    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--legacy-report"],
        capture_output=True,
        text=True,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "PYTHONPATH": str(ROOT / "src"),
            "SHEPHERD_HOME": str(home),
            "SHEPHERD_FLUTE_DB": str(db),
        },
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "只说明没流量" in result.stdout
    assert "别据此删别名" in result.stdout


def test_legacy_report_survives_missing_db_and_old_schema(home, tmp_path):
    missing = run_script(home, "--legacy-report")
    assert missing.returncode == 0, missing.stdout + missing.stderr
    assert "0 命中" in missing.stdout

    old_db = tmp_path / "old" / "flute.db"
    _make_flute_db(old_db, with_identity=False)
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": os.environ.get("HOME", "/tmp"),
        "PYTHONPATH": str(ROOT / "src"),
        "SHEPHERD_HOME": str(home),
        "SHEPHERD_FLUTE_DB": str(old_db),
    }
    old = subprocess.run(
        [sys.executable, str(SCRIPT), "--legacy-report"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )
    assert old.returncode == 0, old.stdout + old.stderr
    assert "还没有身份表" in old.stdout


# ══════════════════════════════════════════════════════════════════════
# ⑦ 异常路径给人话 · 不抛 traceback
# ══════════════════════════════════════════════════════════════════════


def test_register_without_invite_says_what_is_missing(home):
    (home / "agent-invite").unlink()
    result = run_script(home, "--register", endpoint="http://127.0.0.1:9")
    assert result.returncode == 2
    assert "缺少注册口令" in result.stdout
    assert "agent-invite" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_register_with_dead_flute_says_what_to_do(home):
    result = run_script(home, "--register", endpoint="http://127.0.0.1:9")
    assert result.returncode != 0
    assert "牧笛" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr
    # 一个都没写进去（失败不留半死状态）
    assert not (home / "profiles" / "probe-a" / "agent.json").exists()


def test_verify_with_dead_flute_says_what_to_do(home, flute):
    assert run_script(home, "--register", endpoint=flute.endpoint).returncode == 0
    result = run_script(home, "--verify", endpoint="http://127.0.0.1:9")
    assert result.returncode == 2
    assert "牧笛连不上" in result.stdout
    assert "Traceback" not in result.stdout + result.stderr


def test_verify_before_register_is_explicit(home):
    result = run_script(home, "--verify")
    assert result.returncode == 2
    assert "没有已注册的 profile" in result.stdout
