"""0.3.1 · L3 —— handoff candidate delta 与验收后入沉淀队列。

真源：``docs/design/agent-branches.md`` §14 + ``docs/design/learning-loop.md`` §6.7。

覆盖判据：

1. **manifest 扩展**：可选 ``candidate_delta`` 合法通过并随 handoff 持久化；旧 manifest
   （无该字段）逐字通过且 digest 不变；未知字段 / 非法类型 / 越界（条目数 / 长度 /
   总字节 / confidence）/ 完整对话键 / 密钥模式一律 4xx 拒绝（不截断）。
2. **提交不入队**：handoff 提交阶段不写任何 profile 记忆 / 技能 / 候选队列
   （记忆库文件都不得被创建）。
3. **accepted 才入队**：``verdict=pass`` ⇒ delta 写入 ``run.owner_profile`` 的沉淀队列
   （技能 → 既有 ``skill_candidates``；记忆 / 经验 → ``candidate_delta_items``），
   台账 ``enqueued``；被拒 / 待返工 / 未验收的 handoff 永不入队。
4. **幂等**：同一 handoff 重复读取 / 重复验收 / 重复调用入队 ⇒ 不重复入队、不涨计数。
5. **profile 隔离**：目标 profile 只取 ``run.owner_profile``；空 profile fail closed
   （``failed`` + ``owner_profile_missing``），不回退当前进程 profile、不跨 profile 读写。
6. **入队失败不回滚验收**：记忆库不可用 / 写队列异常 ⇒ 验收照常 accepted，回执与
   trace 事件标 ``failed``（可重试），台账记可重试失败状态；重试成功后入队一次。
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any

import pytest
from _api_world import World

from shepherd.flow import agent_run_handoff as handoff
from shepherd.flow import agent_branch_acceptance as acceptance_mod
from shepherd.flow import agent_branch_store as store
from shepherd.learning import handoff_candidate_delta as hcd
from shepherd.learning.skill_candidates import SkillCandidateQueue, session_digest

PRJ = "prj-l3-delta"
OWNER_UID = "uid-l3-owner"
OTHER_UID = "uid-l3-other"
REVIEWER_UID = "uid-l3-reviewer"
PROFILE = "profile-alpha"
OTHER_PROFILE = "profile-beta"


# ══════════════════════════════════════════════════════════════════════════
# 世界 / 工具（与 test_api_agent_branch_acceptance 同款最小真实世界）
# ══════════════════════════════════════════════════════════════════════════


def _git(repo: str | Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
            "LC_ALL": "C",
        }
    )
    return subprocess.run(
        ["git", *args], cwd=str(repo), env=env, capture_output=True, text=True, check=True
    )


def _make_repo(root: Path) -> tuple[Path, str]:
    repo = root / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "src").mkdir()
    (repo / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD").stdout.strip()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("SHEPHERD_IDENTITY_DB", str(tmp_path / "absent-identity.db"))
    monkeypatch.setenv("SHEPHERD_WORKSPACE", str(tmp_path / "workspace"))
    memory_path = tmp_path / "memory.db"
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(memory_path))
    w = World(tmp_path)
    w.memory_db_path = memory_path  # type: ignore[attr-defined]
    try:
        yield w
    finally:
        w.close()


def _human(world: World, uid: str) -> str:
    return world.mint(uid, kind="human", label=f"key-{uid}")


def _call(world: World, method: str, target: str, *, token: str | None = None, body: Any = None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    raw = b"" if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    return world.app.handle(method, target, headers, raw)


def _setup_project(world: World, repo: Path) -> None:
    world.add_project(PRJ)
    world.add_member(OWNER_UID, "owner", project_id=PRJ)
    conn = world.writer()
    try:
        conn.execute("UPDATE projects SET workspace_mode = 'integrated' WHERE id = ?", (PRJ,))
        conn.execute(
            "INSERT INTO project_paths (project_id, name, path, role) VALUES (?, 'repo', ?, 'primary')",
            (PRJ, str(repo)),
        )
        conn.commit()
    finally:
        conn.close()


def _succeeded_run(world: World, token: str, **body: Any) -> dict[str, Any]:
    body.setdefault("project_id", PRJ)
    body.setdefault("request_id", f"req-{os.urandom(4).hex()}")
    created = _call(world, "POST", "/v1/agent-runs", token=token, body=body)
    assert created.status == 201, created.payload
    run = created.payload
    claim = _call(
        world, "POST", f"/v1/agent-runs/{run['run_id']}/claim", token=token,
        body={"worker_id": "worker-1"},
    )
    assert claim.status == 200, claim.payload
    attempt_id = claim.payload["attempt"]["attempt_id"]
    done = _call(
        world, "POST", f"/v1/agent-runs/{run['run_id']}/attempts/{attempt_id}/finish",
        token=token, body={"status": "succeeded"},
    )
    assert done.status == 200, done.payload
    return done.payload["run"]


def _claim_and_finish(world: World, token: str, run_id: str, worker_id: str = "worker-1") -> None:
    claim = _call(
        world, "POST", f"/v1/agent-runs/{run_id}/claim", token=token,
        body={"worker_id": worker_id},
    )
    assert claim.status == 200, claim.payload
    attempt_id = claim.payload["attempt"]["attempt_id"]
    done = _call(
        world, "POST", f"/v1/agent-runs/{run_id}/attempts/{attempt_id}/finish",
        token=token, body={"status": "succeeded"},
    )
    assert done.status == 200, done.payload


def _minimal_manifest(run_id: str, **extra: Any) -> dict[str, Any]:
    manifest: dict[str, Any] = {
        "version": 1,
        "run_id": run_id,
        "summary": "implemented handoff",
        "changed_files": [],
        "commands": ["pytest -q"],
        "tests": [{"command": "pytest -q", "result": "1 passed", "passed": True}],
        "blockers": [],
    }
    manifest.update(extra)
    return manifest


def _commit_in_worktree(
    branch: dict[str, Any], name: str = "src/app.py", text: str = "print('branch')\n"
) -> str:
    ref = Path(branch["workspace_ref"])
    target = ref / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(ref, "add", "-A")
    _git(ref, "commit", "-q", "-m", "branch change")
    return _git(ref, "rev-parse", "HEAD").stdout.strip()


def _scope_file(branch: dict[str, Any]) -> str:
    """分支 file_scope 内的一处文件路径（changed_files 必须落在 scope 内）。"""
    scope = list(branch.get("file_scope") or ["src"])
    base = str(scope[0]).strip("/") or "src"
    return f"{base}/app.py"


def _eng_manifest(branch: dict[str, Any], run_id: str, head: str, **extra: Any) -> dict[str, Any]:
    digest = handoff.compute_patch_digest(
        branch["workspace_ref"], branch["base_snapshot_commit"], head
    )
    manifest = _minimal_manifest(
        run_id,
        branch_id=branch["branch_id"],
        base_commit=branch["base_commit"],
        snapshot_commit=branch["base_snapshot_commit"],
        head_commit=head,
        patch_digest=digest,
        env_fingerprint=branch["env_fingerprint"],
        changed_files=[_scope_file(branch)],
    )
    manifest.update(extra)
    return manifest


def _candidate_delta(**overrides: Any) -> dict[str, Any]:
    delta: dict[str, Any] = {
        "skills": [
            {
                "pattern": "verify-before-commit",
                "title": "提交前先核对",
                "trigger": "改完代码准备提交时先核对改动清单",
                "confidence": 0.82,
                "evidence": "tests/test_l3_delta.py 5 passed",
            }
        ],
        "memories": [
            {
                "key": "repo-layout",
                "content": "主仓在 src/shepherd 下，测试在 tests/ 下",
                "evidence": "handoff summary 里记录",
            }
        ],
        "experiences": [
            {
                "title": "分支排查顺序",
                "summary": "先看 git worktree list 再判断是谁的分支",
                "evidence": "run 里花 12 分钟定位",
            }
        ],
    }
    delta.update(overrides)
    return delta


def _new_branch_with_handoff(
    world: World,
    tmp_path: Path,
    *,
    owner_profile: str = PROFILE,
    delta: Any = None,
    branch_name: str = "b-l3",
    commit_text: str = "print('branch')\n",
):
    """仓库 + 项目 + 分支 + 成功 run +（可选带 delta 的）有效 handoff。"""
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    branch_res = _call(
        world, "POST", "/v1/agent-branches", token=token,
        body={"project_id": PRJ, "name": branch_name, "file_scope": ["src"]},
    )
    assert branch_res.status == 201, branch_res.payload
    branch = branch_res.payload
    run = _succeeded_run(
        world, token, branch_id=branch["branch_id"], owner_profile=owner_profile
    )
    head = _commit_in_worktree(branch, name=_scope_file(branch), text=commit_text)
    extra: dict[str, Any] = {}
    if delta is not None:
        extra["candidate_delta"] = delta
    manifest = _eng_manifest(branch, run["run_id"], head, **extra)
    res = _call(
        world, "POST", f"/v1/agent-runs/{run['run_id']}/handoff", token=token, body=manifest
    )
    assert res.status == 201, res.payload
    return repo, token, branch, run, head, res.payload


def _create_acceptance(world: World, token: str, branch_id: str, **body: Any):
    payload = {
        "assignee_kind": "human",
        "assignee_ref": REVIEWER_UID,
        "criteria_version": "v1",
    }
    payload.update(body)
    return _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/acceptance-tasks",
        token=token, body=payload,
    )


def _review(world: World, token: str, branch_id: str, **body: Any):
    return _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/review", token=token, body=body
    )


def _events(world: World, token: str, run_id: str) -> list[dict[str, Any]]:
    detail = world.get(f"/v1/agent-runs/{run_id}", token=token)
    assert detail.status == 200, detail.payload
    return list(detail.payload["events"])


def _memory_tables(path: Path) -> set[str]:
    if not path.exists():
        return set()
    conn = sqlite3.connect(str(path))
    try:
        return {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()


def _rows(path: Path, table: str) -> list[dict[str, Any]]:
    if table not in _memory_tables(path):
        return []
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        return [dict(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
    finally:
        conn.close()


# ══════════════════════════════════════════════════════════════════════════
# ① manifest 扩展：合法 / 旧兼容 / 提交不入队
# ══════════════════════════════════════════════════════════════════════════


def test_candidate_delta_valid_manifest_persists_and_does_not_enqueue(world, tmp_path):
    _, token, branch, run, head, payload = _new_branch_with_handoff(
        world, tmp_path, delta=_candidate_delta()
    )
    stored = payload["handoff"]["manifest"]
    assert "candidate_delta" in stored
    delta = stored["candidate_delta"]
    assert set(delta) == {"skills", "memories", "experiences"}
    assert delta["skills"][0]["pattern"] == "verify-before-commit"
    assert delta["skills"][0]["confidence"] == pytest.approx(0.82)
    assert delta["memories"][0]["key"] == "repo-layout"
    assert delta["experiences"][0]["title"] == "分支排查顺序"

    # 随 handoff 持久化（GET 读回同一份；读取沿用 owner 隔离）
    view = world.get(f"/v1/agent-runs/{run['run_id']}/handoff", token=token)
    assert view.status == 200, view.payload
    assert view.payload["handoff"]["manifest"]["candidate_delta"] == delta
    other = _human(world, OTHER_UID)
    hidden = world.get(f"/v1/agent-runs/{run['run_id']}/handoff", token=other)
    assert hidden.status == 404, hidden.payload

    # 🔴 提交阶段不得入队、不得写任何 profile 记忆 / 技能（记忆库文件都不该存在）
    assert not world.memory_db_path.exists()
    assert _rows(world.memory_db_path, "skill_candidates") == []
    assert _rows(world.memory_db_path, "candidate_delta_items") == []

    # 多次读取 handoff 仍不入队
    world.get(f"/v1/agent-runs/{run['run_id']}/handoff", token=token)
    assert not world.memory_db_path.exists()


def test_legacy_manifest_without_delta_passes_and_digest_unchanged(tmp_path):
    manifest = _minimal_manifest("run-legacy")
    normalized = handoff.validate_manifest(
        manifest, expected_run_id="run-legacy", expected_branch_id=None, engineering=False
    )
    # 旧 manifest 不写 candidate_delta 键 ⇒ 规范化形状与 0.3.0 逐字一致
    assert "candidate_delta" not in normalized
    expected = {
        "version": 1,
        "run_id": "run-legacy",
        "branch_id": None,
        "changed_files": [],
        "commands": [{"command": "pytest -q", "exit_code": None, "summary": ""}],
        "tests": [
            {
                "command": "pytest -q",
                "result": "1 passed",
                "summary": "",
                "exit_code": None,
                "passed": True,
            }
        ],
        "blockers": [],
        "summary": "implemented handoff",
        "context_delta_ref": "",
    }
    digest = hashlib.sha256(
        json.dumps(expected, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    assert handoff.compute_manifest_digest(normalized) == digest

    # 旧 manifest 仍能提交（无 delta ⇒ 验收通过也只 skipped，不碰记忆库）
    assert handoff.validate_manifest(
        manifest, expected_run_id="run-legacy", expected_branch_id=None, engineering=False
    ) == normalized


def test_candidate_delta_null_is_treated_as_absent(tmp_path):
    manifest = _minimal_manifest("run-null", candidate_delta=None)
    normalized = handoff.validate_manifest(
        manifest, expected_run_id="run-null", expected_branch_id=None, engineering=False
    )
    assert "candidate_delta" not in normalized


def _manifest_with_delta(delta: Any) -> dict[str, Any]:
    return _minimal_manifest("run-x", candidate_delta=delta)


def _expect_invalid(manifest: dict[str, Any], **expected: Any) -> handoff.HandoffError:
    with pytest.raises(handoff.HandoffError) as excinfo:
        handoff.validate_manifest(
            manifest, expected_run_id="run-x", expected_branch_id=None, engineering=False
        )
    err = excinfo.value
    assert err.code == expected.get("code", handoff.CODE_MANIFEST_INVALID)
    if "reason" in expected:
        assert err.details.get("reason") == expected["reason"], err.details
    if "field" in expected:
        assert err.details.get("field") == expected["field"], err.details
    return err


def test_candidate_delta_rejects_unknown_fields_and_invalid_types():
    # 顶层未知键
    _expect_invalid(
        _manifest_with_delta({**_candidate_delta(), "events": []}),
        reason="unknown_field", field="candidate_delta.events",
    )
    # 条目未知字段
    bad_skill = _candidate_delta()
    bad_skill["skills"][0]["score"] = 3
    _expect_invalid(
        _manifest_with_delta(bad_skill),
        reason="unknown_field", field="candidate_delta.skills[0].score",
    )
    # 缺必填字段
    missing_evidence = _candidate_delta()
    del missing_evidence["memories"][0]["evidence"]
    _expect_invalid(
        _manifest_with_delta(missing_evidence),
        reason="missing_field", field="candidate_delta.memories[0].evidence",
    )
    # 非法类型：delta 不是对象 / 列表不是数组 / 条目不是对象 / confidence 类型错
    _expect_invalid(_manifest_with_delta(["x"]), reason="invalid_type", field="candidate_delta")
    _expect_invalid(
        _manifest_with_delta({"skills": "verify-before-commit"}),
        reason="invalid_type", field="candidate_delta.skills",
    )
    _expect_invalid(
        _manifest_with_delta({"skills": ["not-an-object"]}),
        reason="invalid_type", field="candidate_delta.skills[0]",
    )
    bad_conf = _candidate_delta()
    bad_conf["skills"][0]["confidence"] = "0.8"
    _expect_invalid(
        _manifest_with_delta(bad_conf), reason="invalid_type", field="candidate_delta.skills[0].confidence"
    )
    bad_conf_bool = _candidate_delta()
    bad_conf_bool["skills"][0]["confidence"] = True
    _expect_invalid(
        _manifest_with_delta(bad_conf_bool),
        reason="invalid_type", field="candidate_delta.skills[0].confidence",
    )
    # confidence 越界
    for value in (1.5, -0.1):
        out = _candidate_delta()
        out["skills"][0]["confidence"] = value
        _expect_invalid(
            _manifest_with_delta(out), reason="out_of_range",
            field="candidate_delta.skills[0].confidence",
        )
    # pattern 形态（必须小写+连字符）
    bad_pattern = _candidate_delta()
    bad_pattern["skills"][0]["pattern"] = "Verify Before Commit"
    _expect_invalid(
        _manifest_with_delta(bad_pattern), reason="invalid_value",
        field="candidate_delta.skills[0].pattern",
    )
    # 重复条目
    dup = _candidate_delta()
    dup["skills"].append(dict(dup["skills"][0]))
    _expect_invalid(
        _manifest_with_delta(dup), reason="duplicate_item", field="candidate_delta.skills[1]"
    )
    # 空对象 / 全空数组
    _expect_invalid(_manifest_with_delta({}), reason="empty_candidate_delta")
    _expect_invalid(
        _manifest_with_delta({"skills": [], "memories": [], "experiences": []}),
        reason="empty_candidate_delta",
    )


def test_candidate_delta_rejects_oversize_without_truncating():
    # 条目数超限
    too_many = _candidate_delta()
    too_many["skills"] = [
        {
            "pattern": f"pat-{i}",
            "title": "t",
            "trigger": "g",
            "confidence": 0.5,
            "evidence": "e",
        }
        for i in range(handoff.MAX_CANDIDATE_DELTA_ITEMS + 1)
    ]
    _expect_invalid(
        _manifest_with_delta(too_many), reason="too_many", field="candidate_delta.skills"
    )
    # 单字段超长
    too_long = _candidate_delta()
    too_long["skills"][0]["trigger"] = "x" * (handoff.MAX_DELTA_TRIGGER_LEN + 1)
    _expect_invalid(
        _manifest_with_delta(too_long), reason="too_long",
        field="candidate_delta.skills[0].trigger",
    )
    # 总字节超限（每项合法但整体超 16KB）
    big = _candidate_delta()
    big["memories"] = [
        {"key": f"k-{i}", "content": "内" * 1900, "evidence": "e"} for i in range(9)
    ]
    err = _expect_invalid(
        _manifest_with_delta(big), reason="candidate_delta_too_large", field="candidate_delta"
    )
    assert err.details.get("length", 0) > handoff.MAX_CANDIDATE_DELTA_BYTES


def test_candidate_delta_rejects_conversation_keys_and_secrets():
    # 完整对话形态键（嵌套在 delta 里）一律拒绝
    nested_top = {"messages": [{"role": "user", "content": "hi"}], "skills": []}
    err = _expect_invalid(_manifest_with_delta(nested_top), reason="full_conversation_forbidden")
    assert err.details.get("field") == "candidate_delta.messages"
    nested_item = _candidate_delta()
    nested_item["experiences"][0]["transcript"] = "user: hi"
    err = _expect_invalid(
        _manifest_with_delta(nested_item), reason="full_conversation_forbidden"
    )
    assert err.details.get("field") == "candidate_delta.experiences[0].transcript"
    # 顶层 messages 仍按旧行为拒绝（不回归）
    _expect_invalid(
        _minimal_manifest("run-x", messages=[]), reason="full_conversation_forbidden",
        field="messages",
    )
    # 密钥模式覆盖 candidate_delta（先于字段级校验判定）
    secret = _candidate_delta()
    secret["skills"][0]["evidence"] = "used token ghp_abcdefghijklmnopqrstuvwx1234"
    err = _expect_invalid(
        _manifest_with_delta(secret),
        code=handoff.CODE_SECRET_DETECTED,
        field="candidate_delta.skills[0].evidence",
    )
    assert err.details.get("pattern")


def test_candidate_delta_invalid_returns_4xx_through_api(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    branch = _call(
        world, "POST", "/v1/agent-branches", token=token,
        body={"project_id": PRJ, "name": "b-bad", "file_scope": ["src"]},
    ).payload
    run = _succeeded_run(world, token, branch_id=branch["branch_id"], owner_profile=PROFILE)
    head = _commit_in_worktree(branch)
    bad = _candidate_delta()
    bad["extra"] = "nope"
    res = _call(
        world, "POST", f"/v1/agent-runs/{run['run_id']}/handoff", token=token,
        body=_eng_manifest(branch, run["run_id"], head, candidate_delta=bad),
    )
    assert res.status == 400, res.payload
    assert res.payload["code"] == "handoff_manifest_invalid"
    assert res.payload["details"]["reason"] == "unknown_field"
    # 拒绝不落半条：handoff 仍不存在、分支仍 open、记忆库未创建
    view = world.get(f"/v1/agent-runs/{run['run_id']}/handoff", token=token)
    assert view.payload["handoff"] is None
    assert not world.memory_db_path.exists()


# ══════════════════════════════════════════════════════════════════════════
# ② accepted 才入队（技能 → skill_candidates；记忆 / 经验 → delta items）
# ══════════════════════════════════════════════════════════════════════════


def test_acceptance_pass_enqueues_delta_once(world, tmp_path):
    _, token, branch, run, _head, payload = _new_branch_with_handoff(
        world, tmp_path, delta=_candidate_delta()
    )
    delivery_id = payload["handoff"]["delivery_id"]
    branch_id = branch["branch_id"]
    acceptance_id = _create_acceptance(world, token, branch_id).payload["acceptance"][
        "acceptance_id"
    ]
    # 尚未验收：不入队
    assert _rows(world.memory_db_path, "skill_candidates") == []
    assert _rows(world.memory_db_path, "candidate_delta_items") == []

    res = _review(
        world, token, branch_id, acceptance_id=acceptance_id, verdict="pass",
        reasons=["handoff verified"],
    )
    assert res.status == 200, res.payload
    outcome = res.payload["candidate_delta"]
    assert outcome["status"] == "enqueued"
    assert outcome["profile_id"] == PROFILE
    assert outcome["skills"] == 1 and outcome["memories"] == 1 and outcome["experiences"] == 1
    assert outcome["deduplicated"] is False

    path = world.memory_db_path
    # 技能 ⇒ 既有 L1 候选队列（字段与 L1 对齐）
    rows = _rows(path, "skill_candidates")
    assert len(rows) == 1
    row = rows[0]
    assert row["profile_id"] == PROFILE
    assert row["pattern"] == "verify-before-commit"
    assert row["title"] == "提交前先核对"
    assert row["trigger_text"].startswith("改完代码准备提交时")
    assert row["confidence"] == pytest.approx(0.82)
    assert row["session_count"] == 1
    assert json.loads(row["session_digests"]) == [session_digest(delivery_id, PROFILE)]
    assert row["source"] == "handoff"
    assert row["source_ref"] == delivery_id
    assert row["status"] == "pending"

    # 记忆 / 经验 ⇒ 沉淀队列（绑定 run / branch / delivery / acceptance）
    items = _rows(path, "candidate_delta_items")
    assert {item["kind"] for item in items} == {"skills", "memories", "experiences"}
    assert all(item["profile_id"] == PROFILE for item in items)
    assert all(item["delivery_id"] == delivery_id for item in items)
    assert all(item["run_id"] == run["run_id"] for item in items)
    assert all(item["branch_id"] == branch_id for item in items)
    assert all(item["acceptance_id"] == acceptance_id for item in items)
    by_kind = {item["kind"]: item for item in items}
    assert json.loads(by_kind["memories"]["payload_json"])["key"] == "repo-layout"
    assert json.loads(by_kind["memories"]["payload_json"])["content"].startswith("主仓在")
    assert json.loads(by_kind["experiences"]["payload_json"])["summary"].startswith("先看")
    assert by_kind["skills"]["evidence"] == "tests/test_l3_delta.py 5 passed"

    # 台账 enqueued + trace 事件（一次）
    state = hcd.enqueue_state(PROFILE, delivery_id, db_path=str(path))
    assert state is not None and state["status"] == "enqueued"
    assert state["attempts"] == 1 and state["skills"] == 1
    events = [e for e in _events(world, token, run["run_id"]) if e["event_type"] == "handoff.candidate_delta"]
    assert len(events) == 1
    ev = events[0]["payload"] if "payload" in events[0] else events[0]
    assert ev["status"] == "enqueued"
    assert ev["profile_id"] == PROFILE
    assert ev["delivery_id"] == delivery_id
    assert ev["retryable"] is False

    # ── 重复验收（同 verdict 幂等重放）⇒ 不重复入队、不涨计数、不再写事件 ──
    replay = _review(
        world, token, branch_id, acceptance_id=acceptance_id, verdict="pass",
        reasons=["again"],
    )
    assert replay.status == 200, replay.payload
    assert replay.payload["deduplicated"] is True
    assert replay.payload["candidate_delta"]["status"] == "skipped"
    assert replay.payload["candidate_delta"]["reason"] == "deduplicated"
    assert len(_rows(path, "skill_candidates")) == 1
    assert _rows(path, "skill_candidates")[0]["session_count"] == 1
    assert len(_rows(path, "candidate_delta_items")) == 3
    assert hcd.enqueue_state(PROFILE, delivery_id, db_path=str(path))["attempts"] == 1
    events = [e for e in _events(world, token, run["run_id"]) if e["event_type"] == "handoff.candidate_delta"]
    assert len(events) == 1

    # ── 重复读取 handoff ⇒ 不入队 ──
    assert world.get(f"/v1/agent-runs/{run['run_id']}/handoff", token=token).status == 200
    assert len(_rows(path, "skill_candidates")) == 1

    # ── 直接重复调用入队 ⇒ 幂等（返回 enqueued + deduplicated）──
    view = world.get(f"/v1/agent-runs/{run['run_id']}/handoff", token=token).payload
    again = hcd.enqueue_handoff_delta(
        owner_profile=PROFILE,
        delta=view["handoff"]["manifest"]["candidate_delta"],
        delivery_id=delivery_id,
        run_id=run["run_id"],
        branch_id=branch_id,
        acceptance_id=acceptance_id,
        db_path=str(path),
    )
    assert again["status"] == "enqueued" and again["deduplicated"] is True
    assert again["skills"] == 1
    assert len(_rows(path, "skill_candidates")) == 1
    assert _rows(path, "skill_candidates")[0]["session_count"] == 1
    assert len(_rows(path, "candidate_delta_items")) == 3


def test_manifest_without_delta_is_skipped_on_acceptance(world, tmp_path):
    _, token, branch, run, _, _ = _new_branch_with_handoff(world, tmp_path, delta=None)
    acceptance_id = _create_acceptance(world, token, branch["branch_id"]).payload[
        "acceptance"
    ]["acceptance_id"]
    res = _review(
        world, token, branch["branch_id"], acceptance_id=acceptance_id, verdict="pass",
        reasons=["ok"],
    )
    assert res.status == 200, res.payload
    assert res.payload["candidate_delta"]["status"] == "skipped"
    assert res.payload["candidate_delta"]["reason"] == "no_candidate_delta"
    assert not world.memory_db_path.exists()
    events = [e for e in _events(world, token, run["run_id"]) if e["event_type"] == "handoff.candidate_delta"]
    assert len(events) == 1


# ══════════════════════════════════════════════════════════════════════════
# ③ 被拒 / 返工 / 未验收的 handoff 永不入队
# ══════════════════════════════════════════════════════════════════════════


def test_reject_rework_undecidable_never_enqueue(world, tmp_path):
    _, token, branch, run, _, payload = _new_branch_with_handoff(
        world, tmp_path, delta=_candidate_delta()
    )
    branch_id = branch["branch_id"]
    path = world.memory_db_path

    # 拒绝（reject）⇒ 不入队，结果标 skipped（verdict_not_accepted）
    acceptance_id = _create_acceptance(world, token, branch_id).payload["acceptance"][
        "acceptance_id"
    ]
    rejected = _review(
        world, token, branch_id, acceptance_id=acceptance_id, verdict="reject",
        reasons=["tests missing"],
    )
    assert rejected.status == 200, rejected.payload
    assert rejected.payload["branch_state"] == "changes_requested"
    assert rejected.payload["candidate_delta"]["status"] == "skipped"
    assert rejected.payload["candidate_delta"]["reason"] == "verdict_not_accepted"
    assert not path.exists()
    assert [
        e for e in _events(world, token, run["run_id"]) if e["event_type"] == "handoff.candidate_delta"
    ] == []

    # 返工（起新 run）⇒ 旧 handoff 仍不入队
    rework = _call(
        world, "POST", f"/v1/agent-branches/{branch_id}/rework", token=token,
        body={"reason": "please add tests", "request_id": "rw-1"},
    )
    assert rework.status == 201, rework.payload
    new_run_id = rework.payload["run_id"]
    assert new_run_id != run["run_id"]
    assert not path.exists()
    _claim_and_finish(world, token, new_run_id, worker_id="worker-2")

    # 新 run 提交带 delta 的 handoff（尚未验收）⇒ 不入队
    # 返工可能 rebaseline 环境指纹 ⇒ 取分支最新快照再拼 manifest
    conn = world.writer()
    try:
        fresh_branch = store.get_branch(conn, branch_id)
    finally:
        conn.close()
    assert fresh_branch is not None
    branch = fresh_branch
    head2 = _commit_in_worktree(branch, name=_scope_file(branch), text="print('branch v2')\n")
    post = _call(
        world, "POST", f"/v1/agent-runs/{new_run_id}/handoff", token=token,
        body=_eng_manifest(branch, new_run_id, head2, candidate_delta=_candidate_delta()),
    )
    assert post.status == 201, post.payload
    assert not path.exists()

    # undecidable ⇒ 保持 submitted，仍不入队；可再建验收任务重审
    acc2 = _create_acceptance(world, token, branch_id).payload["acceptance"]["acceptance_id"]
    undecidable = _review(
        world, token, branch_id, acceptance_id=acc2, verdict="undecidable",
        reasons=["cannot tell"],
    )
    assert undecidable.status == 200, undecidable.payload
    assert undecidable.payload["candidate_delta"]["status"] == "skipped"
    assert not path.exists()

    # 重审通过（accepted）⇒ 这时才入队，且入队一次
    acc3 = _create_acceptance(world, token, branch_id).payload["acceptance"]["acceptance_id"]
    passed = _review(
        world, token, branch_id, acceptance_id=acc3, verdict="pass", reasons=["ok now"],
    )
    assert passed.status == 200, passed.payload
    assert passed.payload["candidate_delta"]["status"] == "enqueued"
    rows = _rows(path, "skill_candidates")
    assert len(rows) == 1
    assert rows[0]["source_ref"] == post.payload["handoff"]["delivery_id"]
    items = _rows(path, "candidate_delta_items")
    assert all(item["acceptance_id"] == acc3 for item in items)
    events = [
        e for e in _events(world, token, new_run_id) if e["event_type"] == "handoff.candidate_delta"
    ]
    assert len(events) == 1


# ══════════════════════════════════════════════════════════════════════════
# ④ profile 隔离 + 空 profile fail closed
# ══════════════════════════════════════════════════════════════════════════


def test_profile_isolation_only_owner_profile_row_written(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    path = world.memory_db_path

    def _branch_flow(name: str, profile: str, pattern: str, text: str) -> str:
        branch = _call(
            world, "POST", "/v1/agent-branches", token=token,
            body={"project_id": PRJ, "name": name, "file_scope": [f"mod-{name}"]},
        ).payload
        run = _succeeded_run(
            world, token, branch_id=branch["branch_id"], owner_profile=profile
        )
        head = _commit_in_worktree(branch, name=_scope_file(branch), text=text)
        delta = _candidate_delta()
        delta["skills"][0]["pattern"] = pattern
        res = _call(
            world, "POST", f"/v1/agent-runs/{run['run_id']}/handoff", token=token,
            body=_eng_manifest(branch, run["run_id"], head, candidate_delta=delta),
        )
        assert res.status == 201, res.payload
        acc = _create_acceptance(world, token, branch["branch_id"]).payload["acceptance"][
            "acceptance_id"
        ]
        reviewed = _review(
            world, token, branch["branch_id"], acceptance_id=acc, verdict="pass",
            reasons=["ok"],
        )
        assert reviewed.status == 200, reviewed.payload
        return branch["branch_id"]

    _branch_flow("b-alpha", PROFILE, "alpha-pattern", "print('a')\n")
    _branch_flow("b-beta", OTHER_PROFILE, "beta-pattern", "print('b')\n")

    queue = SkillCandidateQueue(str(path), min_sessions=1)
    alpha = queue.pending(profile_id=PROFILE)
    beta = queue.pending(profile_id=OTHER_PROFILE)
    assert [r.pattern for r in alpha] == ["alpha-pattern"]
    assert [r.pattern for r in beta] == ["beta-pattern"]
    # 空 profile / 别的 profile ⇒ fail closed（不返回全员聚合）
    assert queue.pending(profile_id="") == []
    assert queue.pending(profile_id="profile-gamma") == []

    alpha_items = hcd.list_delta_items(PROFILE, db_path=str(path))
    beta_items = hcd.list_delta_items(OTHER_PROFILE, db_path=str(path))
    assert {i["profile_id"] for i in alpha_items} == {PROFILE}
    assert {i["profile_id"] for i in beta_items} == {OTHER_PROFILE}
    assert hcd.list_delta_items("", db_path=str(path)) == []
    assert hcd.list_delta_items("profile-gamma", db_path=str(path)) == []


def test_empty_owner_profile_fails_closed_without_fallback(world, tmp_path, monkeypatch):
    # 把「当前进程 profile」设成别的值：空 owner_profile 绝不能回退到它
    monkeypatch.setenv("SHEPHERD_PROFILE", PROFILE)
    _, token, branch, run, _, _ = _new_branch_with_handoff(
        world, tmp_path, owner_profile="", delta=_candidate_delta()
    )
    acceptance_id = _create_acceptance(world, token, branch["branch_id"]).payload[
        "acceptance"
    ]["acceptance_id"]
    res = _review(
        world, token, branch["branch_id"], acceptance_id=acceptance_id, verdict="pass",
        reasons=["ok"],
    )
    assert res.status == 200, res.payload
    outcome = res.payload["candidate_delta"]
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "owner_profile_missing"
    assert outcome["profile_id"] == ""
    # 验收照常 accepted（入队失败不回滚验收）
    assert res.payload["branch_state"] == "accepted"
    assert res.payload["acceptance_state"] == "accepted"
    # 没有写任何 profile 的候选队列（记忆库都没被创建）
    assert not world.memory_db_path.exists()
    events = [e for e in _events(world, token, run["run_id"]) if e["event_type"] == "handoff.candidate_delta"]
    assert len(events) == 1
    ev = events[0]["payload"] if "payload" in events[0] else events[0]
    assert ev["status"] == "failed" and ev["reason"] == "owner_profile_missing"
    assert ev["retryable"] is True
    assert ev["profile_id"] == ""


# ══════════════════════════════════════════════════════════════════════════
# ⑤ 入队失败不回滚验收，留可重试状态
# ══════════════════════════════════════════════════════════════════════════


def test_enqueue_failure_does_not_rollback_acceptance(world, tmp_path, monkeypatch):
    _, token, branch, run, _head, payload = _new_branch_with_handoff(
        world, tmp_path, delta=_candidate_delta()
    )
    branch_id = branch["branch_id"]
    delivery_id = payload["handoff"]["delivery_id"]
    acceptance_id = _create_acceptance(world, token, branch_id).payload["acceptance"][
        "acceptance_id"
    ]
    # 记忆库路径指向一个目录 ⇒ sqlite 打不开 ⇒ 入队失败
    blocked = tmp_path / "blocked-memory-dir"
    blocked.mkdir()
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(blocked))

    res = _review(
        world, token, branch_id, acceptance_id=acceptance_id, verdict="pass",
        reasons=["ok"],
    )
    assert res.status == 200, res.payload
    # 🔴 验收不被回滚：branch/acceptance 仍是 accepted / done
    assert res.payload["branch_state"] == "accepted"
    assert res.payload["acceptance_state"] == "accepted"
    assert res.payload["acceptance"]["state"] == "done"
    assert res.payload["acceptance"]["verdict"] == "pass"
    outcome = res.payload["candidate_delta"]
    assert outcome["status"] == "failed"
    assert outcome["reason"] == "queue_unavailable"
    # trace 事件记录可重试的失败状态
    events = [e for e in _events(world, token, run["run_id"]) if e["event_type"] == "handoff.candidate_delta"]
    assert len(events) == 1
    ev = events[0]["payload"] if "payload" in events[0] else events[0]
    assert ev["status"] == "failed" and ev["retryable"] is True
    assert ev["delivery_id"] == delivery_id

    # 记忆库修好之后重试（同一 handoff 再入队）⇒ 成功一次，且验收结果不变
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(world.memory_db_path))
    view = world.get(f"/v1/agent-runs/{run['run_id']}/handoff", token=token).payload
    retry = hcd.enqueue_handoff_delta(
        owner_profile=PROFILE,
        delta=view["handoff"]["manifest"]["candidate_delta"],
        delivery_id=delivery_id,
        run_id=run["run_id"],
        branch_id=branch_id,
        acceptance_id=acceptance_id,
        db_path=str(world.memory_db_path),
    )
    assert retry["status"] == "enqueued"
    assert len(_rows(world.memory_db_path, "skill_candidates")) == 1
    assert len(_rows(world.memory_db_path, "candidate_delta_items")) == 3
    # 再重试一次（幂等）
    again = hcd.enqueue_handoff_delta(
        owner_profile=PROFILE,
        delta=view["handoff"]["manifest"]["candidate_delta"],
        delivery_id=delivery_id,
        db_path=str(world.memory_db_path),
    )
    assert again["status"] == "enqueued" and again["deduplicated"] is True
    assert len(_rows(world.memory_db_path, "skill_candidates")) == 1


def test_enqueue_partial_failure_records_retryable_state(world, tmp_path, monkeypatch):
    path = world.memory_db_path
    delta = _candidate_delta()
    delivery_id = "dlv_partial_fail"

    def _boom(*_a: Any, **_kw: Any) -> int:
        raise RuntimeError("skill queue write exploded")

    monkeypatch.setattr(SkillCandidateQueue, "record", _boom)
    first = hcd.enqueue_handoff_delta(
        owner_profile=PROFILE,
        delta=delta,
        delivery_id=delivery_id,
        run_id="run-1",
        branch_id="br-1",
        acceptance_id="acc-1",
        db_path=str(path),
    )
    assert first["status"] == "failed"
    assert "skill queue write exploded" in first["reason"]
    assert first.get("retryable") is True
    state = hcd.enqueue_state(PROFILE, delivery_id, db_path=str(path))
    assert state is not None and state["status"] == "failed" and state["attempts"] == 1
    failed = hcd.list_failed_enqueues(PROFILE, db_path=str(path))
    assert [item["delivery_id"] for item in failed] == [delivery_id]
    # 失败状态是「可重试」：台账在、候选行已先落（不重复）
    assert len(_rows(path, "candidate_delta_items")) == 3
    assert _rows(path, "skill_candidates") == []

    # 重试（恢复真实 record）⇒ 成功，不重复写候选行
    monkeypatch.undo()
    retry = hcd.enqueue_handoff_delta(
        owner_profile=PROFILE,
        delta=delta,
        delivery_id=delivery_id,
        run_id="run-1",
        branch_id="br-1",
        acceptance_id="acc-1",
        db_path=str(path),
    )
    assert retry["status"] == "enqueued"
    state = hcd.enqueue_state(PROFILE, delivery_id, db_path=str(path))
    assert state["status"] == "enqueued" and state["attempts"] == 2
    assert hcd.list_failed_enqueues(PROFILE, db_path=str(path)) == []
    assert len(_rows(path, "candidate_delta_items")) == 3
    rows = _rows(path, "skill_candidates")
    assert len(rows) == 1 and rows[0]["pattern"] == "verify-before-commit"


# ══════════════════════════════════════════════════════════════════════════
# ⑥ 与 L1 候选队列对齐：重复接受同一 pattern 累积为独立证据
# ══════════════════════════════════════════════════════════════════════════


def test_repeated_accepted_handoffs_build_l1_evidence_and_are_consumable(world, tmp_path):
    repo, _ = _make_repo(tmp_path)
    _setup_project(world, repo)
    token = _human(world, OWNER_UID)
    path = world.memory_db_path

    for index in range(3):
        branch = _call(
            world, "POST", "/v1/agent-branches", token=token,
            body={"project_id": PRJ, "name": f"b-ev-{index}", "file_scope": [f"ev-{index}"]},
        ).payload
        run = _succeeded_run(
            world, token, branch_id=branch["branch_id"], owner_profile=PROFILE
        )
        head = _commit_in_worktree(
            branch, name=_scope_file(branch), text=f"print('branch {index}')\n"
        )
        res = _call(
            world, "POST", f"/v1/agent-runs/{run['run_id']}/handoff", token=token,
            body=_eng_manifest(branch, run["run_id"], head, candidate_delta=_candidate_delta()),
        )
        assert res.status == 201, res.payload
        acc = _create_acceptance(world, token, branch["branch_id"]).payload["acceptance"][
            "acceptance_id"
        ]
        reviewed = _review(
            world, token, branch["branch_id"], acceptance_id=acc, verdict="pass",
            reasons=["ok"],
        )
        assert reviewed.status == 200, reviewed.payload
        assert reviewed.payload["candidate_delta"]["status"] == "enqueued"

    rows = _rows(path, "skill_candidates")
    assert len(rows) == 1
    assert rows[0]["session_count"] == 3
    digests = json.loads(rows[0]["session_digests"])
    assert len(set(digests)) == 3

    # L1 门槛（跨 ≥3 次独立交付/会话）已达标 ⇒ 既有 aggregate 可消费
    queue = SkillCandidateQueue(str(path), min_sessions=3)
    eligible = queue.aggregate(profile_id=PROFILE)
    assert [r.pattern for r in eligible] == ["verify-before-commit"]
    assert eligible[0].session_count == 3
    # 别的 profile 仍看不到（profile 隔离）
    assert queue.aggregate(profile_id=OTHER_PROFILE) == []
    # 只入候选队列：没有在此生成任何 L3 SKILL.md（队列层不建文件）
    assert list(tmp_path.rglob("SKILL.md")) == []


def test_enqueue_disabled_import_path_returns_failed_without_raising(tmp_path):
    """直接调用：owner_profile 为空 / delta 形状非法 ⇒ 不抛异常，返回 failed。"""
    missing = hcd.enqueue_handoff_delta(
        owner_profile="", delta=_candidate_delta(), delivery_id="dlv-1",
        db_path=str(tmp_path / "mem.db"),
    )
    assert missing["status"] == "failed" and missing["reason"] == "owner_profile_missing"
    assert not (tmp_path / "mem.db").exists()
    bad = hcd.enqueue_handoff_delta(
        owner_profile=PROFILE, delta=["not", "an", "object"], delivery_id="dlv-1",
        db_path=str(tmp_path / "mem.db"),
    )
    assert bad["status"] == "failed" and bad["reason"] == "invalid_delta"
    no_delivery = hcd.enqueue_handoff_delta(
        owner_profile=PROFILE, delta=_candidate_delta(), delivery_id="",
        db_path=str(tmp_path / "mem.db"),
    )
    assert no_delivery["status"] == "failed" and no_delivery["reason"] == "delivery_id_missing"
    empty = hcd.enqueue_handoff_delta(
        owner_profile=PROFILE, delta=None, delivery_id="dlv-2",
        db_path=str(tmp_path / "mem.db"),
    )
    assert empty["status"] == "skipped" and empty["reason"] == "no_candidate_delta"


def test_old_skill_candidates_table_gets_source_columns_by_self_heal(tmp_path):
    """旧 ``skill_candidates`` 表（无来源列）⇒ 只加不删自愈，旧行照旧可读。"""
    path = tmp_path / "legacy-memory.db"
    conn = sqlite3.connect(str(path))
    conn.executescript(
        """
        CREATE TABLE skill_candidates (
            id            INTEGER PRIMARY KEY AUTOINCREMENT,
            profile_id    TEXT    NOT NULL DEFAULT '',
            user_id       TEXT    NOT NULL DEFAULT '',
            pattern       TEXT    NOT NULL,
            title         TEXT    NOT NULL DEFAULT '',
            trigger_text  TEXT    NOT NULL DEFAULT '',
            confidence    REAL    NOT NULL DEFAULT 0.0,
            session_count INTEGER NOT NULL DEFAULT 0,
            session_digests TEXT  NOT NULL DEFAULT '[]',
            status        TEXT    NOT NULL DEFAULT 'pending',
            created_at    TEXT    NOT NULL DEFAULT '',
            updated_at    TEXT    NOT NULL DEFAULT ''
        );
        INSERT INTO skill_candidates(profile_id, user_id, pattern, title, confidence,
                                     session_count, session_digests, status)
        VALUES('profile-legacy', '', 'old-pattern', '旧候选', 0.7, 3, '["abc"]', 'pending');
        """
    )
    conn.commit()
    conn.close()

    queue = SkillCandidateQueue(str(path), min_sessions=1)
    pending = queue.pending(profile_id="profile-legacy")
    assert [r.pattern for r in pending] == ["old-pattern"]
    assert pending[0].source == "imprint"
    assert pending[0].source_ref == ""
    # 新写法（带来源）在同一张老表上可用
    added = queue.record(
        [_draft("new-pattern")],
        digest="digest-1",
        profile_id="profile-legacy",
        source="handoff",
        source_ref="dlv-1",
    )
    assert added == 1
    by_pattern = {r.pattern: r for r in queue.pending(profile_id="profile-legacy")}
    assert by_pattern["old-pattern"].source == "imprint"
    assert by_pattern["new-pattern"].source == "handoff"
    assert by_pattern["new-pattern"].source_ref == "dlv-1"


def _draft(pattern: str):
    from shepherd.learning.skill_candidates import SkillCandidateDraft

    return SkillCandidateDraft(pattern=pattern, title="t", trigger="g", confidence=0.7)
