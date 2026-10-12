"""业务线登记表 · Business line registry (``business_lines`` in flow.db)。

分工（设计 §三.2「四个存储面各归其位」）：

- **定义**（``flow/business_lines/*.yaml`` 三层）落仓库 —— 可审阅、可 diff，**是内容权威**。
- **本表**是运行期**登记 + 出处**面：一条 = 某 key 某次登记的「定义快照 + **生效层** +
  **归属** + **登记序号**」。

⚠️ **本表不是第二份真相**：``definition_json`` 只是**快照**（可 diff 的旁证），权威永远是
定义文件（ADR 2026-10-12 Decision 3/5）。因此 :func:`diagnose` 会把「表里的快照与当前定义
是否同步」如实标出来，而不是拿表冒充现状。

**版本口径 —— 两条线，且互不声称对应**（设计 §三.2）：

- ``rule_version``（事件与留痕）= **定义集内容指纹**（规范化 JSON 的 sha256 前 16 位）——
  验证期「改动前后窗口比对」的键
- 本表 ``version`` = **每 key 的登记序号**（登记内容未变不递增）—— 供人读与审计

🔴 本模块**曾经**把两者写成同一回事（旧措辞：登记表 ``version`` 与事件 ``rule_version``
「相互对应」）。实测是两条**独立**的线：指纹随**任一** key 变化而变、序号只随**本 key**
变化。措辞已按设计 §三.2 改正（``migrations/021`` 头注释 + ``flow/db.py`` 同步），
**行为未曾改变**。

写入是**幂等**的：登记内容未变 ⇒ **不写库、不递增版本**（重复登记不刷版本号）。内容一变 ⇒
版本 +1、``updated_at`` 刷新，``created_at`` 保留首次登记时间。

生长与分析产物**既不落本表、也不分层**：语料在 ``flow/business_line_events``、留痕在
``learning/business_line_analyzer`` —— 一律 ``$SHEPHERD_HOME/data/``、**一次一份**
（统计是管理员的分析视图，不是定义；ADR 2026-10-12 Decision 4 已否决「按执行者分片生长」）。

⚠️ 落库 **flow.db**（与 ``flow_stories`` 同库，业务线是 Story 的类型层容器）。
表结构由 ``flow/db.py::ensure_schema()`` 幂等自愈（flow.db 的表不走 MigrationRunner；
版本化 ``migrations/021_business_lines.sql``（建表）+ ``migrations/022_*.sql``（补生效层 /
归属）是新鲜安装与测试的权威，**两处 DDL 逐列一致**）。

Design: docs/design/business-line.md §三.2（存储与版本）
"""

from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import dataclass
from typing import Any, Iterable, Optional, Sequence

from . import db as _flow_db
from .business_line import (
    LAYER_PROFILE,
    BusinessLine,
    definitions_fingerprint,
    load_layered,
)

#: 装载时自动登记在 ``created_by`` 留的标记 —— 人工回写留的是**确认人**的名字。
#: 一列同时回答「这行是谁登记进来的」：``load`` = 引擎装载（自动），其余 = 人。
CREATED_BY_LOAD = "load"


