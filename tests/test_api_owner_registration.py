"""owner 适配（030）· 验收独立性的归属来自 ``agent_keys.owner_uid``。

生产故障（卡片背景）：``POST /v1/deliveries/{id}/acceptances`` 判 owner 级独立性，
而生产 ``flow.db`` **没有 accounts 表**、``agent_keys`` 也没有归属列 ⇒ owner 永远解析不到
⇒ 一律 403 ``owner_unknown``。

本文件把**生产形态**造出来（没有 accounts 表，只有 identities + agent_keys），逐条验收：

1. 令牌登记了 owner ⇒ 建验收 201（归属随凭据一路传到判定处）；
2. 令牌没登记 owner ⇒ 403 ``owner_unknown``，消息说明「令牌未登记归属」，
   且不泄露对方 uid；库里不落任何验收行（fail closed 不是「记一半」）；
3. 同一 owner 的两个 uid 互相验收 ⇒ 仍 403 ``self_acceptance_denied``（没有降级成 uid 比较）；
4. 不同 owner ⇒ 201；
5. 生产库**副本**：老形态 ``agent_keys``（无 owner 列）+ 老行 ⇒ ``mint --owner-uid``
   自愈补列、老行默认空串、新令牌可建验收；
6. ``api --check`` 报告里有归属检查项，owner 为空列 uid、不打印哈希；
7. CLI ``rotate`` = 铸新 + 吊销旧（归属继承），``revoke`` 幂等可辨。

机器约束（卡片）：定向测试，``.venv/bin/python -m pytest``，不跑全量。
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

import pytest
from _api_world import AUDIENCE, CURSOR_SECRET, World

from shepherd import identity_ownership as ownership
from shepherd.api import auth as api_auth
from shepherd.api import db as api_db
from shepherd.api import errors as api_errors
from shepherd.api.app import ApiApp, Config
from shepherd.flow import authz, credentials

PRJ = "prj-owner"
STORY = "story-owner"
PHASE = "phase-owner"
TASK = "task-owner"

UID_A = "uid-a"      # 交付人
UID_A2 = "uid-a2"    # A 的分身：同 owner，用来验「自己验自己」
UID_B = "uid-b"      # 独立验收人
UID_C = "uid-c"      # 另一个独立验收人（不同 owner）
OWNER_A = "human-h1"
OWNER_B = "human-h2"
OWNER_C = "human-h3"

ARTIFACT = {"kind": "git_commit", "uri": "repo@deadbeef", "sha256": "a" * 64}

#: 生产形态的旧 ``agent_keys``（025 的 DDL，**没有** owner_uid 列）。
OLD_AGENT_KEYS_DDL = """
CREATE TABLE agent_keys (
  key_hash      TEXT PRIMARY KEY,
  uid           TEXT NOT NULL,
  label         TEXT NOT NULL DEFAULT '',
  aud           TEXT NOT NULL,
  status        TEXT NOT NULL DEFAULT 'active'
                CHECK (status IN ('active','revoked')),
  authz_epoch   INTEGER NOT NULL DEFAULT 0,
  created_at_ms INTEGER NOT NULL,
  expires_at_ms INTEGER,
  revoked_at_ms INTEGER
)
"""


# ── 造「生产形态」的库：没有 accounts / agent_relations，归属只可能在 agent_keys ──


def _production_shaped(world: World) -> None:
    """把 ``World`` 的库改成生产形态。

    - 删掉 ``accounts`` / ``agent_relations``（生产 ``flow.db`` 里没有；契约测试才建）；
    - 建 ``identities``（生产身份账本在 flow.db 侧看到的就是这张，且**没有 owner_uid 列**）。
    """
    conn = world.writer()
    try:
        conn.execute("DROP TABLE IF EXISTS accounts")
        conn.execute("DROP TABLE IF EXISTS agent_relations")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS identities ("
            " uid TEXT PRIMARY KEY,"
            " kind TEXT NOT NULL DEFAULT 'agent',"
            " handle TEXT NOT NULL DEFAULT '',"
            " display_name TEXT NOT NULL DEFAULT '',"
            " status TEXT NOT NULL DEFAULT 'active',"
            " framework TEXT NOT NULL DEFAULT ''"
            ")"
        )
        conn.commit()
    finally:
        conn.close()


def _mint(world: World, uid: str, owner: str, *, role: str, label: str = "") -> str:
    """登记身份行 + 归属绑定 + 铸凭据 + 给项目角色。

    #28 P1a 起智能体凭据上的 ``owner_uid`` **不再是「谁铸了这把钥匙」**，而是
    ``agent_ownership`` 里的 active 绑定 ⇒ 先落绑定再铸（``mint_key`` 从绑定派生）。

    ``owner`` 为空表示「030 时代的老令牌」（凭据行没有归属）：那种令牌按定义**铸不出来**
    了（签发 gate 会拒），所以这里直接写一行老形态凭据 —— 本文件要验的是「老令牌在运行时
    拿不到归属」（fail closed ``owner_unknown``），不是「还能不能造出老令牌」。
    """
    conn = world.writer()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO identities (uid, kind, status) VALUES (?, 'agent', 'active')",
            (uid,),
        )
        if owner:
            world.bind_agent(uid, owner)
            token = credentials.mint_key(conn, uid, aud=AUDIENCE, label=label or uid)
        else:
            token = credentials.API_KEY_PREFIX + "legacy-" + uuid.uuid4().hex
            conn.execute(
                "INSERT INTO agent_keys (key_hash, uid, label, aud, status, authz_epoch,"
                " created_at_ms) VALUES (?, ?, ?, ?, 'active', 0, 1)",
                (credentials.hash_api_key(token), uid, label or uid, AUDIENCE),
            )
        conn.commit()
    finally:
        conn.close()
    world.add_member(uid, role, project_id=PRJ)
    return token


def _seed_project(world: World) -> None:
    world.add_project(PRJ)
    world.add_story(STORY, PRJ)
    world.add_phase(PHASE, STORY)
    world.add_task(TASK, phase_id=PHASE, story_id=STORY)


def _call(app: Any, method: str, target: str, token: str, body: dict[str, Any] | None = None):
    headers = {"Authorization": f"Bearer {token}"}
    payload = b""
    if body is not None:
        payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Idempotency-Key"] = "idem-" + uuid.uuid4().hex
    return app.handle(method, target, headers, payload)


def _deliver(app: Any, token: str) -> dict[str, Any]:
    claimed = _call(app, "POST", f"/v1/tasks/{TASK}/claims", token, {"lease_seconds": 300})
    assert claimed.status == 201, claimed.payload
    delivered = _call(
        app,
        "POST",
        f"/v1/tasks/{TASK}/deliveries",
        token,
        {"fence": claimed.payload["fence"], "artifacts": [dict(ARTIFACT)]},
    )
    assert delivered.status == 201, delivered.payload
    return delivered.payload


def _accept(app: Any, token: str, delivery_id: str, assignee_uid: str):
    return _call(
        app,
        "POST",
        f"/v1/deliveries/{delivery_id}/acceptances",
        token,
        {"assignee_uid": assignee_uid, "criteria_version": "v1"},
    )


def _count(world: World, sql: str, params: tuple[Any, ...] = ()) -> int:
    conn = sqlite3.connect(world.db_path)
    try:
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()


def _owner_of(world: World, uid: str) -> str:
    conn = sqlite3.connect(world.db_path)
    try:
        return authz.owner_uid_of(uid, conn=conn)
    finally:
        conn.close()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """生产形态的 World：有 identities、没有 accounts，归属只在 agent_keys。"""
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    _production_shaped(w)
    _seed_project(w)
    try:
        yield w
    finally:
        w.close()


# ── ① / ④ 有归属 ⇒ 201 ────────────────────────────────────────────────────


def test_acceptance_succeeds_when_both_tokens_register_owner(world: World) -> None:
    token_a = _mint(world, UID_A, OWNER_A, role="developer")
    token_b = _mint(world, UID_B, OWNER_B, role="maintainer")
    assert _owner_of(world, UID_A) == OWNER_A
    assert _owner_of(world, UID_B) == OWNER_B

    delivery = _deliver(world.app, token_a)
    created = _accept(world.app, token_b, delivery["delivery_id"], UID_B)

    assert created.status == 201, created.payload
    assert created.payload["state"] == "open"
    assert created.payload["assignee_uid"] == UID_B
    # 归属确实来自凭据行（没有 accounts 表也能判）
    row = sqlite3.connect(world.db_path).execute(
        "SELECT uid, owner_uid, status FROM agent_keys ORDER BY uid"
    ).fetchall()
    assert (UID_A, OWNER_A, "active") in row
    assert (UID_B, OWNER_B, "active") in row


def test_different_owner_is_accepted(world: World) -> None:
    """④ 不同 owner（第三方主体）⇒ 201（与 ① 同一判据，换一对主体避免同一条路径的自证）。"""
    token_a = _mint(world, UID_A, OWNER_A, role="developer")
    token_c = _mint(world, UID_C, OWNER_C, role="maintainer")
    delivery = _deliver(world.app, token_a)

    created = _accept(world.app, token_c, delivery["delivery_id"], UID_C)
    assert created.status == 201, created.payload
    assert created.payload["assignee_uid"] == UID_C


# ── ② 无归属 ⇒ 403（fail closed，不降级）────────────────────────────────
#
# #28 P1b 起这一档**被归属级提前拦下**：老令牌（``owner_uid`` 空 + ``authz_revision=0``
# + 账本里没有绑定）不再走到验收独立性判定，而是在第三级就给 ``agent_not_bound``。
# 两个码都是 403、都 fail closed、都不落数据 —— 断言跟着收紧，但**判据不变**：
# 「拿不到归属事实 ⇒ 拒绝」，绝不退化成 uid 级比较。


def test_token_without_owner_fails_closed_and_leaks_nobody(world: World) -> None:
    token_a = _mint(world, UID_A, OWNER_A, role="developer")
    token_b = _mint(world, UID_B, "", role="maintainer")  # 老令牌：没登记归属
    assert _owner_of(world, UID_B) == ""

    delivery = _deliver(world.app, token_a)
    denied = _accept(world.app, token_b, delivery["delivery_id"], UID_B)

    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "agent_not_bound"
    assert denied.payload["details"]["failed_level"] == "ownership"
    # 🔴 不泄露他人信息：交付人 uid 不出现在信封里（details / message 都不许）
    envelope = json.dumps(denied.payload, ensure_ascii=False)
    assert UID_A not in envelope, envelope
    # fail closed：一行验收都没落
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 0


def test_missing_owner_never_degrades_to_uid_comparison(world: World) -> None:
    """两个不同 uid、都缺归属 ⇒ **两边都动不了**（严禁 uid 级降级）。

    #28 P1b 之后「缺归属」比验收独立性判得更早：不是「两个没主的人互相验收被拒」，
    而是「没主的人连领任务都过不去」。判据没变（拿不到归属 ⇒ 拒），只是拦得更前。
    """
    token_a = _mint(world, UID_A, "", role="developer")
    token_b = _mint(world, UID_B, "", role="maintainer")

    for token in (token_a, token_b):
        claimed = _call(
            world.app, "POST", f"/v1/tasks/{TASK}/claims", token, {"lease_seconds": 60}
        )
        assert claimed.status == 403, claimed.payload
        assert claimed.payload["code"] == "agent_not_bound"
        assert claimed.payload["code"] != "self_acceptance_denied"

    assert _count(world, "SELECT COUNT(*) FROM task_claims") == 0
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 0


# ── ③ 同 owner 的两个 uid 互相验收 ⇒ 仍拒 ────────────────────────────────


def test_same_owner_two_uids_still_denied(world: World) -> None:
    token_a = _mint(world, UID_A, OWNER_A, role="developer")
    token_a2 = _mint(world, UID_A2, OWNER_A, role="maintainer")

    delivery = _deliver(world.app, token_a)
    denied = _accept(world.app, token_a2, delivery["delivery_id"], UID_A2)

    assert denied.status == 403, denied.payload
    assert denied.payload["code"] == "self_acceptance_denied"
    assert _count(world, "SELECT COUNT(*) FROM acceptance_tasks") == 0


# ── ⑤ 生产库副本：老表自愈 + mint 带 owner ⇒ 建验收成功 ──────────────────

LEGACY_TOKEN = "shepk_legacy_without_owner"
LEGACY_UID = "uid-legacy"


def test_production_copy_self_heals_and_accepts(world: World, tmp_path, capsys) -> None:
    """把库降成 025 形态（agent_keys 无 owner 列 + 一条老 active 行），再复制一份当生产副本。"""
    conn = world.writer()
    try:
        conn.execute("DROP TABLE agent_keys")
        conn.executescript(OLD_AGENT_KEYS_DDL)
        conn.execute(
            "INSERT INTO agent_keys (key_hash, uid, label, aud, status, authz_epoch,"
            " created_at_ms) VALUES (?, ?, 'legacy', ?, 'active', 0, 1)",
            (credentials.hash_api_key(LEGACY_TOKEN), LEGACY_UID, AUDIENCE),
        )
        conn.execute(
            "INSERT OR REPLACE INTO identities (uid, kind, status) VALUES (?, 'agent', 'active')",
            (LEGACY_UID,),
        )
        for uid in (UID_A, UID_B):
            conn.execute(
                "INSERT OR REPLACE INTO identities (uid, kind, status)"
                " VALUES (?, 'agent', 'active')",
                (uid,),
            )
        conn.commit()
    finally:
        conn.close()

    copy_path = str(tmp_path / "flow-prod-copy.db")
    world.add_member(UID_A, "developer", project_id=PRJ)
    world.add_member(UID_B, "maintainer", project_id=PRJ)
    # 归属的真相在身份账本里（#28 P0 之后）：先有 active 绑定，才签得出带归属的凭据
    world.bind_agent(UID_A, OWNER_A)
    world.bind_agent(
        UID_B,
        OWNER_B,
        grants=(*ownership.SELF_SCOPES, "task:manage"),
    )
    source = sqlite3.connect(world.db_path)
    target = sqlite3.connect(copy_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()

    # CLI：给两个主体铸带归属的令牌（老库上自愈补列）
    # 先确认「列还没补」时 --check 的同款报告会 WARN（不是静默放过）
    pre_conn, pre_readonly = api_db.connect_readonly(copy_path)
    try:
        pre_report = api_db.readiness(pre_conn, strict_readonly=pre_readonly)
    finally:
        api_db.close_quietly(pre_conn)
    assert pre_report["agent_key_owner"]["column_present"] is False
    assert pre_report["agent_key_owner"]["missing_owner_uids"] == [LEGACY_UID]
    assert any("column_missing" in item for item in pre_report["warnings"])

    for uid, owner, label in ((UID_A, OWNER_A, "a"), (UID_B, OWNER_B, "b")):
        code = credentials.main(
            [
                "mint",
                "--db",
                copy_path,
                "--uid",
                uid,
                "--owner-uid",
                owner,
                "--aud",
                AUDIENCE,
                "--label",
                label,
            ]
        )
        assert code == 0
    printed = capsys.readouterr().out.strip().splitlines()
    token_a, token_b = printed[-2], printed[-1]
    assert token_a.startswith(credentials.API_KEY_PREFIX)

    copy_conn = sqlite3.connect(copy_path)
    copy_conn.row_factory = sqlite3.Row
    try:
        columns = {row[1] for row in copy_conn.execute("PRAGMA table_info(agent_keys)")}
        assert "owner_uid" in columns
        legacy = copy_conn.execute(
            "SELECT owner_uid, status FROM agent_keys WHERE uid = ?", (LEGACY_UID,)
        ).fetchone()
        assert dict(legacy) == {"owner_uid": "", "status": "active"}  # 老行如实空串
        # 老令牌没有归属 ⇒ 仍然不可用（绝不给默认值）
        assert credentials.owner_uid_for(copy_conn, LEGACY_UID) == ""
        # 新令牌的归属落库
        assert credentials.owner_uid_for(copy_conn, UID_A) == OWNER_A
    finally:
        copy_conn.close()

    app = ApiApp(
        Config(
            db_path=copy_path,
            audience=AUDIENCE,
            cursor_secret=CURSOR_SECRET,
            audit_path=str(tmp_path / "copy-audit.db"),
        )
    )
    delivery = _deliver(app, token_a)
    created = _accept(app, token_b, delivery["delivery_id"], UID_B)
    assert created.status == 201, created.payload

    # 老令牌仍然过不了认证之后的归属判定（owner_uid 空 ⇒ owner_unknown）
    copy_conn = sqlite3.connect(copy_path)
    try:
        assert authz.owner_uid_of(LEGACY_UID, conn=copy_conn) == ""
    finally:
        copy_conn.close()


# ── ⑥ api --check / readiness：WARN 并列出 uid，不打印哈希 ────────────────


def test_readiness_warns_about_keys_without_owner(world: World) -> None:
    _mint(world, UID_A, OWNER_A, role="developer")
    _mint(world, UID_B, "", role="maintainer")

    conn, readonly = api_db.connect_readonly(world.db_path)
    try:
        report = api_db.readiness(conn, strict_readonly=readonly)
    finally:
        api_db.close_quietly(conn)

    assert report["agent_key_owner"]["checked"] is True
    assert report["agent_key_owner"]["column_present"] is True
    assert report["agent_key_owner"]["missing_owner_uids"] == [UID_B]
    joined = " ".join(report["warnings"])
    assert "agent_keys_owner_missing" in joined and UID_B in joined
    assert UID_A not in joined
    # 只是 WARN：就绪结论不受影响
    assert report["ready"] is True

    # ``python -m shepherd.api --check`` 走同一份报告
    from shepherd.api.__main__ import _readiness

    cli_report = _readiness(Config(db_path=world.db_path, audience=AUDIENCE))
    assert cli_report["agent_key_owner"]["missing_owner_uids"] == [UID_B]
    assert any("agent_keys_owner_missing" in item for item in cli_report["warnings"])


# ── ⑥b 归属体检语义（#162）：过期空行 / 已登记 uid 的新空行都不报缺 ────────


def _owner_check_conn(tmp_path, rows: list[tuple[str, str, int | None]]):
    """最小 ``agent_keys`` 假库：``rows`` = ``[(uid, owner_uid, expires_at_ms)]``。"""
    conn = sqlite3.connect(str(tmp_path / "owner-check.db"))
    conn.executescript(
        "CREATE TABLE agent_keys (key_hash TEXT PRIMARY KEY, uid TEXT NOT NULL,"
        " label TEXT NOT NULL DEFAULT '', owner_uid TEXT NOT NULL DEFAULT '',"
        " aud TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'active',"
        " authz_epoch INTEGER NOT NULL DEFAULT 0, created_at_ms INTEGER NOT NULL,"
        " expires_at_ms INTEGER, revoked_at_ms INTEGER);"
    )
    for index, (uid, owner, expires) in enumerate(rows):
        conn.execute(
            "INSERT INTO agent_keys (key_hash, uid, owner_uid, aud, status,"
            " created_at_ms, expires_at_ms) VALUES (?, ?, ?, ?, 'active', ?, ?)",
            (f"hash-{index}", uid, owner, AUDIENCE, index, expires),
        )
    conn.commit()
    return conn


def test_owner_report_ignores_expired_empty_rows_and_registered_uids(tmp_path) -> None:
    now = 10_000
    conn = _owner_check_conn(
        tmp_path,
        [
            ("u-expired-empty", "", now - 1),   # 过期空行：惰性过期的门户短票
            ("u-registered", "u-registered", None),  # 已登记的非空 owner 行
            ("u-registered", "", None),         # 后来新铸的空行：不毒化判定
            ("u-bare", "", None),               # 真缺口
            ("u-forever", "", None),            # 不过期的空行：真缺口
        ],
    )
    try:
        report = api_db.agent_key_owner_report(conn, now_ms=now)
        assert report["missing_owner_uids"] == ["u-bare", "u-forever"]
        warnings = api_db._owner_warnings(report)
        joined = " ".join(warnings)
        assert "2 个 active uid" in joined
        assert "python -m shepherd.flow.credentials mint/rotate --owner-uid" in joined
        assert "u-expired-empty" not in joined
        assert "u-registered" not in joined
    finally:
        conn.close()


def test_owner_report_all_clear_after_portal_style_rows(tmp_path) -> None:
    now = 10_000
    conn = _owner_check_conn(
        tmp_path,
        [
            ("u-human", "", None),          # 历史空行（无过期）——已登记 uid 不报缺
            ("u-human", "u-human", now + 60_000),  # 门户换票写入的自身归属
            ("u-old", "", now - 1),         # 过期的空行
        ],
    )
    try:
        report = api_db.agent_key_owner_report(conn, now_ms=now)
        assert report["missing_owner_uids"] == []
        assert api_db._owner_warnings(report) == []
    finally:
        conn.close()


# ── ⑦ CLI rotate / revoke：轮换 = 铸新 + 吊销旧（归属继承）────────────────


def test_rotate_mints_new_revokes_old_and_keeps_owner(world: World, capsys) -> None:
    conn = world.writer()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO identities (uid, kind, status) VALUES (?, 'agent', 'active')",
            (UID_A,),
        )
        world.bind_agent(UID_A, OWNER_A)  # 归属由绑定派生（#28 P1a）
        old = credentials.mint_key(
            conn,
            UID_A,
            aud=AUDIENCE,
            label="box-1",
            ttl_seconds=3600,
        )
        conn.commit()
    finally:
        conn.close()

    code = credentials.main(["rotate", "--db", world.db_path, "--key", old])
    assert code == 0
    fresh = capsys.readouterr().out.strip().splitlines()[-1]
    assert fresh.startswith(credentials.API_KEY_PREFIX) and fresh != old

    conn = world.writer()
    try:
        old_row = conn.execute(
            "SELECT status, revoked_at_ms FROM agent_keys WHERE key_hash = ?",
            (credentials.hash_api_key(old),),
        ).fetchone()
        assert old_row["status"] == "revoked" and old_row["revoked_at_ms"]
        new_row = conn.execute(
            "SELECT uid, owner_uid, label, status, expires_at_ms FROM agent_keys"
            " WHERE key_hash = ?",
            (credentials.hash_api_key(fresh),),
        ).fetchone()
        assert new_row["uid"] == UID_A
        assert new_row["owner_uid"] == OWNER_A  # 从当前绑定派生（轮换不丢归属）
        assert new_row["label"] == "box-1"
        assert new_row["status"] == "active"
        assert new_row["expires_at_ms"] is not None  # 有效期继承（不会变成不过期）

        # 新令牌可认证并带出归属；旧令牌 key_revoked（1 级就拒，连账号都不用查）
        credential = api_auth.resolve_credential(conn, fresh, audience=AUDIENCE)
        assert credential.owner_uid == OWNER_A
        with pytest.raises(api_errors.ApiError) as excinfo:
            api_auth.resolve_credential(conn, old, audience=AUDIENCE)
        assert excinfo.value.code == "unauthorized"
        assert excinfo.value.details.get("reason") == "key_revoked"
    finally:
        conn.close()

    # 已吊销的旧令牌不能再轮换；revoke 幂等给出可辨输出
    assert credentials.main(["rotate", "--db", world.db_path, "--key", old]) == 1
    capsys.readouterr()
    assert credentials.main(["revoke", "--db", world.db_path, "--key", fresh]) == 0
    assert "revoked" in capsys.readouterr().out
    assert credentials.main(["revoke", "--db", world.db_path, "--key", fresh]) == 1
    assert "not_found" in capsys.readouterr().out

    # list 不打印哈希，但要看得见归属
    assert credentials.main(["list", "--db", world.db_path, "--uid", UID_A]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert listing and all(row["owner_uid"] == OWNER_A for row in listing)
    assert all("key_hash" not in row for row in listing)


def test_rotate_refuses_expired_key(world: World, capsys) -> None:
    conn = world.writer()
    try:
        conn.execute(
            "INSERT OR REPLACE INTO identities (uid, kind, status) VALUES (?, 'agent', 'active')",
            (UID_A,),
        )
        world.bind_agent(UID_A, OWNER_A)  # 归属由绑定派生（#28 P1a）
        expired = credentials.mint_key(
            conn,
            UID_A,
            aud=AUDIENCE,
            ttl_seconds=60,
            now_ms=1_700_000_000_000,
        )
        conn.commit()
    finally:
        conn.close()

    assert credentials.main(["rotate", "--db", world.db_path, "--key", expired]) == 1
    assert "过期" in capsys.readouterr().err
    # 旧令牌原样保留（没被吊销、也没铸出新的）
    assert _count(world, "SELECT COUNT(*) FROM agent_keys") == 1
