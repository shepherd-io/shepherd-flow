"""0.3.0 · S2b1 —— Context manifest 纯函数单测（解析 / digest / 校验）。

直接驱动 ``shepherd.flow.agent_run_context``（无 SQL、无写库、无时钟），覆盖：
spawn 默认 fresh；fork 的 verified checkpoint 前缀与 cut_index；digest 稳定与变更；
manifest 篡改自检；path traversal / 密钥模式 / 非法形状拒绝。
"""

from __future__ import annotations

import copy
import hashlib
import json

import pytest

from shepherd.flow import agent_run_context as ctx


def _ref(kind: str = "file", path: str = "docs/a.md", ref: str = "r-1", digest: str = "a" * 64):
    return {"kind": kind, "path": path, "ref": ref, "digest": digest}


def _cp(checkpoint_id: str, seq: int, status: str = "verified"):
    return {
        "checkpoint_id": checkpoint_id,
        "run_id": "ar_parent",
        "seq": seq,
        "status": status,
        "step_key": f"s{seq}",
        "state_digest": "sha256:" + (str(seq) * 64)[:64],
    }


def _parent(run_id: str = "ar_parent"):
    return {"run_id": run_id, "context_mode": "", "context_manifest": {}}


def _canonical_digest(manifest: dict) -> str:
    payload = {k: v for k, v in manifest.items() if k != "digest"}
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ── spawn ───────────────────────────────────────────────────────────────────


def test_spawn_default_is_fresh_and_ignores_parent() -> None:
    res = ctx.resolve_context(None, parent_run=_parent(), parent_checkpoints=[_cp("acp_1", 1)])
    assert res.mode == "spawn"
    m = res.manifest
    assert m["version"] == 1
    assert m["mode"] == "spawn"
    assert m["base_checkpoint_id"] == ""
    assert m["cut_index"] == 0
    assert m["parent_run_id"] == ""
    assert m["included_refs"] == []
    assert m["digest"] == _canonical_digest(m)
    assert res.to_preview() == {"context_mode": "spawn", "context_manifest": m}


def test_spawn_normalizes_refs_and_digest_is_order_independent() -> None:
    a = ctx.resolve_context({"mode": "spawn", "included_refs": [_ref(ref="r-1"), _ref(ref="r-2")]})
    b = ctx.resolve_context({"mode": "spawn", "included_refs": [_ref(ref="r-2"), _ref(ref="r-1")]})
    c = ctx.resolve_context({"mode": "spawn", "included_refs": [_ref(ref="r-1"), _ref(ref="r-3")]})
    assert a.manifest["digest"] == b.manifest["digest"]
    assert a.manifest["included_refs"] == b.manifest["included_refs"]
    assert a.manifest["digest"] != c.manifest["digest"]
    assert a.manifest["included_refs"][0]["digest"].startswith("sha256:")
    # digest 与输入写法的 hex 大小写 / 前缀无关
    d = ctx.resolve_context({"mode": "spawn", "included_refs": [_ref(ref="r-1", digest="A" * 64), _ref(ref="r-2")]})
    assert d.manifest["digest"] == a.manifest["digest"]


def test_spawn_rejects_checkpoint_fields_and_unknown_keys() -> None:
    with pytest.raises(ctx.ContextError) as exc:
        ctx.resolve_context({"mode": "spawn", "base_checkpoint_id": "acp_x"})
    assert exc.value.code == ctx.CODE_INVALID_ARGUMENT
    with pytest.raises(ctx.ContextError) as exc:
        ctx.resolve_context({"mode": "spawn", "cut_index": 1})
    assert exc.value.code == ctx.CODE_INVALID_ARGUMENT
    with pytest.raises(ctx.ContextError) as exc:
        ctx.resolve_context({"mode": "spawn", "transcript": "..."})
    assert exc.value.code == ctx.CODE_INVALID_ARGUMENT
    with pytest.raises(ctx.ContextError) as exc:
        ctx.resolve_context({"mode": "nope"})
    assert exc.value.code == ctx.CODE_INVALID_ARGUMENT


# ── fork ────────────────────────────────────────────────────────────────────


