"""批 3 硬验收之二 · 分页：并发写入 100 条时翻页无重复、无遗漏。

为什么这条最难及格：offset 分页在并发插入下必然错位（后面的行往前挤，同一行被
读到两次或整行被跳过）。本文件用**真的并发写**（独立连接、逐条提交）压在
**真的翻页**上，判据分三层：

1. 并发期间的每一次完整扫描：**零重复**（keyset 的硬保证）；
2. 写线程收工后再扫一遍：**100 条一条不少**（无遗漏）；
3. ``offset`` / ``page`` / 篡改游标一律 400（禁止 offset 不是文档口号，是行为）。

另外用真实 socket 起一次服务，证明传输层（``server.py``）把 5 个读接口 +
``/health`` / ``/ready`` 真的挂上了，且**读请求不写 flow.db**（主库文件摘要不变）。
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from typing import Self

import pytest
from _api_world import World

PROJECT = "prj-page"
STORY_COUNT = 100
PAGE_LIMIT = 7


@pytest.fixture()
def world(tmp_path):
    w = World(tmp_path)
    try:
        yield w
    finally:
        w.close()


def _seed(world: World) -> str:
    world.add_project(PROJECT, name="分页项目")
    token = world.mint("uid-pager")
    world.add_member("uid-pager", "maintainer", project_id=PROJECT)
    return token


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


# ── 1. 并发插入时的 keyset 翻页 ─────────────────────────────────────────


def test_concurrent_inserts_paging_has_no_duplicates_and_no_gaps(world: World) -> None:
    token = _seed(world)
    expected = [f"story-{index:03d}" for index in range(STORY_COUNT)]
    inserted: list[str] = []
    failure: list[BaseException] = []

    def writer() -> None:
        conn = world.writer()
        try:
            for index, story_id in enumerate(expected):
                # 每条都换一秒（keyset 的排序键是 updated_at + id，真实写入也是这样递增的）
                stamp = f"2026-11-25 11:{index // 60:02d}:{index % 60:02d}"
                world.add_story(story_id, PROJECT, updated_at=stamp, created_at=stamp, conn=conn)
                inserted.append(story_id)
                time.sleep(0.002)  # 让读端真正插进来（不留 sleep 就不是并发）
        except BaseException as exc:  # noqa: BLE001 - 线程里的异常要被主线程看到
            failure.append(exc)
        finally:
            conn.close()

    worker = threading.Thread(target=writer, name="page-writer", daemon=True)
    worker.start()

    concurrent_scans = 0
    try:
        while worker.is_alive():
            ids = world.walk(f"/v1/projects/{PROJECT}/stories", token=token, limit=PAGE_LIMIT)
            assert len(ids) == len(set(ids)), f"并发扫描出现重复：{len(ids)} 行 / {len(set(ids))} 唯一"
            concurrent_scans += 1
    finally:
        worker.join(timeout=60)

    assert not failure, f"写线程失败：{failure!r}"
    assert len(inserted) == STORY_COUNT
    assert concurrent_scans >= 2, f"没能形成并发（只扫了 {concurrent_scans} 次）"

    # 写线程收工后：一次完整扫描必须一条不少、一条不重
    final = world.walk(f"/v1/projects/{PROJECT}/stories", token=token, limit=PAGE_LIMIT)
    assert len(final) == len(set(final)), "收工后扫描仍有重复"
    assert set(final) == set(expected), (
        f"遗漏 {sorted(set(expected) - set(final))}；多余 {sorted(set(final) - set(expected))}"
    )
    assert len(final) == STORY_COUNT


# ── 2. 每页不超过 limit，且上限 200 收敛 ────────────────────────────────


def test_page_size_never_exceeds_limit(world: World) -> None:
    token = _seed(world)
    for story_id in (f"story-{index:03d}" for index in range(12)):
        world.add_story(story_id, PROJECT, updated_at=f"2026-11-25 12:00:{int(story_id[-3:]):02d}")

    for limit in (1, 5, 7, 11, 200, 1000):
        cursor = None
        pages = 0
        while True:
            url = f"/v1/projects/{PROJECT}/stories?limit={limit}"
            if cursor:
                url += f"&cursor={cursor}"
            response = world.get(url, token=token)
            assert response.status == 200, response.payload
            items = response.payload["items"]
            assert len(items) <= min(limit, 200), f"limit={limit} 返回了 {len(items)} 条"
            pages += 1
            cursor = response.payload.get("next_cursor")
            if not cursor or pages > 50:
                break
        assert pages <= 12


# ── 3. 禁止 offset；游标被篡改/串查询一律 400 ───────────────────────────


def test_offset_and_tampered_cursor_are_rejected(world: World) -> None:
    token = _seed(world)
    for story_id in (f"story-{index:03d}" for index in range(10)):
        world.add_story(story_id, PROJECT, updated_at=f"2026-11-25 13:00:{int(story_id[-3:]):02d}")

    offset = world.get(f"/v1/projects/{PROJECT}/stories?offset=5", token=token)
    assert offset.status == 400, offset.payload
    assert offset.payload["code"] == "offset_not_supported"

    paged = world.get(f"/v1/projects/{PROJECT}/stories?page=2", token=token)
    assert paged.status == 400, paged.payload
    assert paged.payload["code"] == "invalid_argument"

    first = world.get(f"/v1/projects/{PROJECT}/stories?limit=3", token=token)
    cursor = first.payload["next_cursor"]
    assert cursor, "10 条 / 每页 3 条应当有下一页"

    tampered = cursor[:-4] + ("aaaa" if not cursor.endswith("aaaa") else "bbbb")
    bad = world.get(f"/v1/projects/{PROJECT}/stories?limit=3&cursor={tampered}", token=token)
    assert bad.status == 400, bad.payload
    assert bad.payload["code"] == "invalid_cursor"

    # 游标跨查询（换项目）必须被 scope 拒掉，不能拿 A 的位置去翻 B
    world.add_project("prj-other")
    world.add_member("uid-pager", "owner", project_id="prj-other")
    crossed = world.get(f"/v1/projects/prj-other/stories?limit=3&cursor={cursor}", token=token)
    assert crossed.status == 400, crossed.payload
    assert crossed.payload["code"] == "invalid_cursor"
    assert crossed.payload["details"]["reason"] == "scope_mismatch"


# ── 4. 真 socket：5 个读接口真的挂上了，且读不写库 ───────────────────────


class _Server:
    def __init__(self, app) -> None:
        from shepherd.api.server import serve

        self.server = serve(app, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)

    def get(self, path: str, *, token: str | None = None):
        request = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read() or b"{}"), dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}"), dict(exc.headers)


def test_server_serves_all_read_endpoints_without_touching_flow_db(world: World) -> None:
    token = _seed(world)
    world.add_story("story-1", PROJECT, updated_at="2026-11-25 14:00:00")
    world.add_phase("phase-1", "story-1")
    world.add_task("task-1", phase_id="phase-1", story_id="story-1")
    world.add_flow_binding("story-1", "coding-flow")
    world.add_event("story.created", resource_id="story-1", project_id=PROJECT)
    before = _sha256(world.db_path)

    with _Server(world.app) as server:
        health = server.get("/health")
        assert health[0] == 200 and health[1]["status"] == "ok", health
        assert health[1]["service"] == "shepherd-api"

        ready = server.get("/ready")
        assert ready[0] == 200, ready
        assert ready[1]["ready"] is True, ready
        assert ready[1]["readonly"] is True, ready
        assert ready[1]["missing"] == [] and ready[1]["missing_migrations"] == [], ready

        anon = server.get("/v1/projects")
        assert anon[0] == 401, anon

        projects = server.get("/v1/projects", token=token)
        assert projects[0] == 200 and [i["id"] for i in projects[1]["items"]] == [PROJECT], projects

        stories = server.get(f"/v1/projects/{PROJECT}/stories", token=token)
        assert stories[0] == 200 and [i["id"] for i in stories[1]["items"]] == ["story-1"], stories

        detail = server.get("/v1/stories/story-1", token=token)
        assert detail[0] == 200 and detail[1]["tasks"][0]["id"] == "task-1", detail
        assert detail[2].get("ETag", "").startswith('"rev=')

        events = server.get("/v1/stories/story-1/events", token=token)
        assert events[0] == 200 and events[1]["items"][0]["action"] == "story.created", events

        flow = server.get("/v1/stories/story-1/flow", token=token)
        assert flow[0] == 200 and flow[1]["flow"] == "coding-flow", flow

        semantics = server.get("/v1/meta/status-semantics", token=token)
        assert semantics[0] == 200, semantics
        assert semantics[1]["status_passthrough"] is True, semantics
        assert semantics[1]["resources"]["story"]["source"] == "flow_stories.status", semantics

        hidden = server.get("/v1/stories/story-ghost", token=token)
        assert hidden[0] == 404 and hidden[1]["code"] == "story_not_found", hidden

        write_attempt = urllib.request.Request(
            f"http://127.0.0.1:{server.port}/v1/projects",
            method="POST",
            data=b"{}",
        )
        write_attempt.add_header("Authorization", f"Bearer {token}")
        try:
            urllib.request.urlopen(write_attempt, timeout=10)
            raise AssertionError("POST 竟然被接受了")
        except urllib.error.HTTPError as exc:
            assert exc.code == 405, exc.code
            assert json.loads(exc.read())["code"] == "invalid_argument"

    assert _sha256(world.db_path) == before, "只读接口改动了 flow.db 主库文件"
