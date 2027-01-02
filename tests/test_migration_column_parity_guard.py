"""防漂移静态守卫 · 迁移里的补列声明必须与自愈声明表 ``_ADDED_JOB_COLUMNS`` 一致。

为什么存在 · Why this test exists
---------------------------------
``cron_jobs`` 这张表有**两个 schema 写手**：

1. 版本化迁移 —— ``src/shepherd/migrations/017|018|019_*.sql``（历史列）以及
   ``src/shepherd/migrations-runtime/`` 里运行时载体专属的迁移
   （``036_cron_execution_limits.sql``，见 docs/ADR.md 2026-11-26 条），形态是裸
   ``ALTER TABLE cron_jobs ADD COLUMN …``；
2. ``src/shepherd/cron/storage.py::_ADDED_JOB_COLUMNS`` —— 生产 runtime.db 的**幂等自愈**
   声明表（``ensure_schema()`` 按它补列），这条路径**故意**不走 ``MigrationRunner``。

同一份 schema 在两处各写一遍 = 天然会漂移。漂移的后果不是「两边都少一列」这种看得见的
错，而是**类型/默认值悄悄分叉**：跑迁移建出来的库与自愈补出来的库列声明不同，
于是同一份代码在不同机器上表现不同 —— 只在生产暴露。本守卫把两本真源钉在一起：
任何一边单独改动都会让本用例直接变红并指出差在哪。

判据 · What fails
-----------------
对 ``table``（默认 ``cron_jobs``）：

- 迁移里每个 ``ALTER TABLE <table> ADD COLUMN <c> <decl>`` 的 ``<c>`` 必须出现在
  ``_ADDED_JOB_COLUMNS``，且 ``<decl>`` 归一化（空白折叠、大小写不敏感）后**完全相同**；
- 反过来，``_ADDED_JOB_COLUMNS`` 里每个列都必须能在迁移里找到来源 —— 要么是一条
  ``ADD COLUMN``，要么是一条 ``RENAME COLUMN <旧> TO <新>`` 的目标
  （``owner`` 即 018 由 ``profile`` 重命名而来，声明随原列延续）。

守卫自带正反对照用例（``test_guard_...``）：植入漂移必红、还原必绿 —— 否则守卫本身
是空转的。

跑法 · How to run
-----------------
``pytest tests/test_migration_column_parity_guard.py -q``
"""

from __future__ import annotations

import re
import shutil
from collections.abc import Mapping, Sequence
from pathlib import Path

from shepherd.cron.storage import _ADDED_JOB_COLUMNS, _ADDED_RUN_LOG_COLUMNS

#: 迁移真源目录（版本化迁移文件）：合并视图目录 + 运行时载体专属目录
MIGRATIONS_ROOT = Path(__file__).resolve().parent.parent / "src" / "shepherd"
MIGRATIONS_DIRS: tuple[Path, ...] = (
    MIGRATIONS_ROOT / "migrations",
    MIGRATIONS_ROOT / "migrations-runtime",
)

#: 被守卫的表 —— 两个写手共同落笔的那张
GUARDED_TABLE = "cron_jobs"

_ADD_COLUMN_RE = re.compile(
    r"ALTER\s+TABLE\s+(?P<table>[\w\"`\[\]]+)\s+ADD\s+(?:COLUMN\s+)?"
    r"(?P<column>[\w\"`\[\]]+)\s+(?P<decl>[^;]*);",
    re.IGNORECASE,
)
_RENAME_COLUMN_RE = re.compile(
    r"ALTER\s+TABLE\s+(?P<table>[\w\"`\[\]]+)\s+RENAME\s+COLUMN\s+"
    r"(?P<old>[\w\"`\[\]]+)\s+TO\s+(?P<new>[\w\"`\[\]]+)[^;]*;",
    re.IGNORECASE,
)


def _unquote(identifier: str) -> str:
    return identifier.strip().strip("\"`").strip("[]")