def test_fork_cuts_verified_prefix_and_records_cut_index() -> None:
    cps = [_cp("acp_1", 1), _cp("acp_2", 2), _cp("acp_3", 3)]
    res = ctx.resolve_context(
        {"mode": "fork", "cut_index": 2},
        parent_run=_parent(),
        parent_checkpoints=cps,
    )
    m = res.manifest
    assert res.mode == "fork"
    assert m["mode"] == "fork"
    assert m["parent_run_id"] == "ar_parent"
    assert m["base_checkpoint_id"] == "acp_2"
    assert m["cut_index"] == 2
    refs = [r for r in m["included_refs"] if r["kind"] == "checkpoint"]
    assert [r["ref"] for r in refs] == ["acp_1", "acp_2"]
    assert all(r["path"] == "" for r in refs)
    assert m["digest"] == _canonical_digest(m)


def test_fork_defaults_to_latest_verified_and_matches_base_id_form() -> None:
    cps = [_cp("acp_1", 1), _cp("acp_2", 2)]
    default = ctx.resolve_context({"mode": "fork"}, parent_run=_parent(), parent_checkpoints=cps)
    by_id = ctx.resolve_context(
        {"mode": "fork", "base_checkpoint_id": "acp_2"},
        parent_run=_parent(),
        parent_checkpoints=cps,
    )
    assert default.manifest["digest"] == by_id.manifest["digest"]
    assert default.manifest["base_checkpoint_id"] == "acp_2"
    assert default.manifest["cut_index"] == 2


def test_fork_rejections() -> None:
    with pytest.raises(ctx.ContextError) as e1:
        ctx.resolve_context({"mode": "fork"})
    assert e1.value.code == ctx.CODE_FORK_REQUIRES_PARENT

    with pytest.raises(ctx.ContextError) as e2:
        ctx.resolve_context({"mode": "fork"}, parent_run=_parent(), parent_checkpoints=[])
    assert e2.value.code == ctx.CODE_NO_VERIFIED_CHECKPOINT

    unverified = [_cp("acp_1", 1, status="prepared")]
    with pytest.raises(ctx.ContextError) as e3:
        ctx.resolve_context(
            {"mode": "fork", "base_checkpoint_id": "acp_1"},
            parent_run=_parent(),
            parent_checkpoints=unverified,
        )
    assert e3.value.code == ctx.CODE_CHECKPOINT_NOT_VERIFIED

    mixed = [_cp("acp_1", 1), _cp("acp_2", 2, status="prepared"), _cp("acp_3", 3)]
    with pytest.raises(ctx.ContextError) as e4:
        ctx.resolve_context(
            {"mode": "fork", "base_checkpoint_id": "acp_3"},
            parent_run=_parent(),
            parent_checkpoints=mixed,
        )
    assert e4.value.code == ctx.CODE_CHECKPOINT_NOT_VERIFIED

    cps = [_cp("acp_1", 1)]
    with pytest.raises(ctx.ContextError) as e5:
        ctx.resolve_context(
            {"mode": "fork", "cut_index": 9}, parent_run=_parent(), parent_checkpoints=cps
        )
    assert e5.value.code == ctx.CODE_CUT_INDEX_OUT_OF_RANGE

    with pytest.raises(ctx.ContextError) as e6:
        ctx.resolve_context(
            {"mode": "fork", "base_checkpoint_id": "acp_1", "cut_index": 2},
            parent_run=_parent(),
            parent_checkpoints=cps,
        )
    assert e6.value.code == ctx.CODE_CUT_INDEX_MISMATCH

    with pytest.raises(ctx.ContextError) as e7:
        ctx.resolve_context(
            {"mode": "fork", "base_checkpoint_id": "acp_missing"},
            parent_run=_parent(),
            parent_checkpoints=cps,
        )
    assert e7.value.code == ctx.CODE_CHECKPOINT_NOT_FOUND


