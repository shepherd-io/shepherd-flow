"""``shepherd profile validate`` —— 枚举源 / 两段输出 / 退出码（本卡验收）.

钉住四件事：

1. **枚举数量 = ``profiles/*/profile.yaml`` 数量**。fixture 里的派生索引只有一条
   orphan（``chuyang``，有登记无配置），而真 profile 一个都没登记 —— 这正是缺陷现场：
   以索引枚举时 ``--all`` 只看得见那条 orphan。校到的 profile 数量必须等于
   ``profile.yaml`` 文件数，不是登记数。
2. **两段分离**：上面是配置校验结论（一 profile 一行），下面是索引卫生
   （``orphans`` 有登记无配置 / ``unmanaged`` 有配置无登记 / ``drifted`` 两边都有但
   内容列不全等），后者不参与退出码。
3. **退出码语义**：全部真 profile 通过 ⇒ ``0``；任一 profile 有 error ⇒ ``2`` 且
   其余 profile **仍然被校验**（全量收集，不首错即停）；只有 orphans / unmanaged /
   drifted ⇒ ``0`` + warning + 指路 ``registry rebuild --dry-run``。
4. **``--strict`` 只收紧配置面**（warning ⇒ 失败），孤儿仍不影响配置结论。

索引住址：``memory.db::profile_registry``（派生投影，真源是 profile.yaml）——
``registry.db`` 已退役。
"""

from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path

import pytest

from shepherd.profile_cli import profile as profile_cmd
from shepherd.profile_cli import validate as validate_cmd

# ── 夹具 · Fixtures ──────────────────────────────────────────────────

CLEAN = """\
profile:
  name: {name}
model:
  default: test-model
  provider: deepseek
  api_key_env: SHEPHERD_API_KEY
  # 夹具声明窗口：窗口是模型属性，`test-model` 不在名单里 ⇒ 声明后不该再告警
  context_length: 262144
"""

#: 只有 warning（``runtime.max_turns`` 高于内置默认 ⇒ RESOURCE_WARNING），没有 error
WARN_ONLY = """\
profile:
  name: {name}
model:
  default: test-model
  provider: deepseek
  api_key_env: SHEPHERD_API_KEY
  # 夹具声明窗口：窗口是模型属性，`test-model` 不在名单里 ⇒ 声明后不该再告警
  context_length: 262144
runtime:
  # 「轮次较高」告警的判据是**显式高于内置默认**（=120）⇒ 夹具取 130 才有告警；
  # 取默认值本身不告警（默认值不是异常配置）。
  max_turns: 130
"""

#: 一个 error（未知 provider）
BROKEN_SEMANTIC = """\
profile:
  name: {name}
model:
  default: test-model
  provider: no-such-provider
  context_length: 262144
"""

#: YAML 本身坏了
BROKEN_YAML = """\
profile:
  name: [未闭合
"""

DEVICE_ONLY = "6E8JKKJNKTR8EC3N"

#: 索引库的相对落点（``$SHEPHERD_HOME/data/memory.db``）
MEMORY_DB = Path("data") / "memory.db"

#: 派生索引的最小表形状（006 的 12 列 + 013 的 ``capability_domains``）
INDEX_SCHEMA = """\
CREATE TABLE IF NOT EXISTS profile_registry (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, icon TEXT DEFAULT '🐑',
    description TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'draft',
    inherits TEXT DEFAULT 'default', model TEXT NOT NULL,
    gateway_mode TEXT DEFAULT 'shared', created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT '', config_hash TEXT, soul_hash TEXT,
    capability_domains TEXT
);
"""


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _seed_index(base: Path, rows: list[dict]) -> None:
    """往 ``memory.db::profile_registry`` 写登记行（派生索引快照）."""
    (base / MEMORY_DB).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(base / MEMORY_DB)
    conn.executescript(INDEX_SCHEMA)
    for row in rows:
        payload = {
            "id": row["id"],
            "name": row.get("name", ""),
            "icon": row.get("icon", ""),
            "description": row.get("description", ""),
            "status": row.get("status", "draft"),
            "inherits": row.get("inherits", ""),
            "model": row.get("model", ""),
            "gateway_mode": row.get("gateway_mode", ""),
            "capability_domains": row.get("capability_domains"),
        }
        columns = ", ".join(payload)
        marks = ", ".join("?" * len(payload))
        conn.execute(
            f"INSERT OR REPLACE INTO profile_registry ({columns}) VALUES ({marks})",
            tuple(payload.values()),
        )
    conn.commit()
    conn.close()


