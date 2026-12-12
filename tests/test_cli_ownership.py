"""归属 P1c · ``shepherd ownership`` CLI（shepherd-flow#28 P1c）

真源：``docs/design/agent-ownership.md`` §五（领域层入口）/ §七「存量数据的 reconcile」

本组用例只验**命令行这一层**（领域状态机在 ``test_identity_ownership.py``、
运行时 gate 在 ``test_subjects_ownership_gate.py``），钉三件事：

1. **五组命令真的有输出**：request → confirm → show → list → revoke 全链路走通，
   ``--help`` 与 dispatch 接得上（不是「解析了参数但没人接」）；
2. **一次性 token**：只在首次 request 的输出里出现；同键幂等重放**不重显**；
   非目标 owner 确认 ⇒ 退出码 2 + stderr 稳定 code；
3. **只读命令真的只读**：``show`` / ``list`` 不建账本，``reconcile`` 跑完
   ``flow.db`` 与 ``identity.db`` 一个字节都不变。

纪律：身份库与 flow 库一律落 ``tmp_path``（``SHEPHERD_IDENTITY_DB`` +
``SHEPHERD_FLOW_DB_PATH``），绝不碰 ``$SHEPHERD_HOME`` 里的生产库；uid / token 全是假值。
"""

from __future__ import annotations

import hashlib
import re
import sqlite3
import sys
from pathlib import Path

import pytest

import shepherd.cli as cli
from shepherd.flow import db as flow_db
from shepherd.identity_ownership import OwnershipStore
from shepherd.identity_store import IdentityStore

AGENT = "AGENT00000000001"
AGENT2 = "AGENT00000000002"
OWNER = "PERSN00000000001"
STRANGER = "PERSN00000000002"
HUMAN = "PERSN00000000003"


# ── 夹具 · Fixtures ──────────────────────────────────────────────────


@pytest.fixture(autouse=True)
def sandbox(tmp_path, monkeypatch) -> dict[str, Path]:
    """隔离的 ``SHEPHERD_HOME``：identity.db / flow.db 都在 tmp_path 下。"""
    data = tmp_path / "data"
    data.mkdir()
    identity = data / "identity.db"
    flow = data / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(identity))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "DB_PATH", str(flow))
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", str(flow))
    return {"identity": identity, "flow": flow, "root": tmp_path}


def run_cli(monkeypatch, *argv: str) -> int:
    """走**真的** argparse + dispatch（不直接调 handler，避免「解析漏接」蒙过去）。"""
    monkeypatch.setattr(sys, "argv", ["shepherd", *argv])
    args = cli._parse_args()
    rc = cli._handle_subcommand(args)
    assert rc is not None, f"子命令没接上 dispatch：{argv!r}"
    return rc


def _request_id(output: str) -> str:
    match = re.search(r"request created: ([0-9a-f]+)", output)
    assert match, f"输出里没有 request_id：\n{output}"
    return match.group(1)


def _field(output: str, name: str) -> str:
    """取 ``  <name>   <value>`` 形态里的第一个 value（上屏格式的唯一契约）。"""
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == name:
            return parts[1]
    raise AssertionError(f"输出里没有字段 {name!r}：\n{output}")


def _owners_readme(output: str) -> list[str]:
    return [line for line in output.splitlines() if "⇒" in line]


def _db_bytes(path: Path) -> dict[str, str]:
    """库文件（含 WAL 边车）的摘要 —— 用来证明「只读命令没写一个字节」。"""
    digests = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(path) + suffix)
        if candidate.exists():
            digests[suffix or "main"] = hashlib.sha256(candidate.read_bytes()).hexdigest()
    return digests