def test_fork_merges_caller_refs_with_checkpoint_refs() -> None:
    res = ctx.resolve_context(
        {"mode": "fork", "cut_index": 1, "included_refs": [_ref(ref="task-1")]},
        parent_run=_parent(),
        parent_checkpoints=[_cp("acp_1", 1)],
    )
    refs = res.manifest["included_refs"]
    assert [r["ref"] for r in refs if r["kind"] == "checkpoint"] == ["acp_1"]
    assert [r["ref"] for r in refs if r["kind"] == "file"] == ["task-1"]


# ── manifest 校验 / 篡改 ────────────────────────────────────────────────────


def test_verify_manifest_detects_tampering() -> None:
    manifest = ctx.resolve_context({"mode": "spawn", "included_refs": [_ref()]}).manifest
    assert ctx.verify_manifest(manifest)
    ctx.require_valid_manifest(manifest)

    for mutate in (
        lambda m: m.update(cut_index=3),
        lambda m: m.update(mode="fork"),
        lambda m: m["included_refs"].append(_ref(ref="r-injected")),
        lambda m: m.update(digest="0" * 64),
        lambda m: m.update(version=2),
    ):
        bad = copy.deepcopy(manifest)
        mutate(bad)
        assert not ctx.verify_manifest(bad)
        with pytest.raises(ctx.ContextError) as exc:
            ctx.require_valid_manifest(bad)
        assert exc.value.code == ctx.CODE_MANIFEST_TAMPERED


def test_verify_run_manifest_checks_mode_consistency() -> None:
    manifest = ctx.resolve_context({"mode": "spawn"}).manifest
    ctx.verify_run_manifest({"context_mode": "", "context_manifest": {}})  # 旧 run 放行
    ctx.verify_run_manifest({"context_mode": "spawn", "context_manifest": manifest})

    with pytest.raises(ctx.ContextError) as e1:
        ctx.verify_run_manifest({"context_mode": "", "context_manifest": manifest})
    assert e1.value.code == ctx.CODE_MANIFEST_TAMPERED
    with pytest.raises(ctx.ContextError) as e2:
        ctx.verify_run_manifest({"context_mode": "fork", "context_manifest": manifest})
    assert e2.value.code == ctx.CODE_MANIFEST_TAMPERED
    with pytest.raises(ctx.ContextError) as e3:
        ctx.verify_run_manifest({"context_mode": "spawn", "context_manifest": {}})
    assert e3.value.code == ctx.CODE_MANIFEST_TAMPERED


# ── 安全拒绝 ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    ["../etc/passwd", "/etc/passwd", "~/.ssh/id_rsa", "a/../../b", "C:\\Users\\x", "docs/%2e%2e/x"],
)
def test_path_traversal_is_rejected(path: str) -> None:
    with pytest.raises(ctx.ContextError) as exc:
        ctx.resolve_context({"mode": "spawn", "included_refs": [_ref(path=path)]})
    assert exc.value.code == ctx.CODE_PATH_TRAVERSAL


@pytest.mark.parametrize(
    "text",
    [
        "-----BEGIN " + "RSA PRIVATE KEY----" + "-",
        "AKIA" + "A" * 16,
        "ghp_" + "a" * 24,
        "sk-" + "Z" * 20,
        "xoxb-1234567890-abc",
        "Bearer abcdefghijklmnopqrstuvwxyz",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.",
        "api_key=supersecretvalue",
    ],
)
def test_secret_patterns_are_rejected(text: str) -> None:
    with pytest.raises(ctx.ContextError) as exc:
        ctx.resolve_context({"mode": "spawn", "included_refs": [_ref(ref=text)]})
    assert exc.value.code == ctx.CODE_SECRET_DETECTED


def test_ref_shape_rejections() -> None:
    bad_refs = [
        {"kind": "conversation", "ref": "x", "digest": "a" * 64},
        {"kind": "file", "ref": "x", "digest": "not-hex"},
        {"kind": "file", "ref": "", "digest": "a" * 64},
        {"kind": "file", "ref": "x", "digest": "a" * 64, "extra": "y"},
        "not-an-object",
    ]
    for item in bad_refs:
        with pytest.raises(ctx.ContextError) as exc:
            ctx.resolve_context({"mode": "spawn", "included_refs": [item]})
        assert exc.value.code == ctx.CODE_INVALID_ARGUMENT