def _drop_index_record(base: Path, profile_id: str) -> None:
    """删一条登记（模拟「登记已被清理」）· Drop one index row."""
    conn = sqlite3.connect(base / MEMORY_DB)
    conn.execute("DELETE FROM profile_registry WHERE id = ?", (profile_id,))
    conn.commit()
    conn.close()


def _clean_index_row(profile_id: str, name: str) -> dict:
    """与 ``CLEAN`` 那份 ``profile.yaml`` 逐列相等的索引行（内容列全等 ⇒ 不 drifted）."""
    return {
        "id": profile_id,
        "name": name,
        "icon": "",
        "description": "",
        "status": "active",
        "inherits": "",
        "model": "test-model",
        "gateway_mode": "",
        "capability_domains": None,
    }


@pytest.fixture()
def home(tmp_path, monkeypatch) -> Path:
    """三真 profile + 一个设备目录 + 一条 orphan 登记（真 profile 全部未登记）。"""
    base = tmp_path / "data"
    _write(base / "profiles" / "alpha" / "profile.yaml", CLEAN.format(name="阿尔法"))
    _write(base / "profiles" / "beta" / "profile.yaml", CLEAN.format(name="贝塔"))
    _write(base / "profiles" / "gamma" / "profile.yaml", CLEAN.format(name="伽马"))
    _write(base / "profiles" / DEVICE_ONLY / "device_id", "dev-1\n")
    _seed_index(base, [{"id": "chuyang", "name": "初阳", "status": "draft"}])
    # 夹具里的 profile 声明 api_key_env: SHEPHERD_API_KEY —— 注入一个值，
    # 免得「变量未设置」的 warning 干扰配置面结论（该 warning 的用例见
    # tests/test_profile_create_model_config.py）。
    monkeypatch.setenv("SHEPHERD_API_KEY", "test-key")
    # 与调用者的 shell 环境解耦：L4 覆盖诊断读 os.environ
    for name in list(os.environ):
        if name.startswith("SHEPHERD_OVERRIDE_"):
            monkeypatch.delenv(name, raising=False)
    return base


def _ns(base: Path, **kwargs) -> argparse.Namespace:
    payload = {
        "command": "profile",
        "profile_action": "validate",
        "id": None,
        "all": True,
        "strict": False,
        "base_dir": str(base),
    }
    payload.update(kwargs)
    return argparse.Namespace(**payload)


def _validate(base: Path, capsys, **kwargs) -> tuple[int, str, str]:
    rc = profile_cmd.handle_command(_ns(base, **kwargs))
    captured = capsys.readouterr()
    return rc, captured.out, captured.err


def _profile_lines(out: str) -> list[str]:
    """输出里「一 profile 一行」的结论行（✓/⚠/✗ 开头，缩进两格）.

    只看卫生段之前的配置面 —— 卫生段自己的 warning 行不算 profile 结论。
    """
    config_face = out.split("registry 卫生")[0]
    return [
        line for line in config_face.splitlines()
        if line.startswith(("  ✓ ", "  ⚠ ", "  ✗ "))
    ]


# ── 1. 枚举源是文件，不是索引 ─────────────────────────────────────────


def test_enumeration_matches_profile_yaml_count(home, capsys):
    """校到的 profile 数量 = ``profile.yaml`` 文件数量（缺陷回归锁）."""
    yaml_count = len(list((home / "profiles").glob("*/profile.yaml")))
    assert yaml_count == 3

    rc, out, _ = _validate(home, capsys)

    lines = _profile_lines(out)
    assert len(lines) == yaml_count
    for pid in ("alpha", "beta", "gamma"):
        assert any(pid in line for line in lines), pid
    assert rc == 0


def test_registered_orphan_is_not_validated(home, capsys):
    """有登记无配置的 orphan 不进配置校验（它不是身份，只是过期登记）."""
    rc, out, _ = _validate(home, capsys)

    assert "chuyang" not in "\n".join(_profile_lines(out))
    assert "FILE_MISSING" not in out
    assert rc == 0


def test_device_dir_is_not_an_identity(home, capsys):
    """只有 ``device_id`` 的目录不是身份，不进校验."""
    rc, out, _ = _validate(home, capsys)

    assert DEVICE_ONLY not in "\n".join(_profile_lines(out))
    assert rc == 0