@dataclass(frozen=True)
class BusinessLineRecord:
    """登记表一行。"""

    key: str
    name: str
    definition: dict[str, Any]
    version: int
    created_by: str
    created_at: str
    updated_at: str
    #: **生效层**（卡 A 的层标签：``L3-profile`` / ``L2-shared`` / ``L1-builtin``；
    #: 显式 ``dirs`` 传入的目录序列没有层名 ⇒ 如实记位次 ``#n``）。空 = 未登记过层。
    effective_layer: str = ""
    #: **归属** —— 生效层是**执行者专有**时 = 该执行者 profile id；共享 / 内置为空。
    owner_profile: str = ""


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(_flow_db.DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _ensure_schema() -> None:
    """确保 flow.db（含 ``business_lines`` 的**生效层 / 归属**列）就绪（幂等自愈）。

    🔴 schema 失败**不静默**：异常**原样上抛**（调用方据此报错）。以前这里只记一条
    ``logger.warning`` 后继续，于是坏库在**后面某条查询**里以 ``no such table`` /
    ``no such column`` 的面目出现，根因（为什么没建起来）当场丢失。装载 / 回写侧想降级，
    那是**调用方显式**的决定（可捕获），不该由本函数替它静默。
    """
    _flow_db.ensure_schema()


def _row_to_record(row: sqlite3.Row) -> BusinessLineRecord:
    try:
        definition = json.loads(row["definition_json"] or "{}")
    except (ValueError, TypeError):
        definition = {}
    if not isinstance(definition, dict):
        definition = {}
    return BusinessLineRecord(
        key=row["key"],
        name=row["name"] or "",
        definition=definition,
        version=int(row["version"] or 1),
        created_by=row["created_by"] or "",
        created_at=row["created_at"] or "",
        updated_at=row["updated_at"] or "",
        effective_layer=row["effective_layer"] or "",
        owner_profile=row["owner_profile"] or "",
    )


def _dump_definition(definition: dict[str, Any]) -> str:
    """定义快照的规范化 JSON（键序固定 ⇒ 内容相同则字符串相同 ⇒ 幂等判定可靠）。"""
    return json.dumps(definition, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _registered_content(
    name: str, definition_json: str, effective_layer: str, owner_profile: str
) -> tuple[str, str, str, str]:
    """**登记内容**的规范化四元组 —— 幂等判据 = 这四项全同（顺序即列序）。"""
    return (name or "", definition_json or "{}", effective_layer or "", owner_profile or "")


# ── CRUD ─────────────────────────────────────────────────────────


def upsert(
    key: str,
    name: str,
    definition_json: str,
    *,
    created_by: str = "",
    effective_layer: str = "",
    owner_profile: str = "",
) -> int:
    """登记/更新一条业务线（幂等）· Register or update.

    - 首次登记 ⇒ ``version=1``，``created_at = updated_at = now``
    - **登记内容未变**（``name`` / ``definition_json`` / ``effective_layer`` /
      ``owner_profile`` 四项全同）⇒ **不写库、不递增**，原样返回当前版本
    - 内容有变 ⇒ ``version += 1``，``updated_at = now``，``created_at`` 保留

    ⚠️ **非单事务**：实现是同一连接上的 ``SELECT`` → ``INSERT``/``UPDATE`` 两段（显式
    ``commit``）。判据只在**同一进程内串行**时成立 —— 两个进程同时登记同一个 key，可能都
    读到「内容未变」（都写不进去）、或都读到旧值而各写一版。当前写入方（网关装载 /
    人工回写）是**低频且非并发**的，故按现状可接受；真要并发写，得并成一条
    ``INSERT … ON CONFLICT(key) DO UPDATE`` 或上 ``BEGIN IMMEDIATE``。
    **不要因为读起来像原子就以为它原子。**

    Returns:
        生效后的版本号。
    """
    k = (key or "").strip()
    if not k:
        raise ValueError("business_line_store.upsert: key 不能为空 · key must be non-empty")
    content = _registered_content(name, definition_json, effective_layer, owner_profile)
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute("SELECT * FROM business_lines WHERE key = ?", (k,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO business_lines "
                "(key, name, definition_json, version, created_by, created_at, updated_at, "
                " effective_layer, owner_profile) "
                "VALUES (?, ?, ?, 1, ?, datetime('now','localtime'), datetime('now','localtime'), ?, ?)",
                (k, content[0], content[1], created_by or "", content[2], content[3]),
            )
            conn.commit()
            return 1
        current = _registered_content(
            row["name"] or "",
            row["definition_json"] or "{}",
            row["effective_layer"] or "",
            row["owner_profile"] or "",
        )
        if current == content:
            return int(row["version"] or 1)  # 幂等：登记内容未变 ⇒ 不写库、不刷版本
        next_version = int(row["version"] or 1) + 1
        conn.execute(
            "UPDATE business_lines SET name = ?, definition_json = ?, version = ?, "
            "created_by = ?, updated_at = datetime('now','localtime'), "
            "effective_layer = ?, owner_profile = ? WHERE key = ?",
            (content[0], content[1], next_version, created_by or "", content[2], content[3], k),
        )
        conn.commit()
        return next_version
    finally:
        conn.close()


def _owner_of(layer: str) -> str:
    """归属 · Owner —— 生效层是**执行者专有**时给出该执行者，其余（含无层名）为空。

    L3 目录本身就是 ``$SHEPHERD_HOME/profiles/<id>/business_lines``（``paths`` 的出口，
    按**运行身份**解析），所以「专有的时候归属于谁」= 当前运行身份。从路径**反解** id 是
    另造一套解析，这里走 ``security.roles.current_profile_id`` 这**同一个**读取点
    （延迟导入：``security`` 包连带 approval / self_guard，模块级导入会给 ``flow``
    添一条易成环的依赖 —— 同 ``flow/business_line`` 的修法）。
    """
    if layer != LAYER_PROFILE:
        return ""
    from ..security.roles import current_profile_id

    return current_profile_id()


def register(
    definition: BusinessLine,
    *,
    created_by: str = "",
    effective_layer: str = "",
    owner_profile: str = "",
) -> int:
    """把一条**已加载的定义**登记进实体表（``to_dict`` 快照 + 幂等版本）。

    Args:
        definition: 已加载的定义（``load_all`` / ``load_definition`` 的产物）。
        created_by: 登记方（``CREATED_BY_LOAD`` = 装载自动登记；否则是人工确认人）。
        effective_layer: **生效层**（卡 A 的解析结果，本模块只登记它、不自己算）。
        owner_profile: **归属**（专有层的执行者；共享 / 内置为空）。

    Returns:
        生效后的版本号。
    """
    if not isinstance(definition, BusinessLine):
        raise TypeError("register 需要 BusinessLine · expected BusinessLine")
    return upsert(
        definition.key,
        definition.name,
        _dump_definition(definition.to_dict()),
        created_by=created_by,
        effective_layer=effective_layer,
        owner_profile=owner_profile,
    )


def register_all(*, dirs: Optional[Iterable[str]] = None, created_by: str = "") -> dict[str, int]:
    """把**分层加载**的全部定义登记进实体表，返回 ``key → 版本号``（幂等，可重复跑）。

    一次 :func:`~shepherd.flow.business_line.load_layered` 同时拿到定义与**出处**
    （``DefinitionSource``）⇒「生效层 / 归属」是解析结果的**直接产物**，不另算一份
    （设计 §三.2：表含生效层与归属；卡 A 是「生效层」的唯一事实来源）。
    """
    lines, sources = load_layered(dirs=dirs)
    out: dict[str, int] = {}
    for key, line in lines.items():
        layer = sources[key].layer if key in sources else ""
        out[key] = register(
            line,
            created_by=created_by,
            effective_layer=layer,
            owner_profile=_owner_of(layer),
        )
    return out


def get(key: str) -> Optional[BusinessLineRecord]:
    """按 key 读取登记行；不存在 ⇒ ``None``。"""
    _ensure_schema()
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM business_lines WHERE key = ?", ((key or "").strip(),)
        ).fetchone()
        return _row_to_record(row) if row is not None else None
    finally:
        conn.close()


def list_all() -> list[BusinessLineRecord]:
    """全部登记行（按 key 升序，确定性）。"""
    _ensure_schema()
    conn = _connect()
    try:
        rows = conn.execute("SELECT * FROM business_lines ORDER BY key").fetchall()
        return [_row_to_record(r) for r in rows]
    finally:
        conn.close()


def delete(key: str) -> bool:
    """删除登记行；返回是否确有删除。"""
    _ensure_schema()
    conn = _connect()
    try:
        cur = conn.execute("DELETE FROM business_lines WHERE key = ?", ((key or "").strip(),))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


# ── 诊断读方 · Diagnostic read side ──────────────────────────────
# 设计 §三.2：「登记 / 解析快照 —— 全层合一 …… 它的读方是**诊断与审计**：
# 某 key 生效的是哪层 / 哪版 / 什么指纹，一次查询答完」。
# 🔴 在此之前 ``get`` / ``list_all`` **无生产调用方**（只有测试）—— 表是**死存储**，
#    「生效层 / 归属」也就无从查。以下三个函数就是那条腿。


@dataclass(frozen=True)
class Diagnosis:
    """一条业务线的**现状** —— 「生效的是哪层 / 哪版 / 什么指纹」一次答完（设计 §三.2）。

    🔴 两个来源各出一半事实，**不混**：

    - 「生效层 / 出处」 = **仓库**的真相（``business_line.definition_sources``）
    - 「登记序号 / 快照」 = **本表**那一行（已登记过什么）

    因此 ``stale`` 只说明「表里的快照与当前定义不同步」，**不代表生效的定义有问题** ——
    权威永远是定义文件，表只是旁证。三种「缺一边」的故障都**照答并标出来**：
    「定义了没登记」「登记过但定义没了」「都在但不同步」。

    Attributes:
        key: 业务线 key。
        name: 显示名（定义优先，表兜底）。
        layer: 生效层标签（未定义 ⇒ 空）。
        path: 生效定义文件的物理路径（未定义 ⇒ 空）。
        version: 表里的**登记序号**（未登记 ⇒ ``None``）。
        rule_version: **定义集内容指纹**（= 事件与留痕里的 ``rule_version``）。
        owner_profile: 归属（专有层 = 该执行者；共享 / 内置 = 空）。
        created_by / created_at / updated_at: 登记留痕（未登记 ⇒ 空）。
        stale: 表里的快照 ≠ 当前定义（未登记 ⇒ ``None``）。
        available: 未知 key 时列出可用 key（诊断的意义就是当场能继续）。
    """

    key: str
    name: str = ""
    layer: str = ""
    path: str = ""
    version: Optional[int] = None
    rule_version: str = ""
    owner_profile: str = ""
    created_by: str = ""
    created_at: str = ""
    updated_at: str = ""
    stale: Optional[bool] = None
    available: tuple[str, ...] = ()

    @property
    def defined(self) -> bool:
        """仓库里有没有这条定义。"""
        return bool(self.path)

    @property
    def registered(self) -> bool:
        """表里有没有这一行。"""
        return self.version is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "name": self.name,
            "layer": self.layer,
            "path": self.path,
            "version": self.version,
            "rule_version": self.rule_version,
            "owner_profile": self.owner_profile,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "stale": self.stale,
            "defined": self.defined,
            "registered": self.registered,
        }

    def line(self) -> str:
        """一行可读现状（``print`` 级留痕 —— 同 ``trace_definition_override`` 的纪律）。"""
        head = (
            f"🔎 [business-line] 登记诊断 · registry diagnosis — key={self.key} "
            f"名称={self.name or '(无)'} 生效层={self.layer or '(无)'} "
            f"版本={self.version if self.registered else '(未登记)'} "
            f"指纹={self.rule_version or '(无)'} 归属={self.owner_profile or '(无)'} "
            f"登记方={self.created_by or '(无)'} 出处={self.path or '(无)'}"
        )
        if not self.defined and not self.registered:
            avail = f"，可用: {', '.join(self.available)}" if self.available else ""
            return f"{head}（未定义 · unknown key{avail}）"
        if not self.defined:
            return f"{head}（⚠️ 表里登记过，但仓库里已无这条定义 · registered but not defined）"
        if not self.registered:
            return f"{head}（⚠️ 有定义但**表里没有这一行** ⇒ 跑一次装载登记 · not registered）"
        if self.stale:
            return (
                f"{head}（⚠️ 表里的快照与当前定义**不同步** ⇒ 重新登记即可 —— "
                f"定义文件才是权威 · snapshot stale）"
            )
        return f"{head}（表与仓库同刻度 · in sync）"


def diagnose(key: str = "", *, dirs: Optional[Iterable[str]] = None) -> list[Diagnosis]:
    """``key → 现状``；空 key ⇒ **全部**（定义 ∪ 表里已登记的 key）。**只读**。

    键集取**两边并集**：只有一边有的 key 也照答（「定义了没登记」与「登记了但定义没了」
    是两种不同的故障，不能都显示成正常）。诊断**不写库、不登记、不改定义**。

    Args:
        key: 业务线 key；空 ⇒ 全部。
        dirs: 定义目录覆盖（缺省 = 分层解析 L3 > L2 > L1）。

    Returns:
        :class:`Diagnosis` 列表（``key`` 升序，确定性）。
    """
    k = (key or "").strip()
    lines, sources = load_layered(dirs=dirs)
    records = {rec.key: rec for rec in list_all()}
    rule_version = definitions_fingerprint(dirs=dirs)  # 定义集指纹：一次算、全体共用
    known = sorted(set(lines) | set(records))
    wanted = [k] if k else known
    out: list[Diagnosis] = []
    for one in wanted:
        line = lines.get(one)
        src = sources.get(one)
        rec = records.get(one)
        stale: Optional[bool] = None
        if rec is not None:
            stale = line is None or _dump_definition(line.to_dict()) != _dump_definition(
                rec.definition
            )
        out.append(
            Diagnosis(
                key=one,
                name=line.name if line is not None else (rec.name if rec is not None else ""),
                layer=src.layer if src is not None else "",
                path=src.path if src is not None else "",
                version=rec.version if rec is not None else None,
                rule_version=rule_version,
                owner_profile=rec.owner_profile if rec is not None else "",
                created_by=rec.created_by if rec is not None else "",
                created_at=rec.created_at if rec is not None else "",
                updated_at=rec.updated_at if rec is not None else "",
                stale=stale,
                available=tuple(known) if (line is None and rec is None) else (),
            )
        )
    return out


def report(key: str = "", *, dirs: Optional[Iterable[str]] = None) -> list[str]:
    """打印现状（**生产调用方用这个**）—— 一条 key 一行，返回实际打印的行。

    调用点：网关装载（``gateway/run_feishu._business_lines`` —— 登记完顺手答一次）与人工
    回写（``learning/business_line_analyzer.apply_suggestion`` —— 改完「现在生效的是哪层 /
    哪版」）。

    🔴 ``print`` 级而不是 ``logger.*``：本仓网关不调 ``logging.basicConfig``，只靠 logger
    的痕迹在生产（journald）里看不见（团队约定同 ``trace_definition_override`` /
    ``trace_review_outcome``）。返回打印的文本 ⇒ 测试直接断言它，不必去抓 stdout。
    """
    texts = [d.line() for d in diagnose(key, dirs=dirs)]
    for text in texts:
        print(text, flush=True)
    return texts


def main(argv: Optional[Sequence[str]] = None) -> int:
    """命令行诊断入口 · ``python -m shepherd.flow.business_line_store [key]``。

    无参数 ⇒ 全部 key；给了 key ⇒ 只答这一条。问了**不存在的 key** ⇒ 退出码 ``1``
    （「查无此物」不许报成成功 —— 否则脚本里 ``if python -m …; then`` 永远为真）。
    """
    args = [a for a in (sys.argv[1:] if argv is None else argv) if a.strip()]
    key = args[0] if args else ""
    records = diagnose(key)
    for record in records:
        print(record.line(), flush=True)
    if key and not any(r.defined or r.registered for r in records):
        return 1
    return 0


if __name__ == "__main__":  # pragma: no cover - 直接执行时的入口
    raise SystemExit(main())