def _insert_key(
    db: str,
    uid: str,
    *,
    owner: str = "",
    revision: int = 0,
    label: str = "test-key",
) -> None:
    """直接在 flow.db 里插一行 agent_keys（模拟存量凭据，不走 mint_key 的 gate）。"""
    conn = sqlite3.connect(db)
    try:
        conn.execute(
            "INSERT INTO agent_keys (key_hash, uid, label, owner_uid, aud, status,"
            " authz_epoch, created_at_ms, expires_at_ms, revoked_at_ms, authz_revision)"
            " VALUES (?, ?, ?, ?, 'kernel-api', 'active', 0, 1, NULL, NULL, ?)",
            (
                hashlib.sha256(f"{uid}:{label}".encode()).hexdigest(),
                uid,
                label,
                owner,
                revision,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def _seed_identities(*pairs: tuple[str, str]) -> None:
    with IdentityStore() as store:
        for uid, kind in pairs:
            store.create_identity(kind, uid=uid, handle=f"h-{uid[-4:].lower()}")


# ── ① 全链路：request → confirm → show → list → revoke ─────────────────


def test_full_chain_request_confirm_show_revoke(monkeypatch, capsys, sandbox):
    rc = run_cli(
        monkeypatch, "ownership", "request",
        "--agent", AGENT, "--owner", OWNER, "--ttl", "900",
        "--idempotency-key", "chain-1",
    )
    out = capsys.readouterr().out
    assert rc == 0
    request_id = _request_id(out)
    token = _field(out, "claim_token")
    assert len(token) > 20
    assert _field(out, "expires_at") != "—"
    assert _field(out, "idempotency_key") == "chain-1"
    # token 只落哈希：库里能查到 sha256，查不到明文
    from shepherd.identity_ownership import hash_token

    raw = sandbox["identity"].read_bytes()
    assert hash_token(token).encode() in raw
    assert token.encode() not in raw

    # 确认之前：show 必须说「没有绑定」而不是打印空表
    assert run_cli(monkeypatch, "ownership", "show", "--agent", AGENT) == 1
    err = capsys.readouterr().err
    assert "agent_not_bound" in err

    # confirm：只有目标 owner 能确认（这里就是本人）
    assert run_cli(
        monkeypatch, "ownership", "confirm",
        "--request", request_id, "--actor", OWNER, "--grant", "project:read",
    ) == 0
    out = capsys.readouterr().out
    assert AGENT in out and OWNER in out
    assert _field(out, "revision") == "1"
    assert _field(out, "status") == "active"
    assert "issue:read" in out and "project:read" in out  # 默认 self 七项 ∪ --grant

    # show：绑定 + 授权都读得出来
    assert run_cli(monkeypatch, "ownership", "show", "--agent", AGENT) == 0
    out = capsys.readouterr().out
    assert _field(out, "owner") == OWNER
    assert _field(out, "revision") == "1"
    assert _field(out, "status") == "active"
    assert "file:write" in out

    # list：owner 名下的 agent 看得见
    assert run_cli(monkeypatch, "ownership", "list", "--owner", OWNER) == 0
    out = capsys.readouterr().out
    assert AGENT in out and "active" in out

    # revoke：revision += 1（旧 revision 的凭据下一次请求即 stale）
    assert run_cli(
        monkeypatch, "ownership", "revoke",
        "--agent", AGENT, "--actor", OWNER, "--reason", "转手",
    ) == 0
    out = capsys.readouterr().out
    assert _field(out, "status") == "revoked"
    assert _field(out, "revision") == "2"
    assert _field(out, "actor_kind") == "human"

    # 撤销后：show 还是能看（带警示），list 默认不列、--include-revoked 才列
    assert run_cli(monkeypatch, "ownership", "show", "--agent", AGENT) == 0
    out = capsys.readouterr().out
    assert _field(out, "status") == "revoked"
    assert "不是 active" in out

    assert run_cli(monkeypatch, "ownership", "list", "--owner", OWNER) == 0
    assert AGENT not in capsys.readouterr().out
    assert run_cli(
        monkeypatch, "ownership", "list", "--owner", OWNER, "--include-revoked"
    ) == 0
    out = capsys.readouterr().out
    assert AGENT in out and "revoked" in out

    # 审计轨迹：request → confirm → revoke 各一条，顺序不变
    with OwnershipStore() as store:
        actions = [event["action"] for event in store.list_events(AGENT)]
    assert actions == ["request", "confirm", "revoke"]


def test_revoke_by_admin_uses_admin_actor_kind(monkeypatch, capsys, sandbox):
    assert run_cli(
        monkeypatch, "ownership", "request",
        "--agent", AGENT, "--owner", OWNER, "--idempotency-key", "admin-1",
    ) == 0
    request_id = _request_id(capsys.readouterr().out)
    assert run_cli(
        monkeypatch, "ownership", "confirm", "--request", request_id, "--actor", OWNER
    ) == 0
    capsys.readouterr()

    # 管理员不是 owner 本人，也能撤 —— 但只能撤，不能建绑定
    assert run_cli(
        monkeypatch, "ownership", "revoke",
        "--agent", AGENT, "--actor", STRANGER, "--admin", "--reason", "安全事件",
    ) == 0
    out = capsys.readouterr().out
    assert _field(out, "actor_kind") == "admin"
    assert _field(out, "status") == "revoked"

    with OwnershipStore() as store:
        actions = [event["action"] for event in store.list_events(AGENT)]
    assert actions == ["request", "confirm", "revoke"]

    # 幂等：再撤一次不写第二遍事件、不再加 revision
    assert run_cli(
        monkeypatch, "ownership", "revoke",
        "--agent", AGENT, "--actor", STRANGER, "--admin",
    ) == 0
    out = capsys.readouterr().out
    assert "幂等" in out
    assert _field(out, "revision") == "2"
    with OwnershipStore() as store:
        assert len(store.list_events(AGENT)) == 3


# ── ② 幂等重放不重显 token / 非目标 owner 退出码 2 ─────────────────────


def test_request_replay_does_not_reprint_token(monkeypatch, capsys, sandbox):
    assert run_cli(
        monkeypatch, "ownership", "request",
        "--agent", AGENT, "--owner", OWNER, "--idempotency-key", "replay-1",
    ) == 0
    first = capsys.readouterr().out
    token = _field(first, "claim_token")

    assert run_cli(
        monkeypatch, "ownership", "request",
        "--agent", AGENT, "--owner", OWNER, "--idempotency-key", "replay-1",
    ) == 0
    second = capsys.readouterr().out
    assert _request_id(second) == _request_id(first)
    assert token not in second
    assert "幂等重放" in second and "token 不再回显" in second


def test_confirm_by_foreign_owner_exits_2(monkeypatch, capsys, sandbox):
    assert run_cli(
        monkeypatch, "ownership", "request",
        "--agent", AGENT, "--owner", OWNER, "--idempotency-key", "foreign-1",
    ) == 0
    request_id = _request_id(capsys.readouterr().out)

    rc = run_cli(
        monkeypatch, "ownership", "confirm", "--request", request_id, "--actor", STRANGER
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "Error: [not_target_owner]" in captured.err

    # 请求仍是 pending：目标 owner 本人还能确认
    assert run_cli(
        monkeypatch, "ownership", "confirm", "--request", request_id, "--actor", OWNER
    ) == 0
    capsys.readouterr()

    # 未知 request_id / 未知作用域：都是稳定 code + 退出码 2
    assert run_cli(
        monkeypatch, "ownership", "confirm", "--request", "nope", "--actor", OWNER
    ) == 2
    assert "request_not_found" in capsys.readouterr().err
    assert run_cli(
        monkeypatch, "ownership", "request",
        "--agent", AGENT2, "--owner", OWNER, "--idempotency-key", "scope-1",
    ) == 0
    rid2 = _request_id(capsys.readouterr().out)
    assert run_cli(
        monkeypatch, "ownership", "confirm",
        "--request", rid2, "--actor", OWNER, "--grant", "ownership:manage",
    ) == 2
    assert "scope_not_grantable" in capsys.readouterr().err


# ── ③ 只读命令：不建库、不改库 ────────────────────────────────────────


def test_show_and_list_do_not_create_ledger(monkeypatch, capsys, sandbox):
    assert run_cli(monkeypatch, "ownership", "show", "--agent", AGENT) == 1
    assert "agent_not_bound" in capsys.readouterr().err
    assert run_cli(monkeypatch, "ownership", "list", "--owner", OWNER) == 0
    assert "没有" in capsys.readouterr().out
    # 「查一下」不该留下一个空账本
    assert not sandbox["identity"].exists()


def test_reconcile_reports_legacy_keys_without_writing(monkeypatch, capsys, sandbox):
    flow_path = str(sandbox["flow"])
    flow_db.ensure_schema(flow_path)
    _seed_identities((AGENT, "agent"), (AGENT2, "agent"), (HUMAN, "human"))

    # 存量：AGENT 两把 key 都没有 revision，其中一把也没登记 owner；
    # AGENT2 revision=0 但登记了 owner
    _insert_key(flow_path, AGENT, owner=OWNER, label="host-a")
    _insert_key(flow_path, AGENT, label="host-b")
    _insert_key(flow_path, AGENT2, owner=OWNER)
    # 人类主体的 key 哪怕 revision=0 也不在本盘点范围
    _insert_key(flow_path, HUMAN)

    # AGENT2 已经有 active 绑定（revision=3）⇒ 建议只需重铸
    with OwnershipStore() as store:
        request_id, _token = store.request_binding(
            AGENT2, OWNER, idempotency_key="reconcile-1"
        )
        binding = store.confirm(request_id, OWNER)
        for _ in range(2):
            binding = store.set_grants(AGENT2, OWNER, ["issue:read"])
    assert binding.revision == 3

    before = (_db_bytes(sandbox["flow"]), _db_bytes(sandbox["identity"]))
    assert run_cli(monkeypatch, "ownership", "reconcile") == 0
    out = capsys.readouterr().out
    after = (_db_bytes(sandbox["flow"]), _db_bytes(sandbox["identity"]))

    # 报告内容：按 uid 聚合 + 给可执行命令
    assert AGENT in out and AGENT2 in out
    assert HUMAN not in out
    assert "keys=2" in out and "keys=1" in out
    assert "rev0=2" in out and "no_owner=1" in out
    assert f"shepherd ownership request --agent {AGENT} --owner {OWNER}" in out
    assert f"--actor {OWNER}" in out
    assert "只需重铸凭据" in out and "revision=3" in out
    assert len(_owners_readme(out)) >= 4

    # 只读：两个库一个字节都没变（含 WAL 边车）
    assert after == before


def test_reconcile_dry_run_flag_is_same_behaviour(monkeypatch, capsys, sandbox):
    flow_path = str(sandbox["flow"])
    flow_db.ensure_schema(flow_path)
    _seed_identities((AGENT, "agent"))
    _insert_key(flow_path, AGENT)
    before = _db_bytes(sandbox["flow"])
    assert run_cli(monkeypatch, "ownership", "reconcile", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "只读" in out and AGENT in out
    assert _db_bytes(sandbox["flow"]) == before


def test_reconcile_missing_flow_db_exits_1(monkeypatch, capsys, sandbox):
    rc = run_cli(monkeypatch, "ownership", "reconcile")
    err = capsys.readouterr().err
    assert rc == 1
    assert "不建库" in err
    assert not sandbox["flow"].exists()  # 没有顺手建一个空库


def test_ownership_help_lists_five_groups(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["shepherd", "ownership", "--help"])
    with pytest.raises(SystemExit) as excinfo:
        cli._parse_args()
    assert excinfo.value.code == 0
    out = capsys.readouterr().out
    for action in (
        "request",
        "confirm",
        "revoke",
        "show",
        "list",
        "reconcile",
        "backfill-grants",
    ):
        assert action in out


# ── ④ 条件更新冲突（#28 P3）：退出码 2 + 稳定 code，不是堆栈 ──────────────


@pytest.mark.parametrize(
    ("argv", "method"),
    [
        (("ownership", "revoke", "--agent", AGENT, "--actor", OWNER), "revoke"),
        (("ownership", "confirm", "--request", "deadbeef", "--actor", OWNER), "confirm"),
    ],
)
def test_revision_conflict_exits_2_with_stable_code(
    monkeypatch, capsys, sandbox, argv, method
):
    """CAS 失败是**领域拒绝**：同一档退出码（2）+ ``[revision_conflict]``，不吐堆栈。

    为什么在这里只验「映射」而不验「怎么并发出来的」：制造那一版要靠注入竞争写
    （见 ``test_identity_ownership.py`` 的 ``_inject_competing_update``），CLI 这层
    的职责只有一件 —— 把领域码原样交给使用者，退出码别落进 1（「查不到」）或抛异常。
    """
    from shepherd import identity_ownership as ownership_module

    def conflicted(*_args, **_kwargs):
        raise ownership_module.OwnershipError(
            ownership_module.CODE_REVISION_CONFLICT, "绑定已被并发改动，请重新读取后再试"
        )

    monkeypatch.setattr(ownership_module.OwnershipStore, method, conflicted)

    rc = run_cli(monkeypatch, *argv)
    captured = capsys.readouterr()

    assert rc == 2
    assert "Error: [revision_conflict]" in captured.err
    assert "Traceback" not in captured.err


# ── #51 P5a · ``ownership backfill-grants`` ──────────────────────────


def _seed_zero_grant_agent(agent: str = AGENT, owner: str = OWNER) -> None:
    """造「有 active 绑定、零授权」的智能体（P5a 之前直接写表留下的形态）。"""
    _seed_identities((agent, "agent"))
    with OwnershipStore() as store:
        request_id, _token = store.request_binding(agent, owner, idempotency_key=f"bf-{agent}")
        store.confirm(request_id, owner)
        store.set_grants(agent, owner, [])


def _grants_of(agent: str) -> set[tuple[str, str]]:
    with OwnershipStore() as store:
        return {(grant.scope, grant.acting_as) for grant in store.list_grants(agent)}


def test_backfill_grants_defaults_to_a_dry_run(monkeypatch, capsys, sandbox):
    """缺省**只报告**：报告要点名 agent、给出下一步命令，但库里一行都不写。"""
    _seed_zero_grant_agent()
    before = _db_bytes(sandbox["identity"])

    assert run_cli(monkeypatch, "ownership", "backfill-grants") == 0
    out = capsys.readouterr().out

    assert AGENT in out
    assert "dry run" in out
    assert "--apply" in out
    assert _grants_of(AGENT) == set()
    assert _db_bytes(sandbox["identity"]) == before


def test_backfill_grants_apply_writes_the_default_seven(monkeypatch, capsys, sandbox):
    """``--apply`` 才写库：补上默认 self 七项，且不带任何 owner 作用域。"""
    from shepherd.identity_ownership import DEFAULT_SELF_GRANTS

    _seed_zero_grant_agent()

    assert run_cli(monkeypatch, "ownership", "backfill-grants", "--apply") == 0
    out = capsys.readouterr().out

    assert "写入" in out
    assert _grants_of(AGENT) == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}


def test_backfill_grants_apply_is_idempotent(monkeypatch, capsys, sandbox):
    """重复跑：第二次报「没有要补的」，授权集合不变。"""
    from shepherd.identity_ownership import DEFAULT_SELF_GRANTS

    _seed_zero_grant_agent()
    assert run_cli(monkeypatch, "ownership", "backfill-grants", "--apply") == 0
    capsys.readouterr()
    after_first = _grants_of(AGENT)

    assert run_cli(monkeypatch, "ownership", "backfill-grants", "--apply") == 0
    out = capsys.readouterr().out

    assert "没有需要回填" in out
    assert _grants_of(AGENT) == after_first
    assert after_first == {(scope, "self") for scope in DEFAULT_SELF_GRANTS}


def test_backfill_grants_records_the_actor(monkeypatch, capsys, sandbox):
    """``--actor`` 记进审计事件（离线运维留痕）。"""
    _seed_zero_grant_agent()

    assert run_cli(
        monkeypatch, "ownership", "backfill-grants", "--apply", "--actor", HUMAN
    ) == 0
    capsys.readouterr()

    with OwnershipStore() as store:
        event = store.list_events(AGENT)[-1]
    assert (event["action"], event["actor_uid"], event["actor_kind"]) == (
        "grant",
        HUMAN,
        "system",
    )


def test_backfill_grants_missing_ledger_exits_1(monkeypatch, capsys, sandbox):
    """账本不存在 ⇒ 退出码 1 且**不建库**（一次回填不该顺手造出一个空账本）。"""
    rc = run_cli(monkeypatch, "ownership", "backfill-grants", "--apply")

    err = capsys.readouterr().err
    assert rc == 1
    assert "身份账本不存在" in err
    assert not sandbox["identity"].exists()