def test_no_id_and_all_flag_are_equivalent(home, capsys):
    """省略 id 与 ``--all`` 同义（状态无真源，不能当枚举源）."""
    rc_all, out_all, _ = _validate(home, capsys, all=True)
    rc_plain, out_plain, _ = _validate(home, capsys, all=False)

    assert rc_all == rc_plain == 0
    assert _profile_lines(out_all) == _profile_lines(out_plain)


# ── 2. 两段分离：索引卫生单独一段 ──────────────────────────────────────


def test_hygiene_section_lists_orphans_and_unmanaged(home, capsys):
    """orphans（有登记无配置）/ unmanaged（有配置无登记）各成一段."""
    rc, out, _ = _validate(home, capsys)

    assert "registry 卫生" in out
    assert "orphans 1 个（有登记、无配置）" in out
    assert "chuyang" in out
    assert "unmanaged 3 个（有配置、无登记）" in out
    assert "drifted 0 个（两边都有、内容列不全等）" in out
    assert validate_cmd.REBUILD_HINT in out
    assert rc == 0


def test_hygiene_section_comes_after_profile_results(home, capsys):
    """两段顺序固定：配置结论在前，卫生段在后（同一条事实不混在结论里）."""
    _, out, _ = _validate(home, capsys)

    assert out.index("alpha") < out.index("registry 卫生")


def test_only_orphans_and_unmanaged_still_exit_zero(home, capsys):
    """只有登记落后 ⇒ 0 + warning（不让「配置校验」变红）."""
    rc, out, err = _validate(home, capsys)

    assert rc == 0
    assert "⚠" in out
    assert "退出码不受影响" in out
    assert "不通过" not in out
    assert err == ""


def test_clean_registry_has_no_warning(home, capsys):
    """登记与文件一致时，卫生段三句「（无）」且无 warning 行."""
    _drop_index_record(home, "chuyang")
    _seed_index(
        home,
        [
            _clean_index_row("alpha", "阿尔法"),
            _clean_index_row("beta", "贝塔"),
            _clean_index_row("gamma", "伽马"),
        ],
    )

    rc, out, _ = _validate(home, capsys)

    hyglines = out[out.index("registry 卫生"):]
    assert "orphans 0 个" in hyglines
    assert "unmanaged 0 个" in hyglines
    assert "drifted 0 个" in hyglines
    assert "登记落后于文件" not in out
    assert rc == 0


def test_drifted_is_the_third_hygiene_kind(home, capsys):
    """两边都有、内容列不全等 ⇒ drifted（不新增列，逐列比 ``derive()``）."""
    _drop_index_record(home, "chuyang")
    _seed_index(
        home,
        [
            # alpha 的索引行是旧值（index 里的 name/model 与 YAML 对不上）
            {**_clean_index_row("alpha", "阿尔法"), "name": "旧名", "model": "old-model"},
            _clean_index_row("beta", "贝塔"),
            _clean_index_row("gamma", "伽马"),
        ],
    )

    rc, out, _ = _validate(home, capsys)

    hyglines = out[out.index("registry 卫生"):]
    assert "orphans 0 个" in hyglines
    assert "unmanaged 0 个" in hyglines
    assert "drifted 1 个（两边都有、内容列不全等）" in hyglines
    assert "    - alpha" in hyglines
    assert "登记落后于文件" in out
    assert validate_cmd.REBUILD_HINT in out
    # 卫生段不参与退出码
    assert rc == 0


def test_stale_index_alone_never_fails_validation(home, capsys):
    """陈旧索引（三类全有）只影响卫生段，不影响配置面结论与退出码."""
    _seed_index(
        home,
        [{"id": "alpha", "name": "旧名", "model": "old-model", "status": "draft"}],
    )

    rc, out, _ = _validate(home, capsys, strict=True)

    assert rc == 0
    assert len(_profile_lines(out)) == 3
    assert "孤儿" not in out and "不通过" not in out


# ── 3. 退出码语义 ────────────────────────────────────────────────────


def test_broken_profile_exits_two_and_others_still_validated(home, capsys):
    """一份写坏 ⇒ 2，其余 profile 仍然被校验（全量收集，不首错即停）."""
    _write(home / "profiles" / "beta" / "profile.yaml", BROKEN_YAML)

    rc, out, _ = _validate(home, capsys)

    lines = _profile_lines(out)
    assert rc == 2
    assert any("✗ beta" in line and "YAML_PARSE_ERROR" in line for line in lines)
    assert any("alpha" in line and "✓" in line for line in lines)
    assert any("gamma" in line and "✓" in line for line in lines)
    assert len(lines) == 3


