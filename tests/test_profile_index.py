"""派生索引（``memory.db::profile_registry``）+ ``profile registry rebuild``（#102 M2）.

钉住这些契约（设计 ``docs/design/profile-registry.md`` §4 / §十）：

1. ``derive`` 是**纯函数**：三类目录（身份 / 设备目录 / 空目录）、缺省不猜（不合并
   ``defaults.yaml`` / ``shared.yaml``）、坏 YAML 进 ``unreadable``、``profile.id`` 不作数。
2. ``read_index`` **不建库、不补表**：无库 / 无表 ⇒ ``{}``；库坏 ⇒ ``None``。
3. ``--dry-run``（缺省）**零写入**：不建库、不建备份、不写一字节；``unreadable`` ⇒ exit 2。
4. ``--apply``：``insert / update / delete / capability_purge`` 计数；随后索引 == ``derive``
   的逐字段投影；**幂等**（再跑 0 变化、``updated_at`` 不刷新）。
5. **归档先于落盘**：归档里能看到原索引**全部**行（含将被删的 orphan）与将被清理的
   ``capability_matrix`` 行；归档写不了 ⇒ 不落盘。
6. **FK 顺序**：先清 ``capability_matrix`` 的子行，再删 ``profile_registry`` 的父行。
7. 失败不落盘：``unreadable`` / 无表 / 拿不到写锁 ⇒ exit 2，索引逐字节不变。
8. 命令面：``registry sync`` 与 ``list --status`` 都不再存在（argparse 未知参数 ⇒ exit 2）；
   ``profile create`` 只写 ``profile.yaml``（不再落 ``registry.db``），下一步提示补
   ``profile registry rebuild --apply``。
9. 退役旧文件的提示（设计 §7.4）：``--apply`` 发现 ``registry.db`` / 边车 /
   ``data/registry.db`` 还在时打一条提示（行数 → 归档快照、``rm -f`` 命令），**只指路不删**
   （工具不代劳）；都不在 ⇒ 不打；0 变化的 ``--apply`` 也照样提示（不写新快照）。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from shepherd import cli as cli_mod
from shepherd import profile_index as index
from shepherd.profile_cli import profile as profile_cmd

REPO_ROOT = Path(__file__).resolve().parents[1]

# ── 夹具 · Fixtures ──────────────────────────────────────────────────

#: 006（12 列）+ 013（``capability_domains``）+ ``capability_matrix``（013 的 FK 子表）.
#: 只建这两张表：``rebuild`` 不碰别的表，也不该依赖别的表。
INDEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_registry (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    icon        TEXT DEFAULT '🐑',
    description TEXT DEFAULT '',
    status      TEXT NOT NULL DEFAULT 'draft',
    inherits    TEXT DEFAULT 'default',
    model       TEXT NOT NULL,
    gateway_mode TEXT DEFAULT 'shared',
    created_at  TEXT DEFAULT (datetime('now', 'localtime')),
    updated_at  TEXT DEFAULT (datetime('now', 'localtime')),
    config_hash TEXT,
    soul_hash   TEXT,
    capability_domains TEXT
);
CREATE TABLE IF NOT EXISTS capability_matrix (
    domain      TEXT NOT NULL,
    profile_id  TEXT NOT NULL REFERENCES profile_registry(id),
    confidence  REAL DEFAULT 0.5,
    source      TEXT NOT NULL DEFAULT 'manual',
    PRIMARY KEY (domain, profile_id)
);
"""

ALPHA = {
    "profile": {
        "id": "alpha",
        "name": "阿尔法",
        "icon": "🐺",
        "description": "测试身份",
        "inherits": "default",
    },
    "model": {"default": "test-model", "provider": "deepseek"},
    "deployment": {"gateway_mode": "standalone"},
    "capabilities": {"capability_domains": ["code_review", "design"]},
}

#: 只有 name / model —— 其余字段缺省（投影必须是空串 / NULL，不是猜出来的值）
BETA = {
    "profile": {"name": "贝塔"},
    "model": {"default": "other-model"},
}

