"""Profile 真源访问层 · ``shepherd.profile_files``（0.8.0 #102 M1 验收）.

钉住五件事：

1. **上移后的既有 API 原样成立**：``resolve_home`` / ``profiles_root`` / ``config_path`` /
   ``profile_exists`` / ``scan_dirs`` / ``identity_dirs`` / ``load_yaml`` /
   ``ProfileIdentity.from_config``（``profile_cli`` 的全部导入点共用同一个模块）。
2. **``declared_name`` 是声明值**：``profile.name``；缺省 / YAML 坏 / 文件不在 ⇒ ``""``
   （要区分「没有名字」的调用方靠它）。
3. **``display_name`` 永不抛错、永不返回空**：``declared_name(...) or profile_id``。
4. **不碰任何数据库**：``memory.db`` 不存在时**不创建任何文件**（旧实现读
   ``memory_registry``，``sqlite3.connect`` 会顺手建出一个 0 字节 ``memory.db``）。
5. **``(path, mtime_ns, size)`` 缓存**：同一文件重复取只解析一次；改了 YAML（内容变 ⇒
   mtime/size 变）立刻取到新值。

另附「一条实现」的调用点断言：``avatar.display_name`` / ``identity.profile_display_name`` /
``deploy/service_unit.read_profile_display_name`` 都走本模块（而不是各自读 YAML / 读索引）。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

import yaml

from shepherd import identity as ID
from shepherd import profile_files as PF
from shepherd.deploy import service_unit as SU
from shepherd.flow import avatar as AV

# ── helpers ──────────────────────────────────────────────────────────


def _write_profile(home: Path, profile_id: str, data: dict) -> Path:
    cfg = home / "profiles" / profile_id / "profile.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return cfg


def _home(tmp_path, monkeypatch, profile_id: str = "alpha", name: str | None = "阿尔法") -> Path:
    """隔离实例：``SHEPHERD_HOME`` 指向 tmp，必要时放一个 profile.yaml。"""
    home = tmp_path / "inst"
    (home / "profiles").mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(home))
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    if name is not None:
        _write_profile(home, profile_id, {"profile": {"name": name}})
    return home


def _snapshot(root: Path) -> set[str]:
    """目录树下的全部文件（含大小），用来证明「没有任何文件被创建」。"""
    return {
        str(p.relative_to(root)) + f":{p.stat().st_size}"
        for p in root.rglob("*")
        if p.is_file()
    }


# ── 1 · 既有 API 原样保留 ─────────────────────────────────────────────


def test_existing_api_surface_is_kept():
    """上移后的既有 API 一个不少（``profile_cli`` 的 6 个导入点按名取用）。"""
    for name in (
        "resolve_home",
        "profiles_root",
        "config_path",
        "profile_exists",
        "scan_dirs",
        "identity_dirs",
        "device_dirs",
        "load_yaml",
        "ProfileIdentity",
        "ProfileDir",
        "PROFILE_CONFIG_NAME",
        "DEVICE_ID_NAME",
    ):
        assert hasattr(PF, name), f"上移后缺 API: {name}"


def test_profile_identity_from_config():
    """``ProfileIdentity.from_config`` 取声明字段（缺省就是缺省，不猜）。"""
    ident = PF.ProfileIdentity.from_config(
        "alpha",
        {
            "profile": {"name": "阿尔法", "icon": "🐺", "description": "测试身份", "inherits": "default"},
            "model": {"default": "m1", "provider": "deepseek"},
            "deployment": {"gateway_mode": "standalone"},
            "role": "standard",
        },
    )
    assert (ident.id, ident.name, ident.icon) == ("alpha", "阿尔法", "🐺")
    assert ident.description == "测试身份" and ident.inherits == "default"
    assert (ident.model, ident.provider, ident.gateway_mode, ident.role) == (
        "m1",
        "deepseek",
        "standalone",
        "standard",
    )


def test_identity_dirs_and_scan(tmp_path, monkeypatch):
    """``identity_dirs`` 只列真有 profile.yaml 的目录（设备目录不是身份）。"""
    home = _home(tmp_path, monkeypatch, "alpha", "阿尔法")
    dev = home / "profiles" / "dev-1"
    dev.mkdir(parents=True)
    (dev / "device_id").write_text("device-xyz", encoding="utf-8")

    assert [d.id for d in PF.identity_dirs()] == ["alpha"]
    assert PF.profile_exists("alpha") is True
    assert PF.profile_exists("dev-1") is False
    assert PF.load_yaml("alpha")["profile"]["name"] == "阿尔法"


# ── 2/3 · declared_name / display_name ────────────────────────────────


def test_declared_name_returns_declared_value(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, "alpha", "阿尔法")
    assert PF.declared_name("alpha") == "阿尔法"


def test_declared_name_empty_when_not_declared(tmp_path, monkeypatch):
    """没有 ``profile.name`` ⇒ ``""``（不是 id —— 「没名字」与「名字就是 id」要分得开）。"""
    _home(tmp_path, monkeypatch, "alpha", None)
    _write_profile(tmp_path / "inst", "alpha", {"profile": {"id": "alpha"}})
    assert PF.declared_name("alpha") == ""
    # 声明为空串 / 非 profile 段 ⇒ 同样视为未声明
    _write_profile(tmp_path / "inst", "alpha", {"profile": {"name": "   "}})
    assert PF.declared_name("alpha") == ""
    _write_profile(tmp_path / "inst", "alpha", {"profile": "not-a-dict"})
    assert PF.declared_name("alpha") == ""
    # 非字符串（数字 / 列表）⇒ 不猜（与 service_unit 的 None 契约同口径）
    _write_profile(tmp_path / "inst", "alpha", {"profile": {"name": [1, 2]}})
    assert PF.declared_name("alpha") == ""
    assert PF.display_name("alpha") == "alpha"


def test_display_name_falls_back_to_id(tmp_path, monkeypatch):
    _home(tmp_path, monkeypatch, "alpha", None)
    assert PF.display_name("no-such-profile") == "no-such-profile"
    assert PF.display_name("") == ""
    assert PF.display_name("   ") == ""

    _write_profile(tmp_path / "inst", "alpha", {"profile": {"name": "阿尔法"}})
    assert PF.display_name("alpha") == "阿尔法"


def test_bad_yaml_is_treated_as_undeclared(tmp_path, monkeypatch, caplog):
    """YAML 坏 ⇒ 当未声明 + debug 日志（不抛错）。"""
    home = _home(tmp_path, monkeypatch, "alpha", None)
    cfg = home / "profiles" / "alpha" / "profile.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text("profile: [unclosed\n", encoding="utf-8")

    with caplog.at_level(logging.DEBUG, logger="shepherd.profile_files"):
        assert PF.declared_name("alpha") == ""
        assert PF.display_name("alpha") == "alpha"
    assert any("profile_files" in r.name for r in caplog.records)


def test_declared_name_respects_base_dir(tmp_path, monkeypatch):
    """显式 ``base_dir`` 优先于 ``$SHEPHERD_HOME``（服务生成器 ``--shepherd-home`` 重定向）。"""
    other = tmp_path / "elsewhere"
    _write_profile(other, "alpha", {"profile": {"name": "别处"}})
    _home(tmp_path, monkeypatch, "alpha", "这里")
    assert PF.declared_name("alpha") == "这里"
    assert PF.declared_name("alpha", base_dir=str(other)) == "别处"
    assert PF.display_name("alpha", base_dir=str(other)) == "别处"


# ── 4 · 不碰数据库、不建文件 ──────────────────────────────────────────


def test_display_name_creates_no_files_and_no_memory_db(tmp_path, monkeypatch):
    """``memory.db`` 不存在时**不得创建任何文件**（旧实现会建出 0 字节 memory.db）。"""
    home = _home(tmp_path, monkeypatch, "alpha", "阿尔法")
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(tmp_path / "nowhere" / "memory.db"))

    before = _snapshot(tmp_path)
    assert AV.display_name("alpha") == "阿尔法"
    assert AV.display_name("ghost") == "ghost"
    assert ID.profile_display_name("alpha") == "阿尔法"
    assert PF.display_name("alpha") == "阿尔法"
    assert _snapshot(tmp_path) == before
    assert not (tmp_path / "nowhere" / "memory.db").exists()
    assert not list(home.rglob("*.db"))


def test_display_name_works_with_a_corrupt_memory_db(tmp_path, monkeypatch):
    """``memory.db`` 损坏也不影响：名字的真源是 YAML（不是派生索引）。"""
    _home(tmp_path, monkeypatch, "alpha", "阿尔法")
    bad = tmp_path / "broken-memory.db"
    bad.write_bytes(b"not a sqlite database at all")
    monkeypatch.setenv("SHEPHERD_DB_PATH", str(bad))
    assert PF.display_name("alpha") == "阿尔法"


def test_display_name_never_raises_on_unreadable_config(tmp_path, monkeypatch):
    """读配置炸了也只回落 id（展示层 fail-open）。"""
    _home(tmp_path, monkeypatch, "alpha", None)
    cfg = tmp_path / "inst" / "profiles" / "alpha" / "profile.yaml"
    cfg.mkdir(parents=True)  # 目录冒充文件 ⇒ OSError
    assert PF.declared_name("alpha") == ""
    assert PF.display_name("alpha") == "alpha"

    def _boom(*_a, **_kw):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(PF, "declared_name", _boom)
    assert PF.display_name("alpha") == "alpha"


# ── 5 · (path, mtime_ns, size) 缓存 ───────────────────────────────────


def test_config_is_parsed_once_then_cached(tmp_path, monkeypatch):
    """同一文件重复取只解析一次（进程内缓存命中的硬证据：数读取次数）。"""
    home = _home(tmp_path, monkeypatch, "alpha", "阿尔法")
    calls: list[Path] = []
    real = PF.read_yaml_file

    def _counting(path):
        calls.append(Path(path))
        return real(path)

    monkeypatch.setattr(PF, "read_yaml_file", _counting)
    assert PF.declared_name("alpha") == "阿尔法"
    assert PF.display_name("alpha") == "阿尔法"
    assert PF.declared_name("alpha") == "阿尔法"
    assert len(calls) == 1, f"同一 (path, mtime_ns, size) 应只解析一次，实际 {len(calls)} 次"
    assert calls[0].parent.parent == home / "profiles"


def test_cache_invalidates_when_yaml_changes(tmp_path, monkeypatch):
    """改 YAML（内容 / 大小变）⇒ 键变 ⇒ 立刻取到新值（不用手工清缓存）。"""
    home = _home(tmp_path, monkeypatch, "alpha", "阿尔法")
    assert PF.display_name("alpha") == "阿尔法"

    _write_profile(home, "alpha", {"profile": {"name": "贝塔改名"}})
    assert PF.declared_name("alpha") == "贝塔改名"
    assert PF.display_name("alpha") == "贝塔改名"


def test_cache_invalidates_on_touch_only(tmp_path, monkeypatch):
    """同内容但 mtime 变（git checkout / 还原）⇒ 目录键里的 mtime_ns 让它重新解析。"""
    home = _home(tmp_path, monkeypatch, "alpha", "阿尔法")
    calls: list[str] = []
    real = PF.read_yaml_file

    def _counting(path):
        calls.append(str(path))
        return real(path)

    monkeypatch.setattr(PF, "read_yaml_file", _counting)
    assert PF.declared_name("alpha") == "阿尔法"
    cfg = home / "profiles" / "alpha" / "profile.yaml"
    stat = cfg.stat()
    os.utime(cfg, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert PF.declared_name("alpha") == "阿尔法"
    assert len(calls) == 2


def test_missing_file_is_not_cached_as_empty(tmp_path, monkeypatch):
    """文件不存在不缓存 ⇒ 后来创建了立刻能读到（不是「空配置」被记住）。"""
    home = _home(tmp_path, monkeypatch, "alpha", None)
    assert PF.declared_name("alpha") == ""
    _write_profile(home, "alpha", {"profile": {"name": "迟到的名字"}})
    assert PF.declared_name("alpha") == "迟到的名字"


# ── 一条实现：三个调用点都走本模块 ────────────────────────────────────


def test_three_callers_share_one_implementation(tmp_path, monkeypatch):
    """avatar / identity / service_unit 的显示名同源（真源 YAML，改一处三处都变）。"""
    home = _home(tmp_path, monkeypatch, "alpha", "阿尔法")

    assert AV.display_name("alpha") == "阿尔法"
    assert ID.profile_display_name("alpha") == "阿尔法"
    assert SU.read_profile_display_name("alpha", str(home)) == "阿尔法"
    # 读不到 ⇒ 各按各的契约回落（id / id / None）
    assert AV.display_name("ghost") == "ghost"
    assert ID.profile_display_name("ghost") == "ghost"
    assert SU.read_profile_display_name("ghost", str(home)) is None

    _write_profile(home, "alpha", {"profile": {"name": "同一真源"}})
    assert AV.display_name("alpha") == "同一真源"
    assert ID.profile_display_name("alpha") == "同一真源"
    assert SU.read_profile_display_name("alpha", str(home)) == "同一真源"


def test_service_unit_none_contract(tmp_path, monkeypatch):
    """``read_profile_display_name`` 保持 ``None`` 契约：没名字 / 读不到 ⇒ ``None``。"""
    home = _home(tmp_path, monkeypatch, "alpha", None)
    _write_profile(home, "alpha", {"profile": {"id": "alpha"}})
    assert SU.read_profile_display_name("alpha", str(home)) is None


def test_identity_display_name_drops_legacy_alias(tmp_path, monkeypatch):
    """``identity.profile_display_name`` 只认 ``profile.name`` —— 旧别名 ``profile.display_name`` 不再读.

    ⚠️ 契约变更（0.8.0 #102 M1）：旧实现按 ``("name", "display_name")`` 顺序兜底 ⇒
    只写了别名的配置也能拿到名字；现在别名是第二份真相，不再读（回落 id）。
    """
    home = _home(tmp_path, monkeypatch, "legacy", None)
    _write_profile(home, "legacy", {"profile": {"display_name": "旧别名"}})
    assert ID.profile_display_name("legacy") == "legacy"
    assert PF.declared_name("legacy") == ""