def test_semantic_error_exits_two(home, capsys):
    """配置能解析但语义坏（未知 provider）⇒ 2."""
    _write(home / "profiles" / "gamma" / "profile.yaml", BROKEN_SEMANTIC.format(name="伽马"))

    rc, out, _ = _validate(home, capsys)

    assert rc == 2
    assert "✗ gamma" in out
    assert "ERROR" in out


def test_missing_explicit_id_exits_two(home, capsys):
    """显式点名一个没有 profile.yaml 的 id ⇒ 2 + FILE_MISSING（并指路 orphan）."""
    rc, out, _ = _validate(home, capsys, id="chuyang", all=False)

    assert rc == 2
    assert "FILE_MISSING" in out
    # 单 profile 形态不打卫生段（卫生段是 --all 的事）
    assert "registry 卫生" not in out


def test_single_profile_mode_has_one_line_only(home, capsys):
    rc, out, _ = _validate(home, capsys, id="alpha", all=False)

    assert rc == 0
    assert len(_profile_lines(out)) == 1
    assert "registry 卫生" not in out


# ── 4. --strict 只收紧配置面 ─────────────────────────────────────────


def test_strict_promotes_warnings_on_config_face(home, capsys):
    """``--strict`` ⇒ 配置面 warning 按失败计（沿用 §2.1 的既有约定）."""
    _write(home / "profiles" / "gamma" / "profile.yaml", WARN_ONLY.format(name="伽马"))

    rc_plain, out_plain, _ = _validate(home, capsys)
    rc_strict, out_strict, _ = _validate(home, capsys, strict=True)

    assert rc_plain == 0
    assert "⚠ gamma" in out_plain
    assert rc_strict == 2
    assert "✗ gamma" in out_strict
    assert "--strict" in out_strict


def test_strict_does_not_upgrade_hygiene(home, capsys):
    """``--strict`` 下孤儿仍不影响结论：卫生段照旧、退出码仍来自配置面."""
    rc, out, _ = _validate(home, capsys, strict=True)

    assert rc == 0
    assert "orphans 1 个（有登记、无配置）" in out
    assert "不通过" not in out


# ── 5. 索引坏掉不阻塞配置校验 ─────────────────────────────────────────


def test_unreadable_index_does_not_block_validation(tmp_path, capsys, monkeypatch):
    """索引读不了 ⇒ 卫生段如实说「跳过比对」，配置校验结论照旧."""
    monkeypatch.setenv("SHEPHERD_API_KEY", "test-key")
    base = tmp_path / "data"
    _write(base / "profiles" / "alpha" / "profile.yaml", CLEAN.format(name="阿尔法"))
    # memory.db 存在但不是 SQLite 库
    _write(base / MEMORY_DB, "not a database")

    rc, out, _ = _validate(base, capsys)

    assert rc == 0
    assert "✓ alpha" in out
    assert "registry 卫生" in out
    assert "索引读不了" in out


def test_missing_profiles_dir_is_empty_not_crash(tmp_path, capsys):
    """``profiles/`` 不存在 ⇒ 0 个 profile、退出码 0（不是崩溃）."""
    base = tmp_path / "empty"
    base.mkdir()

    rc, out, _ = _validate(base, capsys)

    assert rc == 0
    assert "共 0 个" in out


def test_hygiene_reads_index_without_writing(tmp_path):
    """卫生段是只读比对：不建库、不补表（``mode=ro``）."""
    base = tmp_path / "data"
    _write(base / "profiles" / "alpha" / "profile.yaml", CLEAN.format(name="阿尔法"))

    hygiene = validate_cmd.registry_hygiene(str(base))

    assert hygiene.orphans == []
    assert hygiene.unmanaged == ["alpha"]
    assert hygiene.drifted == []
    assert not (base / MEMORY_DB).exists(), "只读比对不得建 memory.db"


def test_index_table_missing_counts_as_empty(tmp_path):
    """库在但没有表 ⇒ 视为「还没投影过」而不是损坏."""
    base = tmp_path / "data"
    _write(base / "profiles" / "alpha" / "profile.yaml", CLEAN.format(name="阿尔法"))
    (base / MEMORY_DB).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(base / MEMORY_DB)
    conn.execute("CREATE TABLE unrelated (x INTEGER)")
    conn.commit()
    conn.close()

    hygiene = validate_cmd.registry_hygiene(str(base))

    assert hygiene.readable is True
    assert hygiene.unmanaged == ["alpha"]
    assert hygiene.drifted == []
