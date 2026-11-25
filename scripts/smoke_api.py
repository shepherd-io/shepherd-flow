#!/usr/bin/env python3
"""对外 API v1 端到端冒烟 —— 真 socket、真 HTTP、临时 flow.db。

覆盖：openapi.json → claim → 并发/重复领取 → start_run → heartbeat（含旧 fence）
      → deliver → 建验收（两步的第一步）→ 自验收拒绝 → verdict → 不可变 → 幂等查回

用法：
    .venv/bin/python scripts/smoke_api.py

退出码：0 全部通过 / 1 有失败 / 2 服务没起来
"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tests"))

from _api_world import AUDIENCE, World  # noqa: E402

PROJECT = "proj-smoke"
STORY = "story-smoke"
PHASE = "phase-smoke"
TASK = "task-smoke"
#: 指派三态冒烟用的两条独立任务（主 TASK 那时已被领取 ⇒ 拒绝/撤回都会被 409 挡住）
TASK_DECLINE = "task-smoke-decline"
TASK_WITHDRAW = "task-smoke-withdraw"
UID_DEV = "uid-smoke-dev"
UID_REV = "uid-smoke-rev"


def free_port() -> int:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def main() -> int:
    root = tempfile.mkdtemp(prefix="shepherd-api-smoke-")
    world = World(root)
    world.add_project(PROJECT)
    world.add_member(UID_DEV, "developer", project_id=PROJECT)
    world.add_member(UID_REV, "maintainer", project_id=PROJECT)
    world.add_story(STORY, PROJECT, title="smoke story", status="in_progress")
    world.add_phase(PHASE, STORY, title="smoke phase")
    world.add_task(TASK, phase_id=PHASE, story_id=STORY, assignee=UID_DEV)
    world.add_task(TASK_DECLINE, phase_id=PHASE, story_id=STORY, assignee=UID_DEV, sequence=2)
    world.add_task(TASK_WITHDRAW, phase_id=PHASE, story_id=STORY, assignee=UID_DEV, sequence=3)

    tok_dev = world.mint(UID_DEV)
    tok_rev = world.mint(UID_REV)
    # 独立性判定要 owner（每个智能体归属一个人类账号）；mint 会重置 owner，故在之后补
    world.add_account("human-smoke-a", kind="human")
    world.add_account("human-smoke-b", kind="human")
    world.add_account(UID_DEV, owner_uid="human-smoke-a")
    world.add_account(UID_REV, owner_uid="human-smoke-b")

    port = free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "shepherd.api", "--db", world.db_path,
         "--host", "127.0.0.1", "--port", str(port), "--audience", AUDIENCE, "--quiet"],
        cwd=REPO,
        env=dict(os.environ, SHEPHERD_API_AUDIENCE=AUDIENCE),
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    base = f"http://127.0.0.1:{port}"
    ok = True

    def call(method, path, body=None, token=None, headers=None):
        hdrs = {"Content-Type": "application/json"}
        if token:
            hdrs["Authorization"] = f"Bearer {token}"
        if headers:
            hdrs.update(headers)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if raw else {})
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            try:
                return exc.code, json.loads(raw)
            except Exception:
                return exc.code, {}

    def check(label, cond, extra=""):
        nonlocal ok
        print(("  [ok] " if cond else "  [X ] ") + label + (f"  {extra}" if extra else ""))
        ok = ok and bool(cond)

    def wait_ready(timeout=25.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if call("GET", "/health")[0] == 200:
                    return True
            except Exception:
                pass
            if proc.poll() is not None:
                return False
            time.sleep(0.3)
        return False

    try:
        if not wait_ready():
            print("服务没起来：")
            print(proc.stdout.read() if proc.stdout else "")
            return 2
        print("服务已就绪:", base)

        st, doc = call("GET", "/openapi.json")
        check("GET /openapi.json 200 且是 OpenAPI 3.1",
              st == 200 and str(doc.get("openapi", "")).startswith("3.1"),
              f"paths={len(doc.get('paths', {}))}")

        st, claim = call("POST", f"/v1/tasks/{TASK}/claims",
                         {"lease_seconds": 120, "device_label": "smoke"},
                         tok_dev, {"Idempotency-Key": "smoke-claim-1"})
        check("claim 201", st == 201, str(claim)[:110])
        claim_id, fence = claim.get("claim_id"), claim.get("fence")

        st, again = call("POST", f"/v1/tasks/{TASK}/claims", {"lease_seconds": 120},
                         tok_dev, {"Idempotency-Key": "smoke-claim-2"})
        check("二次 claim 409 already_claimed",
              st == 409 and again.get("code") == "already_claimed", str(again)[:90])

        st, run = call("POST", f"/v1/claims/{claim_id}/runs",
                       {"fence": fence, "branch": f"task/{TASK}/r-smoke"},
                       tok_dev, {"Idempotency-Key": "smoke-run-1"})
        check("start_run 201", st == 201, str(run)[:110])
        run_id = run.get("run_id")

        st, beat = call("POST", f"/v1/runs/{run_id}/heartbeat", {"fence": fence}, tok_dev)
        check("heartbeat 200 且带回服务端时间",
              st == 200 and beat.get("server_time_ms"), str(beat)[:110])

        st, stale = call("POST", f"/v1/runs/{run_id}/heartbeat", {"fence": fence + 99}, tok_dev)
        check("旧 fence 心跳 409", st == 409, str(stale)[:80])

        st, dlv = call("POST", f"/v1/tasks/{TASK}/deliveries",
                       {"fence": fence,
                        "artifacts": [{"kind": "git_commit", "uri": "0" * 40, "sha256": "a" * 64}]},
                       tok_dev, {"Idempotency-Key": "smoke-dlv-1"})
        check("deliver 201", st == 201, str(dlv)[:110])
        dlv_id = dlv.get("delivery_id")

        st, acc = call("POST", f"/v1/deliveries/{dlv_id}/acceptances",
                       {"assignee_uid": UID_REV, "criteria_version": "v1"},
                       tok_rev, {"Idempotency-Key": "smoke-acc-1"})
        check("建验收 201 且 verdict 为空（两步的第一步）",
              st == 201 and not acc.get("verdict"), str(acc)[:110])
        acc_id = acc.get("acceptance_id")

        st, self_acc = call("POST", f"/v1/deliveries/{dlv_id}/acceptances",
                            {"assignee_uid": UID_DEV, "criteria_version": "v1"},
                            tok_rev, {"Idempotency-Key": "smoke-acc-self"})
        check("自验收 403 self_acceptance_denied", st == 403, str(self_acc)[:90])

        st, verdict = call("POST", f"/v1/acceptances/{acc_id}/verdict",
                           {"verdict": "pass", "note": "smoke"}, tok_rev,
                           {"Idempotency-Key": "smoke-ver-1"})
        check("verdict 200", st == 200, str(verdict)[:90])

        st, twice = call("POST", f"/v1/acceptances/{acc_id}/verdict",
                         {"verdict": "reject"}, tok_rev, {"Idempotency-Key": "smoke-ver-2"})
        check("二次 verdict 409（不可变）", st == 409, str(twice)[:90])

        st, op = call("GET", "/v1/operations/smoke-claim-1", token=tok_dev)
        check("幂等查回首次结果", st == 200 and op.get("status_code") == 201, str(op)[:90])

        st, foreign = call("GET", "/v1/operations/smoke-claim-1", token=tok_rev)
        check("别人的 key 查不到（404，不泄露存在性）", st == 404, str(foreign)[:90])

        # ── 指派三态：拒绝（decline）/ 撤回（reassign to_uid=""）────────────
        st, dec = call("POST", f"/v1/tasks/{TASK_DECLINE}/decline",
                       {"reason": "smoke decline"}, tok_dev,
                       {"Idempotency-Key": "smoke-decline-1"})
        check("decline 200 且 assignee 清空",
              st == 200 and dec.get("assignee") == "", str(dec)[:110])

        st, dec_again = call("POST", f"/v1/tasks/{TASK_DECLINE}/decline",
                             {"reason": "again"}, tok_dev,
                             {"Idempotency-Key": "smoke-decline-2"})
        check("已经无主后再拒 403 not_task_assignee",
              st == 403 and dec_again.get("code") == "not_task_assignee", str(dec_again)[:110])

        st, reclaimed = call("POST", f"/v1/tasks/{TASK_DECLINE}/claims",
                             {"lease_seconds": 120}, tok_rev,
                             {"Idempotency-Key": "smoke-decline-claim"})
        check("拒绝后他人可 claim 201", st == 201, str(reclaimed)[:110])

        st, withdrawn = call("POST", f"/v1/tasks/{TASK_WITHDRAW}/reassign",
                             {"to_uid": "", "reason": "smoke withdraw"}, tok_rev,
                             {"Idempotency-Key": "smoke-withdraw-1"})
        check("reassign 空串 200（撤回成无主）", st == 200, str(withdrawn)[:110])

        st, declined_after = call("POST", f"/v1/tasks/{TASK_WITHDRAW}/decline",
                                  {"reason": "nobody"}, tok_dev,
                                  {"Idempotency-Key": "smoke-withdraw-decline"})
        check("撤回后（无主）再拒 403 not_task_assignee",
              st == 403 and declined_after.get("code") == "not_task_assignee",
              str(declined_after)[:110])

        st, _ = call("GET", f"/v1/stories/{STORY}", token=tok_dev)
        check("读侧仍正常", st == 200)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
        world.close()
        shutil.rmtree(root, ignore_errors=True)

    print()
    print("=== 端到端:", "全部通过 ✅" if ok else "有失败 ❌", "===")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
