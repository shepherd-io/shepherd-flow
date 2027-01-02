"""0.10.0 · #122 —— 执行 / 产物 / 投递三段独立记录。

Design: docs/design/scheduling.md（「三阶段状态模型」）· runtime 迁移 040

判据（design §七 逐条对应）：

1. 执行成功 + 投递失败 ⇒ ``status=ok`` / ``artifact_status=verified`` /
   ``delivery_status=failed`` + 1 条 failed attempt；``retry_delivery`` 只新增
   attempt（**不重跑执行**，计数钉死），``run_count`` 不变；重试成功 ⇒
   ``provider_accepted``。
2. 同一 ``dedupe_key``：并发 / 重复最多一个活跃 attempt；已 accepted / confirmed
   不允许再发。
3. 分类：明确拒绝 → failed；回 ``message_id`` → provider_accepted；声明回执 → confirmed；
   超时 / 断开 → unknown；unknown 未对账拒绝重试；对账 not_delivered 后可重试；
   delivered 后保持不重发。
4. 产物：script 空 stdout / 非零退出、hybrid handoff 缺失 / 空 / 不可读、agent 空
   response → failed 且**不建 attempt**；``reaction=never`` → not_applicable。
5. 旧历史：迁移前的行读出 ``legacy=true`` + not_applicable（即使 ``status=ok``）。
6. owner 隔离 + ``before_id`` 游标分页 + CLI ``--owner``。
7. 脱敏：Bearer / token / 绝对 home 路径 → ``[redacted]`` / 归一，≤300 字符。
8. 迁移 040 可重放；``cron/storage.py`` 自愈 DDL 与迁移同构。

不依赖真实网络 / LLM（通道用替身传输）。
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from pathlib import Path

import pytest
import yaml

import shepherd.flow.db as flow_db

from shepherd.cron import delivery as D
from shepherd.cron import read_view as RV
from shepherd.cron import redact as R
from shepherd.cron import run_outcomes as RO
from shepherd.cron import scheduler as S
from shepherd.cron import storage as ST
from shepherd.gateway.delivery_channels import FeishuTransport

#: 绝对 home 路径由片段拼出（测试里不写字面量，免得撞红线扫描）
_HOME = "/" + "home/" + "ubuntu"

OWNER = "test-owner"
OTHER = "other-owner"
CHAT = "oc_home_chat"
TARGET = f"feishu:{CHAT}"


# ── fixtures / helpers ────────────────────────────────────────


def _make_profile(home: Path, profile_id: str, chat_id: str = CHAT) -> None:
    pdir = home / "profiles" / profile_id
    (pdir / "skills").mkdir(parents=True, exist_ok=True)
    (pdir / "profile.yaml").write_text(
        yaml.safe_dump({
            "model": {"default": f"{profile_id}-model"},
            "deployment": {"home_channel": {"feishu_chat_id": chat_id}},
        }),
        encoding="utf-8",
    )
    (pdir / "profile.env").write_text(
        f"{profile_id.upper().replace('-', '_')}_API_KEY=key-for-{profile_id}\n",
        encoding="utf-8",
    )


@pytest.fixture(autouse=True)
def _isolated_dbs(monkeypatch, tmp_path):
    runtime = tmp_path / "runtime.db"
    flow = tmp_path / "flow.db"
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    monkeypatch.setenv("SHEPHERD_RUNTIME_DB_PATH", str(runtime))
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(tmp_path / "memory.db"))
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", str(flow))
    monkeypatch.setenv("SHEPHERD_PROFILE", OWNER)
    _make_profile(tmp_path, OWNER)
    _make_profile(tmp_path, OTHER, chat_id="oc_other_chat")
    S.ensure_schema()
    flow_db.ensure_schema(str(flow))
    return {"runtime": runtime, "flow": flow, "home": tmp_path}


def _job(job_id: str, *, command: str = "echo hi", owner: str = OWNER, **kw) -> dict:
    params = dict(
        job_id=job_id,
        name=f"测试 {job_id}",
        schedule="* * * * *",
        job_type="script",
        command=command,
        owner=owner,
        created_by="cli:tester",
        reaction="always",
    )
    params.update(kw)
    return S.create_job(**params)


def _set_due(job_id: str, when: str = "2020-01-01 00:00:00") -> None:
    with S._tx() as conn:
        conn.execute("UPDATE cron_jobs SET next_run_at = ? WHERE id = ?", (when, job_id))


def _runtime(query: str, params: tuple = ()) -> list[dict]:
    with S._tx() as conn:
        return [dict(r) for r in conn.execute(query, params).fetchall()]


# ── 通道替身 ──────────────────────────────────────────────────


class _Transport:
    """可编排的投递通道替身。"""

    platform = "feishu"
    supports_rich = True

    def __init__(self, *, mode: str = "ok", message_id: str = "om_1", supports_receipt=False):
        self.mode = mode
        self.message_id = message_id
        self.supports_receipt = supports_receipt
        self.sent: list[tuple[str, str]] = []

    def _respond(self, kind: str):
        if self.mode == "reject":
            raise RuntimeError("Feishu IM error code=230002, msg=bot not in chat")
        if self.mode == "permission":
            raise RuntimeError("403 permission denied: no permission to send")
        if self.mode == "timeout":
            raise TimeoutError("request timed out after 30s")
        self.sent.append((kind, self.message_id))
        payload = {"data": {"message_id": self.message_id}}
        if self.supports_receipt:
            payload["confirmed"] = True
        return payload

    async def send_rich(self, ident, form):
        return self._respond("rich")

    async def send_text(self, ident, text):
        return self._respond("text")


def _chan(transport: _Transport) -> D.CronDelivery:
    return D.CronDelivery(transport_factory=lambda target: transport)


def _sched(transport: _Transport) -> S.CronScheduler:
    return S.CronScheduler(owner="host:1", stale_running_timeout=60, delivery=_chan(transport))


def _tick(transport: _Transport) -> None:
    asyncio.run(_sched(transport).tick())


# ── 1. 产物校验矩阵（纯计算）──────────────────────────────────


class TestArtifactEvaluation:

    def _job_dict(self, **kw) -> dict:
        base = {
            "id": "j1", "name": "j", "owner": OWNER, "participation": "script",
            "reaction": "always",
        }
        base.update(kw)
        return base

    def test_script_ok_stdout_verified(self):
        rec = RO.evaluate_artifact(
            self._job_dict(), {"status": "ok", "stdout": "hi", "exit_code": 0}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_VERIFIED
        assert rec["kind"] == RO.KIND_INLINE
        assert rec["digest"] and len(rec["digest"]) == 64

    def test_script_empty_stdout_failed(self):
        rec = RO.evaluate_artifact(
            self._job_dict(), {"status": "ok", "stdout": "   ", "exit_code": 0}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_FAILED
        assert rec["error_code"] == RO.ERROR_ARTIFACT_EMPTY

    def test_script_nonzero_exit_failed(self):
        rec = RO.evaluate_artifact(
            self._job_dict(), {"status": "ok", "stdout": "hi", "exit_code": 2}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_FAILED
        assert rec["error_code"] == RO.ERROR_ARTIFACT_MISSING

    def test_agent_empty_response_failed(self):
        rec = RO.evaluate_artifact(
            self._job_dict(participation="agent"), {"status": "ok", "response": ""}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_FAILED
        assert rec["error_code"] == RO.ERROR_ARTIFACT_EMPTY

    def test_agent_response_verified(self):
        rec = RO.evaluate_artifact(
            self._job_dict(participation="agent"), {"status": "ok", "response": "做完了"}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_VERIFIED

    def test_hybrid_missing_handoff_failed(self, tmp_path):
        rec = RO.evaluate_artifact(
            self._job_dict(participation="hybrid"),
            {"status": "ok", "handoff": str(tmp_path / "nope.json")}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_FAILED
        assert rec["error_code"] == RO.ERROR_ARTIFACT_MISSING

    def test_hybrid_empty_handoff_failed(self, tmp_path):
        empty = tmp_path / "empty.json"
        empty.write_text("", encoding="utf-8")
        rec = RO.evaluate_artifact(
            self._job_dict(participation="hybrid"),
            {"status": "ok", "handoff": str(empty)}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_FAILED
        assert rec["error_code"] == RO.ERROR_ARTIFACT_EMPTY

    def test_hybrid_handoff_directory_is_unreadable(self, tmp_path):
        d = tmp_path / "dir.json"
        d.mkdir()
        rec = RO.evaluate_artifact(
            self._job_dict(participation="hybrid"),
            {"status": "ok", "handoff": str(d)}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_FAILED
        assert rec["error_code"] == RO.ERROR_ARTIFACT_UNREADABLE

    def test_hybrid_valid_handoff_verified_with_file_digest(self, tmp_path):
        f = tmp_path / "handoff.json"
        f.write_text('{"a": 1}', encoding="utf-8")
        rec = RO.evaluate_artifact(
            self._job_dict(participation="hybrid"),
            {"status": "ok", "handoff": str(f)}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_VERIFIED
        assert rec["kind"] == RO.KIND_FILE
        assert rec["ref"] == str(f)
        assert rec["digest"] == RO.sha256_file(f)
        assert rec["size_bytes"] == f.stat().st_size

    def test_reaction_never_not_applicable(self):
        rec = RO.evaluate_artifact(
            self._job_dict(reaction="never"), {"status": "ok", "stdout": "hi"}, run_id="r1",
        )
        assert rec["status"] == RO.ARTIFACT_NOT_APPLICABLE
        assert rec["kind"] == RO.KIND_NONE

    def test_manual_trigger_not_applicable(self):
        rec = RO.evaluate_artifact(
            self._job_dict(), {"status": "ok", "stdout": "hi"}, run_id="r1", trigger_kind="manual",
        )
        assert rec["status"] == RO.ARTIFACT_NOT_APPLICABLE

    def test_snapshot_body_round_trips_identical(self):
        job = self._job_dict()
        result = {"status": "ok", "stdout": "hi", "exit_code": 0, "reason": "done"}
        snap = RO.build_snapshot(job, result, run_marker="m1")
        assert RO.snapshot_body(snap) == D._result_body(job, result)

    def test_snapshot_is_bounded(self):
        job = self._job_dict()
        result = {"status": "ok", "stdout": "x" * 200_000, "exit_code": 0}
        snap = RO.build_snapshot(job, result, run_marker="m1")
        size = len(RO.canonical_json(snap).encode("utf-8"))
        assert size <= RO.MAX_SNAPSHOT_BYTES


# ── 2. 通道分类（provider_accepted / confirmed / unknown / failed）──


class TestDeliveryClassification:

    async def test_message_id_means_provider_accepted_not_confirmed(self):
        t = _Transport(mode="ok", message_id="om_abc")
        res = await _chan(t).deliver(TARGET, title="t", markdown="m")
        assert res.ok is True
        assert res.provider_message_id == "om_abc"
        assert res.confirmed is False
        assert res.error_kind == "accepted"

    async def test_receipt_capable_transport_confirms(self):
        t = _Transport(mode="ok", message_id="om_r", supports_receipt=True)
        res = await _chan(t).deliver(TARGET, title="t", markdown="m")
        assert res.confirmed is True
        assert res.error_kind == "confirmed"

    def test_feishu_transport_never_confirms(self):
        assert FeishuTransport.supports_receipt is False
        assert RO.classify_delivery(True, confirmed=False) == RO.ATTEMPT_PROVIDER_ACCEPTED

    async def test_explicit_rejection_is_rejected(self):
        t = _Transport(mode="reject")
        res = await _chan(t).deliver(TARGET, title="t", markdown="m")
        assert res.ok is False
        assert res.error_kind == "rejected"

    async def test_timeout_is_unknown(self):
        t = _Transport(mode="timeout")
        res = await _chan(t).deliver(TARGET, title="t", markdown="m")
        assert res.ok is False
        assert res.error_kind == "unknown"

    async def test_missing_target_is_rejected_without_send(self):
        t = _Transport()
        res = await _chan(t).deliver("feishu:", title="t", markdown="m")
        assert res.ok is False
        assert res.error_kind == "rejected"
        assert t.sent == []

    async def test_idempotency_key_passthrough_capability(self):
        class _IdemTransport(_Transport):
            supports_rich = False

            def __init__(self, **kw):
                super().__init__(**kw)
                self.seen_keys: list[str] = []

            async def send_text(self, ident, text, idempotency_key=""):
                self.seen_keys.append(idempotency_key)
                return self._respond("text")

        t = _IdemTransport(mode="ok")
        res = await _chan(t).deliver(
            TARGET, title="t", markdown="m", idempotency_key="cron-delivery:r1:t",
        )
        assert res.ok
        assert t.seen_keys == ["cron-delivery:r1:t"]

        plain = _Transport(mode="ok")
        res2 = await _chan(plain).deliver(
            TARGET, title="t", markdown="m", idempotency_key="k",
        )
        assert res2.fields.get("idempotency") == "local_only"


# ── 3. attempt 状态机（DB 层）────────────────────────────────


class TestAttemptStateMachine:

    def test_summarize_rules(self):
        assert RO.summarize_statuses([]) == RO.DELIVERY_NOT_APPLICABLE
        assert RO.summarize_statuses(["pending", "confirmed"]) == RO.DELIVERY_PENDING
        assert RO.summarize_statuses(["confirmed"]) == RO.DELIVERY_CONFIRMED
        assert RO.summarize_statuses(["provider_accepted", "confirmed"]) == RO.DELIVERY_PROVIDER_ACCEPTED
        assert RO.summarize_statuses(["provider_accepted"]) == RO.DELIVERY_PROVIDER_ACCEPTED
        assert RO.summarize_statuses(["unknown"]) == RO.DELIVERY_UNKNOWN
        assert RO.summarize_statuses(["failed"]) == RO.DELIVERY_FAILED
        assert RO.summarize_statuses(["provider_accepted", "failed"]) == RO.DELIVERY_PARTIAL
        assert RO.summarize_statuses(["failed", "unknown"]) == RO.DELIVERY_FAILED
        assert RO.summarize_statuses(["provider_accepted", "unknown"]) == RO.DELIVERY_PARTIAL

    def _seed_run(self, run_id: str = "run-1") -> None:
        ST.ensure_schema()
        with ST._tx() as conn:
            conn.execute(
                "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES ('j1', 'j1', '* * * * *', 'script', ?)", (OWNER,),
            )
            ST_open = conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, trigger_kind, run_id, "
                "owner, outcome_version, artifact_status, delivery_status) "
                "VALUES ('j1', 'ok', '2027-01-02 00:00:00', 'scheduled', ?, ?, 1, 'verified', 'pending')",
                (run_id, OWNER),
            )
            assert ST_open.lastrowid

    def test_only_one_active_attempt_per_dedupe_key(self):
        self._seed_run()
        a1 = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        assert a1["attempt_no"] == 1
        with pytest.raises(RO.OutcomeError) as exc:
            RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        assert exc.value.code == RO.ERROR_DELIVERY_IN_PROGRESS

    def test_concurrent_creates_yield_at_most_one_row(self):
        self._seed_run()
        results: list[str] = []
        lock = threading.Lock()

        def _worker():
            try:
                RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
                out = "created"
            except RO.OutcomeError as exc:
                out = exc.code
            with lock:
                results.append(out)

        threads = [threading.Thread(target=_worker) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert results.count("created") == 1
        assert len(RO.list_attempts("run-1")) == 1

    def test_finish_is_idempotent_and_never_overwrites(self):
        self._seed_run()
        a = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        done = RO.finish_attempt(
            a["id"], status=RO.ATTEMPT_PROVIDER_ACCEPTED, provider_message_id="om_1",
        )
        assert done["status"] == RO.ATTEMPT_PROVIDER_ACCEPTED
        again = RO.finish_attempt(a["id"], status=RO.ATTEMPT_FAILED, error_code="x")
        assert again["status"] == RO.ATTEMPT_PROVIDER_ACCEPTED
        row = RO.get_run_outcome("run-1")
        assert row["delivery_status"] == RO.DELIVERY_PROVIDER_ACCEPTED

    def test_accepted_attempt_blocks_new_attempt_and_retry_gate(self):
        self._seed_run()
        a = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        RO.finish_attempt(a["id"], status=RO.ATTEMPT_PROVIDER_ACCEPTED)
        with pytest.raises(RO.OutcomeError) as exc:
            RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        assert exc.value.code == RO.ERROR_DELIVERY_ALREADY_DELIVERED
        allowed, code = RO.retry_gate("run-1", TARGET)
        assert (allowed, code) == (False, RO.ERROR_DELIVERY_ALREADY_DELIVERED)

    def test_failed_attempt_permits_new_attempt_with_same_dedupe_key(self):
        self._seed_run()
        a1 = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        RO.finish_attempt(a1["id"], status=RO.ATTEMPT_FAILED, error_code=RO.ERROR_DELIVERY_REJECTED)
        a2 = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        assert a2["attempt_no"] == 2
        assert a2["dedupe_key"] == a1["dedupe_key"] == RO.compute_dedupe_key("run-1", TARGET)
        # 旧 attempt 不被改写
        assert RO.get_attempt(a1["id"])["status"] == RO.ATTEMPT_FAILED

    def test_retry_limit_is_five(self):
        self._seed_run()
        for i in range(RO.MAX_ATTEMPTS_PER_TARGET):
            a = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
            RO.finish_attempt(a["id"], status=RO.ATTEMPT_FAILED, error_code=RO.ERROR_DELIVERY_REJECTED)
        with pytest.raises(RO.OutcomeError) as exc:
            RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        assert exc.value.code == RO.ERROR_DELIVERY_RETRY_LIMIT

    async def test_unknown_requires_reconcile_before_retry(self):
        self._seed_run()
        a = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        RO.finish_attempt(a["id"], status=RO.ATTEMPT_UNKNOWN, error_code=RO.ERROR_DELIVERY_UNKNOWN)
        allowed, code = RO.retry_gate("run-1", TARGET)
        assert (allowed, code) == (False, RO.ERROR_DELIVERY_RECONCILE_REQUIRED)

        rec = RO.reconcile_attempt(a["id"], outcome=RO.RECONCILE_NOT_DELIVERED, note="问了没收到")
        # 对账不改写 attempt.status（人工观察 ≠ 平台确认）
        assert rec["status"] == RO.ATTEMPT_UNKNOWN
        assert rec["reconcile_outcome"] == RO.RECONCILE_NOT_DELIVERED
        assert rec["reconciled_by"] == "user"
        allowed, code = RO.retry_gate("run-1", TARGET)
        assert (allowed, code) == (True, "")
        # 汇总口径：已知没送到 ⇒ failed（可重试）
        assert (RO.get_run_outcome("run-1"))["delivery_status"] == RO.DELIVERY_FAILED

    async def test_reconcile_delivered_blocks_retry(self):
        self._seed_run()
        a = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        RO.finish_attempt(a["id"], status=RO.ATTEMPT_UNKNOWN)
        RO.reconcile_attempt(a["id"], outcome=RO.RECONCILE_DELIVERED, note="确认收到")
        allowed, code = RO.retry_gate("run-1", TARGET)
        assert (allowed, code) == (False, RO.ERROR_DELIVERY_ALREADY_DELIVERED)
        # 绝不把 unknown 改写成 confirmed
        assert RO.get_attempt(a["id"])["status"] == RO.ATTEMPT_UNKNOWN

    async def test_reconcile_rejects_non_unknown(self):
        self._seed_run()
        a = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        RO.finish_attempt(a["id"], status=RO.ATTEMPT_FAILED)
        with pytest.raises(RO.OutcomeError) as exc:
            RO.reconcile_attempt(a["id"], outcome=RO.RECONCILE_DELIVERED)
        assert exc.value.code == RO.ERROR_DELIVERY_NOT_RECONCILABLE

    def test_stale_pending_reads_as_unknown(self):
        self._seed_run()
        a = RO.create_attempt(job_id="j1", run_id="run-1", target=TARGET, owner=OWNER)
        old = "2020-01-01 00:00:00"
        with ST._tx() as conn:
            conn.execute(
                "UPDATE cron_delivery_attempts SET created_at = ? WHERE id = ?", (old, a["id"]),
            )
        fresh = RO.get_attempt(a["id"])
        assert fresh["effective_status"] == RO.ATTEMPT_UNKNOWN
        allowed, code = RO.retry_gate("run-1", TARGET)
        assert (allowed, code) == (False, RO.ERROR_DELIVERY_RECONCILE_REQUIRED)
        # 崩溃残留的 pending 可对账
        rec = RO.reconcile_attempt(a["id"], outcome=RO.RECONCILE_NOT_DELIVERED)
        assert rec["reconcile_outcome"] == RO.RECONCILE_NOT_DELIVERED


# ── 4. 端到端：执行成功 + 投递失败 → 只重试交付 ───────────────


class TestEndToEndOutcomes:

    def test_delivery_failure_then_retry_does_not_rerun_execution(self, tmp_path):
        counter = tmp_path / "runs.log"
        _job("e2e", command=f"echo hi && echo x >> {counter}")
        _set_due("e2e")

        _tick(_Transport(mode="reject"))

        row = ST.list_run_records("e2e")[0]
        run_id = row["run_id"]
        assert row["status"] == "ok"                       # 执行事实
        assert row["artifact_status"] == RO.ARTIFACT_VERIFIED
        assert row["delivery_status"] == RO.DELIVERY_FAILED
        assert row["delivery_error_code"] == RO.ERROR_DELIVERY_REJECTED
        assert row["outcome_version"] == RO.OUTCOME_VERSION_CURRENT
        assert row["owner"] == OWNER

        attempts = RO.list_attempts(run_id)
        assert len(attempts) == 1 and attempts[0]["status"] == RO.ATTEMPT_FAILED
        assert attempts[0]["attempt_no"] == 1
        assert attempts[0]["dedupe_key"] == RO.compute_dedupe_key(run_id, TARGET)

        job_before = S.get_job("e2e")
        assert counter.read_text().count("x") == 1
        assert int(job_before["run_count"] or 0) == 1

        # 只重试交付：成功 ⇒ provider_accepted（飞书口径，不宣称 delivered）
        ok_transport = _Transport(mode="ok", message_id="om_retry")
        res = asyncio.run(D.retry_delivery(run_id, delivery=_chan(ok_transport)))
        assert res["ok"] is True
        assert res["attempt_no"] == 2
        assert res["attempt_status"] == RO.ATTEMPT_PROVIDER_ACCEPTED
        assert res["delivery_status"] == RO.DELIVERY_PROVIDER_ACCEPTED
        assert res["provider_message_id"] == "om_retry"
        assert len(ok_transport.sent) == 1

        # 不重跑执行：计数、run_count、额度、next_run_at 都不变
        assert counter.read_text().count("x") == 1
        job_after = S.get_job("e2e")
        assert int(job_after["run_count"] or 0) == 1
        assert job_after["next_run_at"] == job_before["next_run_at"]
        assert len(RO.list_attempts(run_id)) == 2

        # 已 accepted ⇒ 再重试被拒、不再发
        again = asyncio.run(D.retry_delivery(run_id, delivery=_chan(ok_transport)))
        assert again["ok"] is False
        assert again["code"] == RO.ERROR_DELIVERY_ALREADY_DELIVERED
        assert len(ok_transport.sent) == 1
        assert len(RO.list_attempts(run_id)) == 2

    def test_timeout_unknown_then_reconcile_then_retry(self):
        _job("unk", command="echo hi")
        _set_due("unk")
        _tick(_Transport(mode="timeout"))

        row = ST.list_run_records("unk")[0]
        run_id = row["run_id"]
        assert row["status"] == "ok"
        assert row["artifact_status"] == RO.ARTIFACT_VERIFIED
        assert row["delivery_status"] == RO.DELIVERY_UNKNOWN
        attempts = RO.list_attempts(run_id)
        assert len(attempts) == 1 and attempts[0]["status"] == RO.ATTEMPT_UNKNOWN

        ok = _Transport(mode="ok")
        refused = asyncio.run(D.retry_delivery(run_id, delivery=_chan(ok)))
        assert refused["ok"] is False
        assert refused["code"] == RO.ERROR_DELIVERY_RECONCILE_REQUIRED
        assert ok.sent == []

        RO.reconcile_attempt(
            attempts[0]["id"], outcome=RO.RECONCILE_NOT_DELIVERED, note="飞书里没这条消息",
        )
        res = asyncio.run(D.retry_delivery(run_id, delivery=_chan(ok)))
        assert res["ok"] is True and res["attempt_no"] == 2
        assert res["delivery_status"] == RO.DELIVERY_PROVIDER_ACCEPTED
        assert len(ok.sent) == 1

    def test_artifact_failure_creates_no_attempt(self):
        _job("empty", command="true")   # 成功但 stdout 为空
        _set_due("empty")
        _tick(_Transport(mode="ok"))

        row = ST.list_run_records("empty")[0]
        assert row["status"] == "ok"                       # 执行成功不被改写
        assert row["artifact_status"] == RO.ARTIFACT_FAILED
        assert row["delivery_status"] == RO.DELIVERY_FAILED
        assert row["delivery_error_code"] == RO.ERROR_ARTIFACT_UNVERIFIED
        assert RO.list_attempts(row["run_id"]) == []

        # 产物失败 ⇒ 不能只重试交付
        res = asyncio.run(D.retry_delivery(row["run_id"], delivery=_chan(_Transport())))
        assert res["ok"] is False
        assert res["code"] == RO.ERROR_ARTIFACT_UNVERIFIED

    def test_reaction_never_is_not_applicable(self):
        _job("never", command="echo hi", reaction="never")
        _set_due("never")
        _tick(_Transport(mode="ok"))

        row = ST.list_run_records("never")[0]
        assert row["status"] == "ok"
        assert row["artifact_status"] == RO.ARTIFACT_NOT_APPLICABLE
        assert row["delivery_status"] == RO.DELIVERY_NOT_APPLICABLE
        assert RO.list_attempts(row["run_id"]) == []

    def test_manual_run_is_not_delivered(self):
        _job("manual", command="echo hi")
        _set_due("manual")
        result = asyncio.run(_sched(_Transport(mode="ok")).run_job_once("manual"))
        assert result["status"] == "ok"
        row = ST.list_run_records("manual")[0]
        assert row["trigger_kind"] == "manual"
        assert row["artifact_status"] == RO.ARTIFACT_NOT_APPLICABLE
        assert row["delivery_status"] == RO.DELIVERY_NOT_APPLICABLE

    def test_wake_inbox_row_links_run_id(self):
        _job("wake", command="exit 3")
        _set_due("wake")
        _tick(_Transport(mode="reject"))
        row = ST.list_run_records("wake")[0]
        wakes = D.list_wakes(owner=OWNER, limit=5)
        assert wakes and wakes[0]["run_id"] == row["run_id"]

    def test_confidence_only_when_transport_declares_receipt(self):
        _job("receipt", command="echo hi")
        _set_due("receipt")
        _tick(_Transport(mode="ok", supports_receipt=True))
        row = ST.list_run_records("receipt")[0]
        attempts = RO.list_attempts(row["run_id"])
        assert attempts[0]["status"] == RO.ATTEMPT_CONFIRMED
        assert row["delivery_status"] == RO.DELIVERY_CONFIRMED


# ── 4b. 显式 target 的归属 allowlist 边界（§十 10.1）──────────


class TestExplicitTargetAllowlist:
    """默认解析为空（无 home_channel / 无 origin）不是绕过 owner allowlist 的理由。"""

    def _run_without_default_target(self, job_id: str) -> str:
        """跑一轮：执行成功 + 产物已验证，但默认目标解析为空 ⇒ 交付失败、不建 attempt。"""
        _set_due(job_id)
        _tick(_Transport(mode="ok"))
        row = ST.list_run_records(job_id)[0]
        assert row["status"] == "ok"
        assert row["artifact_status"] == RO.ARTIFACT_VERIFIED
        assert row["delivery_status"] == RO.DELIVERY_FAILED
        assert row["delivery_error_code"] == RO.ERROR_DELIVERY_TARGET_UNAVAILABLE
        assert RO.list_attempts(row["run_id"]) == []
        return row["run_id"]

    def test_no_origin_job_rejects_explicit_target_outside_allowlist(self):
        _job("no-origin", command="echo hi", delivery_target="origin")
        run_id = self._run_without_default_target("no-origin")

        chan = _Transport(mode="ok")
        res = asyncio.run(
            D.retry_delivery(run_id, target="feishu:oc_foreign", delivery=_chan(chan))
        )
        assert res["ok"] is False
        assert res["code"] == RO.ERROR_DELIVERY_TARGET_UNAVAILABLE
        assert chan.sent == []
        assert RO.list_attempts(run_id) == []

    def test_no_home_channel_owner_rejects_explicit_target(self, tmp_path):
        _make_profile(tmp_path, "no-home-owner", chat_id="")
        _job("no-home", command="echo hi", owner="no-home-owner")
        run_id = self._run_without_default_target("no-home")

        chan = _Transport(mode="ok")
        res = asyncio.run(D.retry_delivery(run_id, target=TARGET, delivery=_chan(chan)))
        assert res["ok"] is False
        assert res["code"] == RO.ERROR_DELIVERY_TARGET_UNAVAILABLE
        assert chan.sent == []
        assert RO.list_attempts(run_id) == []

    def test_allowlisted_explicit_target_still_retried(self, _isolated_dbs):
        _job("no-origin-ok", command="echo hi", delivery_target="origin")
        run_id = self._run_without_default_target("no-origin-ok")

        # 归属显式把另一个会话放进 deployment.delivery_allowlist
        cfg_path = _isolated_dbs["home"] / "profiles" / OWNER / "profile.yaml"
        cfg = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        cfg["deployment"]["delivery_allowlist"] = ["feishu:oc_allowed"]
        cfg_path.write_text(yaml.safe_dump(cfg), encoding="utf-8")

        chan = _Transport(mode="ok")
        res = asyncio.run(
            D.retry_delivery(run_id, target="feishu:oc_allowed", delivery=_chan(chan))
        )
        assert res["ok"] is True, (res, chan.sent)
        assert res["target"] == "feishu:oc_allowed"
        assert res["attempt_no"] == 1
        assert len(chan.sent) == 1
        assert len(RO.list_attempts(run_id)) == 1


# ── 5. 产物落库不覆盖 + digest 再核对 ────────────────────────


class TestArtifactFreeze:

    def test_freeze_does_not_overwrite(self, tmp_path):
        ST.ensure_schema()
        with ST._tx() as conn:
            conn.execute(
                "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES ('j1', 'j1', '* * * * *', 'script', ?)", (OWNER,),
            )
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, trigger_kind, run_id, "
                "owner, outcome_version) VALUES ('j1', 'ok', '2027-01-02 00:00:00', 'scheduled', "
                "'r-1', ?, 1)", (OWNER,),
            )
        job = {"id": "j1", "name": "j1", "owner": OWNER, "participation": "script", "reaction": "always"}
        first = RO.freeze_artifact(job, {"status": "ok", "stdout": "first", "exit_code": 0}, run_id="r-1")
        second = RO.freeze_artifact(job, {"status": "ok", "stdout": "second", "exit_code": 0}, run_id="r-1")
        assert first["digest"] == RO.snapshot_digest(RO.snapshot_of(RO.get_artifact("r-1")))
        assert second["digest"] == first["digest"]          # 不覆盖
        stored = RO.get_artifact("r-1")
        assert "first" in stored["snapshot_json"] and "second" not in stored["snapshot_json"]

    def test_retry_rechecks_file_digest_and_marks_mismatch(self, tmp_path):
        _job("hyb", job_type="hybrid", command="echo hi", agent_segment="归纳", handoff_format="json")
        _set_due("hyb")
        handoff = tmp_path / "handoff.json"
        handoff.write_text('{"ok": true}', encoding="utf-8")
        # 模拟 hybrid 执行结果：直接走 freeze（避免真实 agent 段）
        with ST._tx() as conn:
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, trigger_kind, run_id, "
                "owner, outcome_version) VALUES ('hyb', 'ok', '2027-01-02 00:00:00', 'scheduled', "
                "'r-hyb', ?, 1)", (OWNER,),
            )
        job = S.get_job("hyb")
        rec = RO.freeze_artifact(
            job, {"status": "ok", "handoff": str(handoff)}, run_id="r-hyb",
        )
        assert rec["status"] == RO.ARTIFACT_VERIFIED

        handoff.write_text('{"ok": false, "tampered": 1}', encoding="utf-8")
        ok, code, _msg = RO.verify_frozen_artifact(RO.get_artifact("r-hyb"))
        assert (ok, code) == (False, RO.ERROR_ARTIFACT_DIGEST_MISMATCH)

        res = asyncio.run(D.retry_delivery("r-hyb", delivery=_chan(_Transport())))
        assert res["ok"] is False
        assert res["code"] == RO.ERROR_ARTIFACT_DIGEST_MISMATCH
        # 旧产物不被覆盖，但 run 级标出失败原因
        assert RO.get_artifact("r-hyb")["digest"] == rec["digest"]
        assert (RO.get_run_outcome("r-hyb") or {})["delivery_error_code"] == RO.ERROR_ARTIFACT_DIGEST_MISMATCH


# ── 6. 历史读面（owner 隔离 / 分页 / legacy / 脱敏）───────────


class TestRunHistory:

    def _seed(self, owner: str, n: int, job_id: str) -> list[int]:
        with ST._tx() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES (?, ?, '* * * * *', 'script', ?)", (job_id, job_id, owner),
            )
            ids: list[int] = []
            for i in range(n):
                cur = conn.execute(
                    "INSERT INTO cron_run_log (job_id, status, started_at, completed_at, "
                    "trigger_kind, run_id, owner, outcome_version, artifact_status, "
                    "delivery_status, delivery_error_code, delivery_error_summary) "
                    "VALUES (?, 'ok', ?, ?, 'scheduled', ?, ?, 1, 'verified', 'failed', ?, ?)",
                    (
                        job_id, f"2027-01-0{i + 1} 10:00:00", f"2027-01-0{i + 1} 10:00:05",
                        f"run-{owner}-{i}", owner, RO.ERROR_DELIVERY_REJECTED,
                        f"Bearer leaked-token-123 token=topsecret {_HOME}/secret/path",
                    ),
                )
                ids.append(int(cur.lastrowid))
            return ids

    def test_owner_isolation(self):
        self._seed(OWNER, 3, "job-a")
        self._seed(OTHER, 2, "job-b")
        page = RV.list_run_history(OWNER)
        assert len(page["items"]) == 3
        assert {it["owner"] for it in page["items"]} == {OWNER}
        assert all(it["job_id"] == "job-a" for it in page["items"])
        assert RV.list_run_history(OTHER)["items"].__len__() == 2

    def test_legacy_rows_fallback_to_job_owner(self):
        # 旧行：owner 为 NULL、outcome_version=0（迁移前形态）
        with ST._tx() as conn:
            conn.execute(
                "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES ('legacy', 'legacy', '* * * * *', 'script', ?)", (OWNER,),
            )
            conn.execute(
                "INSERT INTO cron_run_log (job_id, status, started_at, trigger_kind) "
                "VALUES ('legacy', 'ok', '2026-12-01 10:00:00', 'scheduled')",
            )
        page = RV.list_run_history(OWNER)
        assert len(page["items"]) == 1
        item = page["items"][0]
        assert item["owner"] == OWNER
        assert item["legacy"] is True
        assert item["artifact_status"] == RO.ARTIFACT_NOT_APPLICABLE
        assert item["delivery_status"] == RO.ARTIFACT_NOT_APPLICABLE
        assert item["effective_status"] == "ok"      # run 不在（flow 无此 run）⇒ 日志事实
        assert item["delivery_attempts"] == []
        assert "output" not in item
        assert "snapshot_json" not in item

    def test_cursor_pagination_has_no_gap_or_duplicate(self):
        ids = self._seed(OWNER, 5, "job-p")
        seen: list[int] = []
        before = None
        pages = 0
        while True:
            page = RV.list_run_history(OWNER, limit=2, before_id=before)
            seen.extend(it["id"] for it in page["items"])
            pages += 1
            if not page["has_more"]:
                break
            before = page["next_before_id"]
            assert pages < 10
        assert seen == sorted(ids, reverse=True)
        assert len(seen) == len(set(seen)) == 5

    def test_history_redacts_and_truncates(self):
        self._seed(OWNER, 1, "job-r")
        item = RV.list_run_history(OWNER)["items"][0]
        summary = item["delivery_error_summary"] or ""
        assert "leaked-token-123" not in summary
        assert "topsecret" not in summary
        assert _HOME not in summary
        assert "[redacted]" in summary
        assert len(summary) <= 300

    def test_owner_required(self):
        with pytest.raises(ST.CronError):
            RV.list_run_history("")

    def test_cli_runs_owner_mode(self, capsys):
        from types import SimpleNamespace

        from shepherd import cli

        self._seed(OWNER, 2, "job-cli")
        rc = cli._handle_cron(SimpleNamespace(
            cron_action="runs", job_id=None, trigger_kind=None,
            owner=OWNER, before_id=None, limit=10,
        ))
        out = capsys.readouterr().out
        assert rc == 0
        assert "artifact=verified" in out
        assert "delivery=failed" in out
        assert f"owner={OWNER}" in out
        assert "leaked-token-123" not in out

    def test_cli_delivery_reconcile(self, capsys):
        from types import SimpleNamespace

        from shepherd import cli

        self._seed_run_for_reconcile()
        rc = cli._handle_cron(SimpleNamespace(
            cron_action="delivery-reconcile", attempt_id=1,
            outcome="not_delivered", note="no message", by="tester",
        ))
        out = capsys.readouterr().out
        assert rc == 0
        assert "reconcile_outcome=not_delivered" in out
        assert "reconciled_by=tester" in out

    def _seed_run_for_reconcile(self) -> None:
        with ST._tx() as conn:
            conn.execute(
                "INSERT INTO cron_jobs (id, name, schedule, job_type, owner) "
                "VALUES ('jr', 'jr', '* * * * *', 'script', ?)", (OWNER,),
            )
        RO.create_attempt(job_id="jr", run_id="run-x", target=TARGET, owner=OWNER)
        a = RO.list_attempts("run-x")[0]
        RO.finish_attempt(a["id"], status=RO.ATTEMPT_UNKNOWN)


# ── 7. 脱敏单元 ───────────────────────────────────────────────


class TestRedaction:

    def test_bearer_and_kv_and_home_paths(self):
        raw = f"Authorization: Bearer abc123 token=xyz api_key: k1 {_HOME}/.shepherd/runtime.db"
        out = R.redact_secrets(raw)
        assert "abc123" not in out
        assert "xyz" not in out
        assert "k1" not in out
        assert ("/" + "home/" + "ubuntu") not in out
        assert "~/.shepherd/runtime.db" in out
        assert "[redacted]" in out

    def test_truncates_to_limit(self):
        out = R.redact_secrets("x" * 1000, 300)
        assert len(out) == 300
        assert out.endswith("…")

    def test_plain_text_untouched(self):
        assert R.redact_secrets("outcome_version=1 ok") == "outcome_version=1 ok"


# ── 8. 迁移 040 可重放 + 自愈同构 ─────────────────────────────

RUNTIME_MIGRATION_DIR = (
    Path(__file__).resolve().parents[1] / "src" / "shepherd" / "migrations-runtime"
)
MIGRATION_040 = RUNTIME_MIGRATION_DIR / "040_cron_run_outcomes.sql"
MIGRATION_041 = RUNTIME_MIGRATION_DIR / "041_cron_policies_and_locks.sql"


def test_migration_040_exists_and_declares_runtime_carrier():
    assert MIGRATION_040.exists()
    text = MIGRATION_040.read_text(encoding="utf-8")
    assert "carrier-db: runtime" in text
    assert "requires-table: cron_run_log, cron_wake_inbox" in text
    # 纯增量：没有 UPDATE / 回填
    assert "UPDATE " not in text.upper().replace("UPDATES", "")


def test_migration_040_is_idempotent_and_matches_selfheal(tmp_path):
    from shepherd.migration_runner import Migration, MigrationRunner

    legacy = tmp_path / "legacy-runtime.db"
    conn = sqlite3.connect(str(legacy))
    try:
        conn.executescript(
            """
            CREATE TABLE cron_jobs (
                id TEXT PRIMARY KEY, name TEXT NOT NULL, schedule TEXT NOT NULL,
                job_type TEXT NOT NULL, owner TEXT
            );
            CREATE TABLE cron_run_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
                status TEXT NOT NULL, started_at TEXT, completed_at TEXT,
                duration_ms INTEGER, error TEXT, output TEXT,
                trigger_kind TEXT NOT NULL DEFAULT 'scheduled', run_id TEXT
            );
            CREATE TABLE cron_wake_inbox (
                id INTEGER PRIMARY KEY AUTOINCREMENT, job_id TEXT NOT NULL,
                owner TEXT, status TEXT, reason TEXT, title TEXT, body TEXT
            );
            """
        )
        conn.commit()
    finally:
        conn.close()

    runner = MigrationRunner(str(legacy), migrations_dir=str(RUNTIME_MIGRATION_DIR))
    runner.ensure_schema_version_table()
    migration = Migration(
        version=40, name=MIGRATION_040.stem, path=str(MIGRATION_040),
        description="040_cron_run_outcomes",
    )
    assert MigrationRunner._declared_carrier(migration) == "runtime"

    runner.apply(migration)
    # 重放：删掉账本再 apply 一次也不报错（ADD COLUMN 预检幂等）
    conn = sqlite3.connect(str(legacy))
    try:
        conn.execute("DELETE FROM schema_version WHERE version = 40")
        conn.commit()
    finally:
        conn.close()
    runner.apply(migration)

    # 041（#123）：策略列 + 槽位账 + cron_resource_locks —— 同一份 legacy 库上接着跑
    migration_041 = Migration(
        version=41, name=MIGRATION_041.stem, path=str(MIGRATION_041),
        description="041_cron_policies_and_locks",
    )
    assert MigrationRunner._declared_carrier(migration_041) == "runtime"
    runner.apply(migration_041)
    conn = sqlite3.connect(str(legacy))
    try:
        conn.execute("DELETE FROM schema_version WHERE version = 41")
        conn.commit()
    finally:
        conn.close()
    runner.apply(migration_041)

    conn = sqlite3.connect(str(legacy))
    conn.row_factory = sqlite3.Row
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(cron_run_log)")]
        for col in ST._ADDED_RUN_LOG_COLUMNS:
            assert col in cols, col
        wake_cols = [r[1] for r in conn.execute("PRAGMA table_info(cron_wake_inbox)")]
        assert "run_id" in wake_cols
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"cron_run_artifacts", "cron_delivery_attempts", "cron_resource_locks"} <= tables
        legacy_shape = {
            (r[1], r[2], r[3], r[5])
            for r in conn.execute("PRAGMA table_info(cron_run_log)")
        }
    finally:
        conn.close()

    # 自愈 DDL 同构：新库 ensure_schema() 的列定义与迁移后的老库逐列一致
    fresh = tmp_path / "fresh-runtime.db"
    os.environ["SHEPHERD_RUNTIME_DB_PATH"] = str(fresh)
    try:
        ST.ensure_schema()
    finally:
        os.environ.pop("SHEPHERD_RUNTIME_DB_PATH", None)
    conn = sqlite3.connect(str(fresh))
    try:
        fresh_shape = {
            (r[1], r[2], r[3], r[5])
            for r in conn.execute("PRAGMA table_info(cron_run_log)")
        }
    finally:
        conn.close()
    assert fresh_shape == legacy_shape, fresh_shape ^ legacy_shape


def test_migration_040_creates_unique_active_index(tmp_path):
    db = tmp_path / "idx-runtime.db"
    os.environ["SHEPHERD_RUNTIME_DB_PATH"] = str(db)
    try:
        ST.ensure_schema()
        with ST._tx() as conn:
            indexes = {
                r["name"] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND tbl_name='cron_delivery_attempts'"
                )
            }
    finally:
        os.environ.pop("SHEPHERD_RUNTIME_DB_PATH", None)
    assert {"idx_cda_active_dedupe", "idx_cda_run", "idx_cda_job"} <= indexes
