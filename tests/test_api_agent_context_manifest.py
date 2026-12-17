"""0.3.0 · S2b1 —— Context manifest HTTP 契约测试（spawn / fork / digest / tamper）。

真源：``docs/contracts/api-v1.yaml``（``POST /v1/agent-runs/context-manifest:preview``、
``POST /v1/agent-runs/{runId}/context-manifest``、``POST /v1/agent-runs`` 的 context 块）
+ 设计 ``docs/design/agent-branches.md`` §9。

覆盖判据：
1. 默认 ``spawn`` fresh：不复制父会话；manifest 必带 version / mode /
   base_checkpoint_id（空）/ cut_index（0）/ included_refs / digest。
2. digest 稳定：同输入同 digest（ref 顺序无关）；改 ref 即变。
3. ``fork`` 只从父 run 的 verified checkpoint 前缀截取，记录 base_checkpoint_id /
   cut_index；prepared / invalid checkpoint 拒绝；无 checkpoint 拒绝。
4. 拒绝 path traversal 与明显密钥模式；owner 隔离。
5. manifest 落库后不可变：重复 attach ⇒ 409 context_manifest_immutable；
   篡改 digest ⇒ 读详情 409 context_manifest_tampered。
6. preview 只解析不落库（零写入），且与 create 同入参同 digest。
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from _api_world import World


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _human(world: World, uid: str = "u1") -> str:
    return world.mint(uid, kind="human", label=f"key-{uid}")


def _call(
    world: World,
    method: str,
    target: str,
    *,
    token: str | None = None,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
):
    merged = dict(headers or {})
    if token is not None:
        merged["Authorization"] = f"Bearer {token}"
    merged.setdefault("Content-Type", "application/json")
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, merged, raw)


def _post(world: World, token: str, target: str, body: dict[str, Any] | None = None):
    return _call(world, "POST", target, token=token, body=body)


def _detail(world: World, token: str, run_id: str):
    return _call(world, "GET", f"/v1/agent-runs/{run_id}", token=token)


def _create(world: World, token: str, **body: Any):
    body.setdefault("request_id", "req-ctx")
    return _post(world, token, "/v1/agent-runs", body)


def _preview(world: World, token: str, **body: Any):
    return _post(world, token, "/v1/agent-runs/context-manifest:preview", body)


def _attach(world: World, token: str, run_id: str, context: dict[str, Any] | None = None):
    body: dict[str, Any] = {}
    if context is not None:
        body["context"] = context
    return _post(world, token, f"/v1/agent-runs/{run_id}/context-manifest", body)


def _ref(kind: str = "file", path: str = "docs/design.md", ref: str = "r-1", digest: str = "a" * 64):
    return {"kind": kind, "path": path, "ref": ref, "digest": digest}


def _count(world: World, table: str) -> int:
    conn = world.writer()
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def _running(world: World, token: str, request_id: str = "req-parent") -> tuple[dict[str, Any], dict[str, Any]]:
    created = _create(world, token, request_id=request_id)
    assert created.status == 201, created.payload
    run = created.payload
    claimed = _post(
        world, token, f"/v1/agent-runs/{run['run_id']}/claim", {"worker_id": "w-1"}
    )
    assert claimed.status == 200, claimed.payload
    return claimed.payload["run"], claimed.payload["attempt"]


def _checkpoint(world: World, token: str, run_id: str, step_key: str):
    response = _post(
        world,
        token,
        f"/v1/agent-runs/{run_id}/checkpoints",
        {"kind": "step", "step_key": step_key, "state": {"cursor": step_key}},
    )
    assert response.status == 201, response.payload
    return response.payload["checkpoint"]


def _verify(world: World, token: str, run_id: str, checkpoint_id: str):
    response = _post(
        world, token, f"/v1/agent-runs/{run_id}/checkpoints/{checkpoint_id}/verify"
    )
    assert response.status == 200, response.payload
    return response.payload["checkpoint"]


# ── 1. spawn 默认 fresh ─────────────────────────────────────────────────────


def test_default_context_is_spawn_fresh_with_complete_manifest(world: World) -> None:
    token = _human(world)
    created = _create(world, token, request_id="req-spawn")
    assert created.status == 201, created.payload
    run = created.payload
    assert run["context_mode"] == "spawn"
    manifest = run["context_manifest"]
    assert manifest["version"] == 1
    assert manifest["mode"] == "spawn"
    assert manifest["base_checkpoint_id"] == ""
    assert manifest["cut_index"] == 0
    assert manifest["parent_run_id"] == ""
    assert manifest["included_refs"] == []
    assert isinstance(manifest["digest"], str) and len(manifest["digest"]) == 64

    detail = _detail(world, token, run["run_id"])
    assert detail.status == 200, detail.payload
    assert detail.payload["run"]["context_mode"] == "spawn"
    assert detail.payload["run"]["context_manifest"] == manifest
    types = [ev["event_type"] for ev in detail.payload["events"]]
    assert "context.manifest_created" in types


def test_spawn_does_not_copy_parent_session_even_with_parent_id(world: World) -> None:
    token = _human(world)
    parent, _attempt = _running(world, token, request_id="req-parent-fresh")
    cp = _verify(world, token, parent["run_id"], _checkpoint(world, token, parent["run_id"], "s1")["checkpoint_id"])

    child = _create(
        world,
        token,
        request_id="req-child-fresh",
        parent_run_id=parent["run_id"],
        context={"mode": "spawn", "included_refs": [_ref()]},
    )
    assert child.status == 201, child.payload
    manifest = child.payload["context_manifest"]
    assert manifest["mode"] == "spawn"
    assert manifest["base_checkpoint_id"] == ""
    assert manifest["cut_index"] == 0
    assert manifest["parent_run_id"] == ""
    assert manifest["included_refs"] == [
        {"kind": "file", "path": "docs/design.md", "ref": "r-1", "digest": "sha256:" + "a" * 64}
    ]
    # 父的 checkpoint 没有进子 manifest
    assert cp["checkpoint_id"] not in json.dumps(manifest)


def test_spawn_rejects_checkpoint_fields(world: World) -> None:
    token = _human(world)
    base = _create(world, token, request_id="req-spawn-bad-1", context={"mode": "spawn", "base_checkpoint_id": "cp-x"})
    assert base.status == 400, base.payload
    assert base.payload["code"] == "invalid_argument"
    cut = _create(world, token, request_id="req-spawn-bad-2", context={"mode": "spawn", "cut_index": 2})
    assert cut.status == 400, cut.payload
    assert cut.payload["code"] == "invalid_argument"


# ── 2. digest 稳定 ──────────────────────────────────────────────────────────


def test_digest_stable_across_ref_order_and_changes_when_ref_changes(world: World) -> None:
    token = _human(world)
    a = _preview(world, token, context={"mode": "spawn", "included_refs": [_ref(ref="r-1"), _ref(ref="r-2")]})
    b = _preview(world, token, context={"mode": "spawn", "included_refs": [_ref(ref="r-2"), _ref(ref="r-1")]})
    c = _preview(world, token, context={"mode": "spawn", "included_refs": [_ref(ref="r-2"), _ref(ref="r-3")]})
    assert a.status == 200 and b.status == 200 and c.status == 200, (a.payload, b.payload, c.payload)
    assert a.payload["context_manifest"]["digest"] == b.payload["context_manifest"]["digest"]
    assert a.payload["context_manifest"]["included_refs"] == b.payload["context_manifest"]["included_refs"]
    assert a.payload["context_manifest"]["digest"] != c.payload["context_manifest"]["digest"]
    changed_digest = _preview(
        world,
        token,
        context={"mode": "spawn", "included_refs": [_ref(ref="r-1", digest="b" * 64), _ref(ref="r-2")]},
    )
    assert changed_digest.status == 200, changed_digest.payload
    assert changed_digest.payload["context_manifest"]["digest"] != a.payload["context_manifest"]["digest"]


# ── 3. preview 零写入 + 与 create 同判据 ────────────────────────────────────


def test_preview_writes_nothing_and_matches_create_digest(world: World) -> None:
    token = _human(world)
    context = {"mode": "spawn", "included_refs": [_ref()]}
    runs_before = _count(world, "agent_runs")
    events_before = _count(world, "agent_events")

    preview = _preview(world, token, context=context)
    assert preview.status == 200, preview.payload
    assert _count(world, "agent_runs") == runs_before
    assert _count(world, "agent_events") == events_before

    created = _create(world, token, request_id="req-preview-parity", context=context)
    assert created.status == 201, created.payload
    assert created.payload["context_manifest"]["digest"] == preview.payload["context_manifest"]["digest"]
    assert created.payload["context_mode"] == preview.payload["context_mode"]


# ── 4. fork 只从 verified checkpoint 前缀截取 ───────────────────────────────


def test_fork_takes_verified_checkpoint_prefix_and_records_cut(world: World) -> None:
    token = _human(world)
    parent, _attempt = _running(world, token, request_id="req-parent-fork")
    cp1 = _verify(world, token, parent["run_id"], _checkpoint(world, token, parent["run_id"], "s1")["checkpoint_id"])
    cp2 = _verify(world, token, parent["run_id"], _checkpoint(world, token, parent["run_id"], "s2")["checkpoint_id"])

    preview = _preview(
        world,
        token,
        parent_run_id=parent["run_id"],
        context={"mode": "fork", "cut_index": 1},
    )
    assert preview.status == 200, preview.payload
    manifest = preview.payload["context_manifest"]
    assert preview.payload["context_mode"] == "fork"
    assert manifest["mode"] == "fork"
    assert manifest["parent_run_id"] == parent["run_id"]
    assert manifest["base_checkpoint_id"] == cp1["checkpoint_id"]
    assert manifest["cut_index"] == 1
    cp_refs = [r for r in manifest["included_refs"] if r["kind"] == "checkpoint"]
    assert [r["ref"] for r in cp_refs] == [cp1["checkpoint_id"]]
    assert cp2["checkpoint_id"] not in json.dumps(manifest)

    child = _create(
        world,
        token,
        request_id="req-child-fork",
        parent_run_id=parent["run_id"],
        context={"mode": "fork", "base_checkpoint_id": cp2["checkpoint_id"]},
    )
    assert child.status == 201, child.payload
    child_manifest = child.payload["context_manifest"]
    assert child_manifest["base_checkpoint_id"] == cp2["checkpoint_id"]
    assert child_manifest["cut_index"] == 2
    refs = [r["ref"] for r in child_manifest["included_refs"] if r["kind"] == "checkpoint"]
    assert refs == [cp1["checkpoint_id"], cp2["checkpoint_id"]]


def test_fork_rejects_prepared_or_invalid_checkpoint(world: World) -> None:
    token = _human(world)
    parent, _attempt = _running(world, token, request_id="req-parent-unverified")
    prepared = _checkpoint(world, token, parent["run_id"], "s1")

    no_verified_default = _preview(world, token, parent_run_id=parent["run_id"], context={"mode": "fork"})
    assert no_verified_default.status == 409, no_verified_default.payload
    assert no_verified_default.payload["code"] == "no_verified_checkpoint"

    by_id = _create(
        world,
        token,
        request_id="req-child-unverified",
        parent_run_id=parent["run_id"],
        context={"mode": "fork", "base_checkpoint_id": prepared["checkpoint_id"]},
    )
    assert by_id.status == 409, by_id.payload
    assert by_id.payload["code"] == "checkpoint_not_verified"
    # 失败不能留下半条 run
    runs = world.writer()
    try:
        row = runs.execute("SELECT COUNT(*) FROM agent_runs WHERE request_id = ?", ("req-child-unverified",)).fetchone()
        assert int(row[0]) == 0
    finally:
        runs.close()

    # checkpoint 状态被置为 invalid（直接改库模拟）⇒ 同样拒绝，不静默降级为 spawn
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE agent_checkpoints SET status = 'invalid' WHERE checkpoint_id = ?",
            (prepared["checkpoint_id"],),
        )
        conn.commit()
    finally:
        conn.close()
    again = _preview(
        world,
        token,
        parent_run_id=parent["run_id"],
        context={"mode": "fork", "base_checkpoint_id": prepared["checkpoint_id"]},
    )
    assert again.status == 409, again.payload
    assert again.payload["code"] == "checkpoint_not_verified"


def test_fork_rejects_no_checkpoint_and_bad_cut_index(world: World) -> None:
    token = _human(world)
    parent, _attempt = _running(world, token, request_id="req-parent-nocp")
    none = _preview(world, token, parent_run_id=parent["run_id"], context={"mode": "fork"})
    assert none.status == 409, none.payload
    assert none.payload["code"] == "no_verified_checkpoint"

    cp1 = _verify(world, token, parent["run_id"], _checkpoint(world, token, parent["run_id"], "s1")["checkpoint_id"])
    out = _preview(
        world,
        token,
        parent_run_id=parent["run_id"],
        context={"mode": "fork", "cut_index": 5},
    )
    assert out.status == 400, out.payload
    assert out.payload["code"] == "context_cut_index_out_of_range"

    mismatch = _preview(
        world,
        token,
        parent_run_id=parent["run_id"],
        context={"mode": "fork", "base_checkpoint_id": cp1["checkpoint_id"], "cut_index": 4},
    )
    assert mismatch.status == 400, mismatch.payload
    assert mismatch.payload["code"] == "context_cut_index_mismatch"

    missing = _preview(
        world,
        token,
        parent_run_id=parent["run_id"],
        context={"mode": "fork", "base_checkpoint_id": "acp_does_not_exist"},
    )
    assert missing.status == 404, missing.payload
    assert missing.payload["code"] == "checkpoint_not_found"


def test_fork_rejects_non_verified_checkpoint_inside_prefix(world: World) -> None:
    token = _human(world)
    parent, _attempt = _running(world, token, request_id="req-parent-prefix")
    cp1 = _verify(world, token, parent["run_id"], _checkpoint(world, token, parent["run_id"], "s1")["checkpoint_id"])
    cp2 = _checkpoint(world, token, parent["run_id"], "s2")  # prepared
    cp3 = _verify(world, token, parent["run_id"], _checkpoint(world, token, parent["run_id"], "s3")["checkpoint_id"])
    assert cp1["seq"] < cp2["seq"] < cp3["seq"]

    response = _preview(
        world,
        token,
        parent_run_id=parent["run_id"],
        context={"mode": "fork", "base_checkpoint_id": cp3["checkpoint_id"]},
    )
    assert response.status == 409, response.payload
    assert response.payload["code"] == "checkpoint_not_verified"


def test_fork_requires_parent_and_owner_isolation(world: World) -> None:
    alice = _human(world, "u-alice")
    bob = _human(world, "u-bob")
    parent, _attempt = _running(world, alice, request_id="req-parent-owner")
    cp = _verify(world, alice, parent["run_id"], _checkpoint(world, alice, parent["run_id"], "s1")["checkpoint_id"])

    no_parent = _preview(world, alice, context={"mode": "fork"})
    assert no_parent.status == 400, no_parent.payload
    assert no_parent.payload["code"] == "context_fork_requires_parent"

    preview = _preview(
        world, bob, parent_run_id=parent["run_id"], context={"mode": "fork", "base_checkpoint_id": cp["checkpoint_id"]}
    )
    assert preview.status == 404, preview.payload
    assert preview.payload["code"] == "agent_run_not_found"

    created = _create(
        world,
        bob,
        request_id="req-bob-fork",
        parent_run_id=parent["run_id"],
        context={"mode": "fork"},
    )
    assert created.status == 404, created.payload
    assert created.payload["code"] == "agent_run_not_found"


# ── 5. 安全拒绝：path traversal / 密钥模式 ──────────────────────────────────


def test_context_rejects_path_traversal_and_secret_like_refs(world: World) -> None:
    token = _human(world)
    traversal = _preview(world, token, context={"mode": "spawn", "included_refs": [_ref(path="../secrets.txt")]})
    assert traversal.status == 400, traversal.payload
    assert traversal.payload["code"] == "context_path_traversal"

    absolute = _preview(world, token, context={"mode": "spawn", "included_refs": [_ref(path="/etc/passwd")]})
    assert absolute.status == 400, absolute.payload
    assert absolute.payload["code"] == "context_path_traversal"

    secret = _preview(
        world, token, context={"mode": "spawn", "included_refs": [_ref(ref="sk-" + "A" * 24)]}
    )
    assert secret.status == 400, secret.payload
    assert secret.payload["code"] == "context_secret_detected"

    aws = _preview(
        world, token, context={"mode": "spawn", "included_refs": [_ref(ref="AKIA" + "B" * 16)]}
    )
    assert aws.status == 400, aws.payload
    assert aws.payload["code"] == "context_secret_detected"

    # 拒绝不能留下半条 run
    runs = world.writer()
    try:
        assert int(runs.execute("SELECT COUNT(*) FROM agent_runs").fetchone()[0]) == 0
    finally:
        runs.close()


def test_context_rejects_unknown_keys_and_bad_shape(world: World) -> None:
    token = _human(world)
    unknown = _preview(world, token, context={"mode": "spawn", "transcript": "full"})
    assert unknown.status == 400, unknown.payload
    assert unknown.payload["code"] == "invalid_argument"
    bad_mode = _preview(world, token, context={"mode": "clone"})
    assert bad_mode.status == 400, bad_mode.payload
    assert bad_mode.payload["code"] == "invalid_argument"
    bad_ref = _preview(world, token, context={"mode": "spawn", "included_refs": [{"kind": "conversation", "ref": "x", "digest": "a" * 64}]})
    assert bad_ref.status == 400, bad_ref.payload
    assert bad_ref.payload["code"] == "invalid_argument"


# ── 6. 不可变 / attach / 篡改 ───────────────────────────────────────────────


def _strip_manifest(world: World, run_id: str) -> None:
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE agent_runs SET context_mode = '', context_manifest_json = '{}' WHERE run_id = ?",
            (run_id,),
        )
        conn.commit()
    finally:
        conn.close()


def test_attach_is_write_once_and_immutable(world: World) -> None:
    token = _human(world)
    created = _create(world, token, request_id="req-attach")
    assert created.status == 201, created.payload
    run_id = created.payload["run_id"]

    already = _attach(world, token, run_id, {"mode": "spawn"})
    assert already.status == 409, already.payload
    assert already.payload["code"] == "context_manifest_immutable"

    # 模拟 S2b1 之前创建的无 manifest 旧 run
    _strip_manifest(world, run_id)
    first = _attach(world, token, run_id, {"mode": "spawn", "included_refs": [_ref()]})
    assert first.status == 200, first.payload
    assert first.payload["context_mode"] == "spawn"
    assert first.payload["context_manifest"]["digest"]

    again = _attach(world, token, run_id, {"mode": "spawn"})
    assert again.status == 409, again.payload
    assert again.payload["code"] == "context_manifest_immutable"

    detail = _detail(world, token, run_id)
    assert detail.status == 200, detail.payload
    types = [ev["event_type"] for ev in detail.payload["events"]]
    assert types.count("context.manifest_created") == 2  # create + attach


def test_tampered_manifest_is_rejected_on_read_and_resume(world: World) -> None:
    token = _human(world)
    created = _create(
        world, token, request_id="req-tamper", context={"mode": "spawn", "included_refs": [_ref()]}
    )
    assert created.status == 201, created.payload
    run_id = created.payload["run_id"]
    manifest = created.payload["context_manifest"]

    tampered = dict(manifest)
    tampered["cut_index"] = 9  # digest 不再匹配
    conn = world.writer()
    try:
        conn.execute(
            "UPDATE agent_runs SET context_manifest_json = ? WHERE run_id = ?",
            (json.dumps(tampered), run_id),
        )
        conn.commit()
    finally:
        conn.close()

    detail = _detail(world, token, run_id)
    assert detail.status == 409, detail.payload
    assert detail.payload["code"] == "context_manifest_tampered"

    # resume 也拒绝（manifest 校验先于恢复）
    resumed = _post(world, token, f"/v1/agent-runs/{run_id}/resume", {})
    assert resumed.status == 409, resumed.payload
    assert resumed.payload["code"] == "context_manifest_tampered"


def test_resume_reuses_frozen_manifest(world: World) -> None:
    token = _human(world)
    created = _create(world, token, request_id="req-resume-ctx")
    assert created.status == 201, created.payload
    run_id = created.payload["run_id"]
    claimed = _post(world, token, f"/v1/agent-runs/{run_id}/claim", {"worker_id": "w-1"})
    assert claimed.status == 200, claimed.payload
    attempt = claimed.payload["attempt"]
    cp = _checkpoint(world, token, run_id, "s1")
    _verify(world, token, run_id, cp["checkpoint_id"])
    done = _post(
        world,
        token,
        f"/v1/agent-runs/{run_id}/attempts/{attempt['attempt_id']}/finish",
        {"status": "succeeded"},
    )
    assert done.status == 200, done.payload
    # 重新入队：pause + resume 走 S1b 恢复路径（或直接对 queued 不做 resume）
    resumed = _post(world, token, f"/v1/agent-runs/{run_id}/resume", {})
    # 终态 run 不可 resume ⇒ 拒绝码来自状态机而非 manifest；manifest 未被改写
    if resumed.status == 200:
        assert resumed.payload["run"]["context_manifest"]["digest"] == created.payload["context_manifest"]["digest"]
    else:
        detail = _detail(world, token, run_id)
        assert detail.status == 200, detail.payload
        assert detail.payload["run"]["context_manifest"]["digest"] == created.payload["context_manifest"]["digest"]