BROKEN_YAML = "profile:\n  name: [未闭合\n"

DEVICE_ONLY = "dev-only"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _dump(path: Path, data: dict) -> None:
    _write(path, yaml.safe_dump(data, allow_unicode=True, sort_keys=False))


def _memory_db(base: Path) -> Path:
    """索引库路径（``<base>/data/memory.db``）."""
    return base / "data" / "memory.db"


def _init_index(base: Path, *, schema: str | None = INDEX_SCHEMA) -> Path:
    db = _memory_db(base)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        if schema:
            conn.executescript(schema)
        conn.commit()
    finally:
        conn.close()
    return db


DEFAULT_ROW = {
    "name": "",
    "icon": "",
    "description": "",
    "status": "draft",
    "inherits": "default",
    "model": "",
    "gateway_mode": "shared",
    "capability_domains": None,
    "created_at": "2026-01-01 00:00:00",
    "updated_at": "2026-01-01 00:00:00",
    "config_hash": None,
    "soul_hash": None,
}


def _seed_index(base: Path, rows: list[dict]) -> None:
    conn = sqlite3.connect(_memory_db(base))
    try:
        for row in rows:
            payload = {**DEFAULT_ROW, **row}
            columns = ", ".join(payload)
            marks = ", ".join("?" * len(payload))
            conn.execute(
                f"INSERT OR REPLACE INTO profile_registry ({columns}) VALUES ({marks})",
                tuple(payload.values()),
            )
        conn.commit()
    finally:
        conn.close()