def _norm(decl: str) -> str:
    """声明归一化：空白折叠 + 大小写不敏感（``TEXT  Not Null`` == ``text not null``）。"""
    return " ".join(decl.split()).casefold()


def column_drift(
    migrations_dir: Path | Sequence[Path],
    declared: Mapping[str, str],
    *,
    table: str = GUARDED_TABLE,
) -> list[str]:
    """返回两本真源的漂移清单（空 = 一致）。**不抛异常**，便于自证用例断言内容。

    ``migrations_dir`` 可以是单个目录或目录序列（合并视图目录 + 运行时载体目录）。
    """
    dirs = (migrations_dir,) if isinstance(migrations_dir, Path) else tuple(migrations_dir)
    added: dict[str, str] = {}
    renamed_to: set[str] = set()

    for directory in dirs:
        for path in sorted(directory.glob("*.sql")):
            text = path.read_text(encoding="utf-8")
            for match in _ADD_COLUMN_RE.finditer(text):
                if _unquote(match.group("table")) != table:
                    continue
                added[_unquote(match.group("column"))] = _norm(match.group("decl"))
            for match in _RENAME_COLUMN_RE.finditer(text):
                if _unquote(match.group("table")) != table:
                    continue
                renamed_to.add(_unquote(match.group("new")))

    issues: list[str] = []
    for column, decl in sorted(added.items()):
        if column not in declared:
            issues.append(
                f"迁移里有补列 {table}.{column}，但自愈声明表里没有它 —— "
                "自愈漏补列（生产老库会缺列）"
            )
        elif _norm(declared[column]) != decl:
            issues.append(
                f"{table}.{column} 声明不一致：迁移 '{decl}' vs 自愈 "
                f"'{_norm(declared[column])}'"
            )
    for column in sorted(declared):
        if column not in added and column not in renamed_to:
            issues.append(
                f"自愈声明表里的 {table}.{column} 在迁移里既无 ADD COLUMN 也无 RENAME —— "
                "新鲜安装的库会缺列"
            )
    return issues


def test_migrations_and_selfheal_declarations_agree() -> None:
    """两本真源必须逐列一致（列名 + 声明）。任一边单独改动 ⇒ 本用例红。"""
    issues = column_drift(MIGRATIONS_DIRS, _ADDED_JOB_COLUMNS)
    assert not issues, (
        f"迁移文件与 cron/storage.py::_ADDED_JOB_COLUMNS 对 {GUARDED_TABLE} 的声明已漂移：\n  "
        + "\n  ".join(issues)
        + "\n修法：两边同时改（迁移文件 + 声明表），或把该列从两边一起删。"
    )


def _copy_migrations(dst: Path) -> tuple[Path, ...]:
    """把真实迁移目录整份复制到 tmp，供「植入漂移」用（绝不改真源）。

    合并视图目录与运行时载体目录都复制，保持与 :data:`MIGRATIONS_DIRS` 同构。
    """
    targets: list[Path] = []
    for index, source in enumerate(MIGRATIONS_DIRS):
        target = dst / f"migrations-{index}"
        shutil.copytree(source, target)
        targets.append(target)
    return tuple(targets)


def test_guard_detects_planted_declaration_drift(tmp_path: Path) -> None:
    """自证有效（1/3）：把某列声明改掉 ⇒ 必红；还原 ⇒ 必绿。"""
    pristine = _copy_migrations(tmp_path)
    assert column_drift(pristine, _ADDED_JOB_COLUMNS) == []  # 还原 = 绿

    victim = pristine[0] / "019_cron_story_orchestration.sql"
    original = victim.read_text(encoding="utf-8")
    victim.write_text(
        original.replace(
            "ALTER TABLE cron_jobs ADD COLUMN flow TEXT;",
            "ALTER TABLE cron_jobs ADD COLUMN flow BLOB;",
        ),
        encoding="utf-8",
    )
    issues = column_drift(pristine, _ADDED_JOB_COLUMNS)
    assert any("cron_jobs.flow 声明不一致" in issue for issue in issues), issues

    victim.write_text(original, encoding="utf-8")
    assert column_drift(pristine, _ADDED_JOB_COLUMNS) == []