def _seed_capability(base: Path, rows: list[tuple[str, str]]) -> None:
    conn = sqlite3.connect(_memory_db(base))
    try:
        conn.executemany(
            "INSERT OR REPLACE INTO capability_matrix (domain, profile_id) VALUES (?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def _index_rows(base: Path) -> dict[str, dict]:
    conn = sqlite3.connect(_memory_db(base))
    try:
        conn.row_factory = sqlite3.Row
        return {
            str(row["id"]): dict(row)
            for row in conn.execute("SELECT * FROM profile_registry").fetchall()
        }
    finally:
        conn.close()


def _capability_rows(base: Path) -> list[tuple[str, str]]:
    conn = sqlite3.connect(_memory_db(base))
    try:
        return [
            (str(row[0]), str(row[1]))
            for row in conn.execute(
                "SELECT domain, profile_id FROM capability_matrix ORDER BY profile_id, domain"
            ).fetchall()
        ]
    finally:
        conn.close()


@pytest.fixture()
def home(tmp_path) -> Path:
    """两个身份（alpha 有陈旧行 / beta 未登记）+ 一条 orphan + 2 行孤儿矩阵."""
    base = tmp_path / "data-home"
    _dump(base / "profiles" / "alpha" / "profile.yaml", ALPHA)
    _dump(base / "profiles" / "beta" / "profile.yaml", BETA)
    _write(base / "profiles" / DEVICE_ONLY / "device_id", "dev-1\n")
    (base / "profiles" / "empty-dir").mkdir(parents=True)
    _init_index(base)
    _seed_index(
        base,
        [
            # 两边都有但内容列不全等 ⇒ drifted（alpha 的 model 在索引里是旧值）
            {"id": "alpha", "name": "旧名", "model": "old-model", "status": "draft"},
            # 索引有、文件没有 ⇒ orphan
            {"id": "ghost", "name": "幽灵", "model": "ghost-model", "status": "draft"},
        ],
    )
    _seed_capability(base, [("design", "alpha"), ("legacy", "ghost"), ("x", "ghost")])
    return base


def _ns(base: Path, **kwargs) -> argparse.Namespace:
    payload = {
        "command": "profile",
        "profile_action": "registry",
        "registry_action": "rebuild",
        "dry_run": False,
        "apply": False,
        "base_dir": str(base),
    }
    payload.update(kwargs)
    return argparse.Namespace(**payload)


def _run(base: Path, capsys, **kwargs) -> tuple[int, str, str]:
    rc = profile_cmd.handle_command(_ns(base, **kwargs))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _snapshot(base: Path) -> tuple[bytes, float]:
    """索引库的字节指纹（证明「一个字节都没写」）."""
    db = _memory_db(base)
    return db.read_bytes(), db.stat().st_mtime_ns


# ── 1. derive：纯函数 ────────────────────────────────────────────────


def test_derive_projects_identities_only_and_sorts_by_id(home):
    result = index.derive(home / "profiles")

    assert [row.id for row in result.rows] == ["alpha", "beta"]
    assert result.identities == ["alpha", "beta"]
    assert result.unreadable == []
    # 设备目录与空目录都不是身份
    assert DEVICE_ONLY not in result.identities
    assert "empty-dir" not in result.identities


def test_derive_row_columns_follow_the_mapping(home):
    rows = {row.id: row for row in index.derive(home / "profiles").rows}

    alpha = rows["alpha"]
    assert alpha.name == "阿尔法"
    assert alpha.icon == "🐺"
    assert alpha.description == "测试身份"
    assert alpha.inherits == "default"
    assert alpha.model == "test-model"
    assert alpha.gateway_mode == "standalone"
    assert alpha.status == index.ACTIVE_STATUS == "active"
    assert json.loads(alpha.capability_domains) == ["code_review", "design"]
    # 不伪造时间 / 不计算 hash
    assert alpha.created_at == ""
    assert alpha.updated_at == ""
    assert alpha.config_hash is None and alpha.soul_hash is None


def test_derive_defaults_are_empty_not_guessed(home):
    beta = {row.id: row for row in index.derive(home / "profiles").rows}["beta"]

    assert beta.name == "贝塔"
    assert beta.icon == ""
    assert beta.description == ""
    assert beta.inherits == ""
    assert beta.model == "other-model"
    assert beta.gateway_mode == ""
    assert beta.capability_domains is None  # 没声明 = NULL，不是「全部能力」


def test_derive_does_not_merge_defaults_or_shared(tmp_path):
    """``derive`` 回答「这一份文件声明了什么」—— 不读 defaults / shared 覆写。"""
    base = tmp_path
    _dump(base / "profiles" / "alpha" / "profile.yaml", {"model": {"default": "m"}})
    _write(base / "defaults.yaml", "profile:\n  name: 继承来的名字\n  icon: 🐮\n")
    _write(base / "shared.yaml", "profile:\n  name: 共享层名字\n")

    row = index.derive(base / "profiles").rows[0]

    assert row.name == ""
    assert row.icon == ""


def test_derive_ignores_profile_id_key_and_uses_directory_name(tmp_path):
    base = tmp_path
    _dump(
        base / "profiles" / "real-dir" / "profile.yaml",
        {"profile": {"id": "another-id", "name": "目录名为准"}, "model": {"default": "m"}},
    )

    rows = index.derive(base / "profiles").rows

    assert [row.id for row in rows] == ["real-dir"]
    assert rows[0].name == "目录名为准"


def test_derive_capability_domains_malformed_is_null(tmp_path):
    base = tmp_path
    _dump(
        base / "profiles" / "not-a-list" / "profile.yaml",
        {"profile": {"name": "a"}, "capabilities": {"capability_domains": "code_review"}},
    )
    _dump(
        base / "profiles" / "has-non-str" / "profile.yaml",
        {"profile": {"name": "b"}, "capabilities": {"capability_domains": ["ok", 3]}},
    )
    _dump(
        base / "profiles" / "empty-list" / "profile.yaml",
        {"profile": {"name": "c"}, "capabilities": {"capability_domains": []}},
    )

    rows = {row.id: row for row in index.derive(base / "profiles").rows}

    assert rows["not-a-list"].capability_domains is None
    assert rows["has-non-str"].capability_domains is None
    assert rows["empty-list"].capability_domains is None


def test_derive_bad_yaml_lands_in_unreadable(tmp_path):
    base = tmp_path
    _dump(base / "profiles" / "good" / "profile.yaml", {"profile": {"name": "好"}})
    _write(base / "profiles" / "broken" / "profile.yaml", BROKEN_YAML)
    _write(base / "profiles" / "not-a-mapping" / "profile.yaml", "- just\n- a list\n")

    result = index.derive(base / "profiles")

    assert [row.id for row in result.rows] == ["good"]
    assert [pid for pid, _ in result.unreadable] == ["broken", "not-a-mapping"]
    assert all(reason for _, reason in result.unreadable)
    # unreadable 的目录仍是身份（有 profile.yaml）
    assert set(result.identities) == {"good", "broken", "not-a-mapping"}


def test_derive_missing_profiles_dir_is_empty(tmp_path):
    result = index.derive(tmp_path / "no-such-profiles")

    assert result.rows == []
    assert result.identities == []
    assert result.unreadable == []


# ── 2. read_index：只读快照 ──────────────────────────────────────────


def test_read_index_missing_db_is_empty_and_creates_nothing(tmp_path):
    rows = index.read_index(str(tmp_path))

    assert rows == {}
    assert not _memory_db(tmp_path).exists(), "只读面不得建库"


def test_read_index_table_missing_is_empty(tmp_path):
    _init_index(tmp_path, schema="CREATE TABLE unrelated (x INTEGER);")

    assert index.read_index(str(tmp_path)) == {}


def test_read_index_corrupt_db_is_none(tmp_path):
    db = _init_index(tmp_path, schema=None)
    db.write_bytes(b"this is not a sqlite database")

    assert index.read_index(str(tmp_path)) is None


def test_read_index_reads_rows_from_memory_db(home):
    rows = index.read_index(str(home))

    assert set(rows) == {"alpha", "ghost"}
    assert rows["ghost"]["name"] == "幽灵"


# ── 3. staleness：第三类 drifted ─────────────────────────────────────


def test_staleness_reports_orphans_unmanaged_and_drifted(home):
    report = index.staleness(str(home))

    assert report.readable is True
    assert report.orphans == ["ghost"]
    assert report.unmanaged == ["beta"]
    assert report.drifted == ["alpha"]


def test_staleness_unreadable_index_is_not_readable(tmp_path):
    _dump(tmp_path / "profiles" / "alpha" / "profile.yaml", ALPHA)
    db = _init_index(tmp_path, schema=None)
    db.write_bytes(b"not a database")

    report = index.staleness(str(tmp_path))

    assert report.readable is False
    assert report.orphans == [] and report.unmanaged == [] and report.drifted == []


# ── 4. --dry-run（缺省）：零写入 ─────────────────────────────────────


def test_dry_run_is_default_and_writes_nothing(home, capsys):
    before = _snapshot(home)
    backups = home / "data" / "backups"

    rc, out, err = _run(home, capsys)

    assert rc == 0, err
    assert "insert=1 update=1 delete=1 capability_purge=2 unreadable=0" in out
    assert "id=beta" in out and "ghost" in out
    assert err == ""
    assert _snapshot(home) == before, "dry-run 不得写一个字节"
    assert not backups.exists(), "dry-run 不得建归档目录"


def test_dry_run_without_memory_db_exits_two_and_creates_nothing(home, capsys):
    _memory_db(home).unlink()

    rc, _out, err = _run(home, capsys, dry_run=True)

    assert rc == 2
    assert "未初始化" in err
    assert not _memory_db(home).exists(), "rebuild 不建库"


def test_dry_run_without_index_table_exits_two_and_creates_no_table(home, capsys):
    _memory_db(home).unlink()
    _init_index(home, schema="CREATE TABLE unrelated (x INTEGER);")

    rc, _out, err = _run(home, capsys, dry_run=True)

    assert rc == 2
    assert "profile_registry" in err
    conn = sqlite3.connect(_memory_db(home))
    try:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
    finally:
        conn.close()
    assert "profile_registry" not in tables, "rebuild 不兼职迁移（不建表）"


def test_dry_run_reports_unreadable_and_exits_two(home, capsys):
    _write(home / "profiles" / "broken" / "profile.yaml", BROKEN_YAML)
    before = _snapshot(home)

    rc, out, err = _run(home, capsys, dry_run=True)

    assert rc == 2
    assert "unreadable=1" in out
    assert "broken" in out
    assert "读不了" in err
    assert _snapshot(home) == before


# ── 5. --apply：计数 / 投影 / 幂等 ───────────────────────────────────


def test_apply_inserts_updates_deletes_and_purges_capability_rows(home, capsys):
    rc, out, err = _run(home, capsys, apply=True)

    assert rc == 0, err
    assert "inserted=1 updated=1 deleted=1 capability_purged=2" in out
    assert set(_index_rows(home)) == {"alpha", "beta"}
    # 只剩 alpha 的矩阵行（指向孤儿 ghost 的两行被清掉）
    assert _capability_rows(home) == [("design", "alpha")]


def test_apply_projects_files_field_by_field(home, capsys):
    _run(home, capsys, apply=True)

    rows = _index_rows(home)
    alpha = rows["alpha"]
    assert alpha["name"] == "阿尔法"
    assert alpha["icon"] == "🐺"
    assert alpha["description"] == "测试身份"
    assert alpha["status"] == "active"
    assert alpha["inherits"] == "default"
    assert alpha["model"] == "test-model"
    assert alpha["gateway_mode"] == "standalone"
    assert json.loads(alpha["capability_domains"]) == ["code_review", "design"]
    # updated_at = 写入时刻（本地时间口径），created_at 留空、hash 不算
    assert len(alpha["updated_at"]) == len("2026-01-01 00:00:00")
    assert alpha["created_at"] == ""
    assert alpha["config_hash"] is None and alpha["soul_hash"] is None

    beta = rows["beta"]
    assert beta["name"] == "贝塔"
    assert beta["icon"] == ""
    assert beta["description"] == ""
    assert beta["model"] == "other-model"
    assert beta["gateway_mode"] == ""
    assert beta["capability_domains"] is None
    assert beta["status"] == "active"


def test_apply_makes_index_equal_to_derive(home, capsys):
    _run(home, capsys, apply=True)

    derived = index.derive(home / "profiles")
    records = index.read_index(str(home))
    for row in derived.rows:
        assert index.same_content(row, records[row.id]), row.id
    report = index.staleness(str(home))
    assert (report.orphans, report.unmanaged, report.drifted) == ([], [], [])


def test_apply_is_idempotent_and_does_not_refresh_updated_at(home, capsys):
    _run(home, capsys, apply=True)
    first = _index_rows(home)

    rc, out, _err = _run(home, capsys, apply=True)

    assert rc == 0
    assert "inserted=0 updated=0 deleted=0 capability_purged=0" in out
    assert "不写归档" in out
    assert len(_archive_files(home)) == 1, "无变化的 --apply 不写新快照"
    second = _index_rows(home)
    assert {rid: row["updated_at"] for rid, row in second.items()} == {
        rid: row["updated_at"] for rid, row in first.items()
    }
    assert second == first


def test_apply_with_empty_files_set_clears_index(home, capsys):
    """文件一个身份都没有 ⇒ 索引整表清空（删父行时用 ``NOT IN ()`` 会语法错）。"""
    for pid in ("alpha", "beta"):
        (home / "profiles" / pid / "profile.yaml").unlink()

    rc, out, err = _run(home, capsys, apply=True)

    assert rc == 0, err
    assert "inserted=0 updated=0 deleted=2 capability_purged=3" in out
    assert _index_rows(home) == {}
    assert _capability_rows(home) == []


def test_capability_matrix_rows_purged_before_parent_rows(home, capsys):
    """先删 ``capability_matrix`` 再删父行 —— FK 开着，顺序错了会 IntegrityError."""
    # 自证：父行还在时删子表引用方 → FK 约束真的会咬人（不是「FK 没开所以看着没事」）
    conn = sqlite3.connect(_memory_db(home))
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM profile_registry WHERE id = 'ghost'")
        conn.rollback()
    finally:
        conn.close()

    rc, _out, err = _run(home, capsys, apply=True)

    assert rc == 0, err
    assert set(_index_rows(home)) == {"alpha", "beta"}


def test_apply_works_on_real_migrated_memory_db(tmp_path, capsys):
    """真迁移建出来的 ``memory.db``（006 + 013 原样）也能落盘。"""
    from shepherd.migration_runner import bootstrap_memory_db

    base = tmp_path / "migrated"
    _dump(base / "profiles" / "alpha" / "profile.yaml", ALPHA)
    bootstrap_memory_db(str(_memory_db(base)))

    rc, out, err = _run(base, capsys, apply=True)

    assert rc == 0, err
    assert "inserted=1 updated=0 deleted=0 capability_purged=0" in out
    assert set(_index_rows(base)) == {"alpha"}
    capsys.readouterr()


# ── 6. 归档快照 ──────────────────────────────────────────────────────


def _archive_files(home: Path) -> list[Path]:
    directory = home / "data" / "backups"
    return sorted(directory.glob("profile-registry-*.json")) if directory.is_dir() else []


def test_apply_writes_archive_with_full_old_state(home, capsys):
    rc, out, _err = _run(home, capsys, apply=True)

    assert rc == 0
    archives = _archive_files(home)
    assert len(archives) == 1
    assert str(archives[0]) in out
    payload = json.loads(archives[0].read_text(encoding="utf-8"))

    assert payload["schema"] == 1
    assert payload["generated_at"]
    assert payload["shepherd_home"] == str(home)
    assert payload["pending"] == {
        "insert": ["beta"],
        "update": ["alpha"],
        "delete": ["ghost"],
        "drifted": ["alpha"],
    }
    # 原索引**全部**行原样（含将被删的 orphan ghost 与它的旧值）
    old_rows = {row["id"]: row for row in payload["sources"]["memory_db_profile_registry"]}
    assert set(old_rows) == {"alpha", "ghost"}
    assert old_rows["alpha"]["model"] == "old-model"
    assert old_rows["ghost"]["name"] == "幽灵"
    # 旧 registry.db 不存在 ⇒ present: false 如实写
    assert payload["sources"]["legacy_registry_db"] == {"present": False, "rows": []}
    # 将被清理的矩阵行原样 + total
    assert payload["capability_matrix"]["total"] == 3
    assert sorted(
        (row["domain"], row["profile_id"]) for row in payload["capability_matrix"]["purge"]
    ) == [("legacy", "ghost"), ("x", "ghost")]


def test_archive_records_legacy_registry_rows_when_present(home, capsys):
    legacy = sqlite3.connect(home / "registry.db")
    try:
        legacy.execute("CREATE TABLE profile_registry (id TEXT PRIMARY KEY, name TEXT, model TEXT)")
        legacy.execute(
            "INSERT INTO profile_registry (id, name, model) VALUES ('chuyang', '初阳', 'm')"
        )
        legacy.commit()
    finally:
        legacy.close()

    _run(home, capsys, apply=True)

    payload = json.loads(_archive_files(home)[0].read_text(encoding="utf-8"))
    legacy_payload = payload["sources"]["legacy_registry_db"]
    assert legacy_payload["present"] is True
    assert legacy_payload["rows"] == [{"id": "chuyang", "name": "初阳", "model": "m"}]
    # 归档只是抄一份，不删旧文件（显式步骤）
    assert (home / "registry.db").exists()


def test_archive_file_and_dir_permissions(home, capsys):
    _run(home, capsys, apply=True)

    archive = _archive_files(home)[0]
    directory = archive.parent
    assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert stat.S_IMODE(archive.stat().st_mode) == 0o600


def test_archive_failure_prevents_any_write(home, capsys):
    """归档写不了 ⇒ 不落盘（「要么等于文件，要么保持原样」）."""
    (home / "data" / "backups").write_text("not a directory", encoding="utf-8")
    before = _snapshot(home)

    rc, _out, err = _run(home, capsys, apply=True)

    assert rc == 2
    assert "归档" in err
    assert _snapshot(home) == before
    assert set(_index_rows(home)) == {"alpha", "ghost"}


def test_archive_existing_snapshot_is_not_overwritten(home, capsys, monkeypatch):
    monkeypatch.setattr(index, "_utc_stamp", lambda: "20260101T000000Z")
    _run(home, capsys, apply=True)
    archive = _archive_files(home)[0]
    original = archive.read_text(encoding="utf-8")
    # 改一下索引，让第二次重建有计划（否则第二次是空计划、仍会尝试写同名快照）
    _seed_index(home, [{"id": "ghost", "name": "幽灵", "model": "ghost-model"}])

    rc, _out, err = _run(home, capsys, apply=True)

    assert rc == 2
    assert "归档" in err
    assert archive.read_text(encoding="utf-8") == original


# ── 7. 失败不落盘 ────────────────────────────────────────────────────


def test_unreadable_yaml_blocks_apply(home, capsys):
    _write(home / "profiles" / "broken" / "profile.yaml", BROKEN_YAML)
    before = _snapshot(home)

    rc, _out, err = _run(home, capsys, apply=True)

    assert rc == 2
    assert "读不了" in err
    assert _snapshot(home) == before
    assert not _archive_files(home)


def test_missing_memory_db_blocks_apply_and_does_not_create_db(home, capsys):
    _memory_db(home).unlink()

    rc, _out, err = _run(home, capsys, apply=True)

    assert rc == 2
    assert "未初始化" in err
    assert not _memory_db(home).exists()
    assert not _archive_files(home)


def test_lock_conflict_exits_two_and_leaves_index_untouched(home, capsys, monkeypatch):
    monkeypatch.setattr(index, "WRITE_TIMEOUT_SECONDS", 0.05)
    holder = sqlite3.connect(_memory_db(home))
    holder.isolation_level = None
    try:
        holder.execute("BEGIN IMMEDIATE")
        before = _snapshot(home)[0]
        rc, _out, err = _run(home, capsys, apply=True)
        holder.execute("ROLLBACK")
    finally:
        holder.close()

    assert rc == 2
    assert "占用" in err
    assert _memory_db(home).read_bytes() == before
    assert set(_index_rows(home)) == {"alpha", "ghost"}


# ── 8. 命令面 ────────────────────────────────────────────────────────


def test_registry_sync_is_gone_and_rebuild_parses(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["shepherd", "profile", "registry", "sync"])
    with pytest.raises(SystemExit) as excinfo:
        cli_mod._parse_args()
    assert excinfo.value.code == 2

    monkeypatch.setattr(sys, "argv", ["shepherd", "profile", "registry", "rebuild", "--apply"])
    args = cli_mod._parse_args()
    assert args.registry_action == "rebuild"
    assert args.apply is True

    monkeypatch.setattr(sys, "argv", ["shepherd", "profile", "registry", "rebuild"])
    args = cli_mod._parse_args()
    assert args.apply is False  # 缺省 = --dry-run


def test_list_status_flag_is_gone(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["shepherd", "profile", "list", "--status", "active"])
    with pytest.raises(SystemExit) as excinfo:
        cli_mod._parse_args()
    assert excinfo.value.code == 2


def test_dry_run_and_apply_are_mutually_exclusive(monkeypatch):
    monkeypatch.setattr(
        sys, "argv",
        ["shepherd", "profile", "registry", "rebuild", "--dry-run", "--apply"],
    )
    with pytest.raises(SystemExit) as excinfo:
        cli_mod._parse_args()
    assert excinfo.value.code == 2


def test_profile_create_writes_no_registry_db(tmp_path):
    """``profile create`` 只写 ``profile.yaml`` —— 不再落 ``registry.db``（索引由 rebuild 负责）."""
    base = tmp_path / "create-home"
    base.mkdir()
    env = {
        **os.environ,
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "SHEPHERD_HOME": str(base),
        "SHEPHERD_API_KEY": "",
    }
    proc = subprocess.run(
        [
            sys.executable, "-m", "shepherd.cli", "profile", "create", "demo",
            "--name", "Demo", "--model", "test-model", "--base-dir", str(base),
        ],
        capture_output=True, text=True, check=False, cwd=str(REPO_ROOT), env=env, timeout=120,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert (base / "profiles" / "demo" / "profile.yaml").is_file()
    assert not (base / "registry.db").exists(), "create 不得再写 registry.db"
    assert not _memory_db(base).exists(), "create 不得写派生索引（唯一写手是 rebuild）"
    assert "shepherd profile registry rebuild --apply" in proc.stdout, (
        "create 的成功输出必须指路 rebuild（索引不再由 create 写）"
    )


# ── 9. 退役旧文件的提示（设计 §7.4）────────────────────────────────────


def _make_legacy_db(base: Path, rows: int = 1) -> Path:
    """造一份旧的 ``registry.db``（``profile create`` 当年写的那份形状）."""
    legacy = base / "registry.db"
    conn = sqlite3.connect(legacy)
    try:
        conn.execute(
            "CREATE TABLE profile_registry (id TEXT PRIMARY KEY, name TEXT, model TEXT)"
        )
        for i in range(rows):
            conn.execute(
                "INSERT INTO profile_registry (id, name, model) VALUES (?, ?, ?)",
                (f"old-{i}", f"旧-{i}", "m"),
            )
        conn.commit()
    finally:
        conn.close()
    return legacy


def test_apply_prints_retired_hint_with_rows_archive_and_rm_line(home, capsys):
    """旧 ``registry.db`` 还在 ⇒ 打提示（行数 → 刚写的归档快照、待确认的 rm），**不删**."""
    legacy = _make_legacy_db(home, rows=2)

    rc, out, err = _run(home, capsys, apply=True)

    assert rc == 0, err
    assert "! 已退役的旧文件仍在（无代码读取）：" in out
    assert "$SHEPHERD_HOME/registry.db（2 行）→ 归档快照：" in out
    assert str(_archive_files(home)[0]) in out
    assert "确认后删除：rm -f " in out
    assert f"{home}/registry.db " in out
    assert f"{home}/data/registry.db" in out
    assert legacy.exists(), "提示只指路，旧文件由人显式删（工具不代劳）"


def test_retired_hint_lists_sidecars_and_legacy_data_copy(home, capsys):
    _make_legacy_db(home)
    (home / "registry.db-wal").write_bytes(b"x" * 8)
    (home / "data" / "registry.db").write_bytes(b"")

    rc, out, _err = _run(home, capsys, apply=True)

    assert rc == 0
    assert "$SHEPHERD_HOME/registry.db-wal（8 字节）" in out
    assert "$SHEPHERD_HOME/data/registry.db（0 字节）" in out


def test_apply_without_legacy_files_prints_no_retired_hint(home, capsys):
    rc, out, _err = _run(home, capsys, apply=True)

    assert rc == 0
    assert "已退役的旧文件" not in out


def test_apply_hint_survives_a_no_change_rerun(home, capsys):
    """0 变化的 ``--apply`` 不写新快照，但旧文件还在 ⇒ 仍要提示（如实说没新快照）."""
    _make_legacy_db(home)
    _run(home, capsys, apply=True)
    before = _archive_files(home)

    rc, out, _err = _run(home, capsys, apply=True)

    assert rc == 0
    assert "inserted=0 updated=0 deleted=0 capability_purged=0" in out
    assert "! 已退役的旧文件仍在（无代码读取）：" in out
    assert "本次无变化 ⇒ 未写新快照" in out
    assert _archive_files(home) == before


def test_retired_probe_is_read_only_and_skips_absent_files(home):
    assert index.retired_legacy_files(home) == []
    _make_legacy_db(home, rows=1)
    (home / "registry.db-shm").write_bytes(b"")
    before = _snapshot(home)

    found = index.retired_legacy_files(home)

    assert [(item.relative, item.rows) for item in found] == [
        ("registry.db", 1),
        ("registry.db-shm", None),
    ]
    assert all(Path(item.path).exists() for item in found)
    assert _snapshot(home) == before, "探测不写 memory.db"