def test_guard_detects_column_only_in_selfheal(tmp_path: Path) -> None:
    """自证有效（2/3）：自愈多声明一列（迁移里没有）⇒ 必红。"""
    pristine = _copy_migrations(tmp_path)
    declared = dict(_ADDED_JOB_COLUMNS)
    declared["planted_only_in_selfheal"] = "TEXT"
    issues = column_drift(pristine, declared)
    assert any("planted_only_in_selfheal" in issue for issue in issues), issues


def test_guard_detects_column_only_in_migration(tmp_path: Path) -> None:
    """自证有效（3/3）：迁移多补一列（自愈没声明）⇒ 必红。"""
    pristine = _copy_migrations(tmp_path)
    victim = pristine[0] / "019_cron_story_orchestration.sql"
    victim.write_text(
        victim.read_text(encoding="utf-8")
        + "\nALTER TABLE cron_jobs ADD COLUMN planted_only_in_migration TEXT;\n",
        encoding="utf-8",
    )
    issues = column_drift(pristine, _ADDED_JOB_COLUMNS)
    assert any("planted_only_in_migration" in issue for issue in issues), issues


def test_guard_sees_runtime_carrier_migrations(tmp_path: Path) -> None:
    """运行时载体目录（migrations-runtime/036）里的补列同样参与比对 ⇒ 必有来源。"""
    pristine = _copy_migrations(tmp_path)
    runtime_dir = pristine[1]
    assert any("cron_jobs" in p.read_text(encoding="utf-8") for p in runtime_dir.glob("*.sql"))
    issues = column_drift(pristine, _ADDED_JOB_COLUMNS)
    assert not issues, issues


#: ``cron_run_log`` 的自愈声明（#122）：040 的 8 列 + 035 的 ``run_id``（历史列，同样
#: 由 ``ensure_schema()`` 幂等补列）—— 两处同改，任何一边单独漂移本用例变红。
RUN_LOG_SELFHEAL_DECLARED: dict[str, str] = {**_ADDED_RUN_LOG_COLUMNS, "run_id": "TEXT"}


def test_run_log_selfheal_declarations_agree_with_migrations() -> None:
    """``cron_run_log`` 的三阶段列：迁移 040 / 035 ↔ ``_ADDED_RUN_LOG_COLUMNS`` 逐列一致。"""
    issues = column_drift(MIGRATIONS_DIRS, RUN_LOG_SELFHEAL_DECLARED, table="cron_run_log")
    assert not issues, (
        "迁移文件与 cron/storage.py::_ADDED_RUN_LOG_COLUMNS 对 cron_run_log 的声明已漂移：\n  "
        + "\n  ".join(issues)
        + "\n修法：迁移文件 + `_ADDED_RUN_LOG_COLUMNS` 两边同时改（或两边一起删）。"
    )


def test_run_log_guard_detects_planted_drift(tmp_path: Path) -> None:
    """自证有效：把 040 里一列的声明改掉 ⇒ 必红；还原 ⇒ 必绿。"""
    pristine = _copy_migrations(tmp_path)
    assert column_drift(pristine, RUN_LOG_SELFHEAL_DECLARED, table="cron_run_log") == []

    victim = pristine[1] / "040_cron_run_outcomes.sql"
    original = victim.read_text(encoding="utf-8")
    victim.write_text(
        original.replace(
            "ALTER TABLE cron_run_log ADD COLUMN owner TEXT;",
            "ALTER TABLE cron_run_log ADD COLUMN owner BLOB;",
        ),
        encoding="utf-8",
    )
    issues = column_drift(pristine, RUN_LOG_SELFHEAL_DECLARED, table="cron_run_log")
    assert any("cron_run_log.owner 声明不一致" in issue for issue in issues), issues

    victim.write_text(original, encoding="utf-8")
    assert column_drift(pristine, RUN_LOG_SELFHEAL_DECLARED, table="cron_run_log") == []
