#!/usr/bin/env python3
"""adr.py — ADR 稳定 ID 工具（一文件一决策 · 校验 · 索引 · 迁移）。

只用 Python 标准库；无状态、无网络、无计数器文件。
子命令: next / new / check / index / dup / migrate / renumber
（也接受 `--next` 这类前缀别名写法）。

退出码: 0 通过；1 判错（check 有 [X]）；2 用法或环境错误。

Design: docs/design/adr-stable-id.md
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Mapping

ID_RE = re.compile(r"^ADR-([A-Z])([0-9]{3})$")
FILENAME_RE = re.compile(r"^ADR-([A-Z])([0-9]{3})-([a-z0-9]+(?:-[a-z0-9]+)*)\.md$")
SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
FIELD_RE = re.compile(r"^- \*\*([^*]+)\*\*(?:：|:)(.*)$")
STATUS_LINE_RE = re.compile(r"^(- \*\*Status\*\*(?:：|:))([A-Za-z]+)")
# `ADR-` 形状 token（含非法形状：小写 / 多字母 / 子编号）
ADR_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_.-])ADR-[A-Za-z0-9][A-Za-z0-9.]*")
H1_RE = re.compile(r"^# (ADR-[^\s:]+):\s?(.*)$")
LEGACY_HEAD_RE = re.compile(r"^## (\d{4}-\d{2}-\d{2}): (.*)$")
MD_LINK_RE = re.compile(r"\]\(([^)\n]*)\)")

STATUS_WORDS = ("proposed", "accepted", "superseded", "deprecated")
REQUIRED_FIELDS = ("ID", "Date", "Status", "Context", "Decision", "Consequences", "Related")
STRUCTURED_FIELDS = ("ID", "Supersedes", "Superseded by", "Related")
INDEX_START = "<!-- ADR-INDEX:START -->"
INDEX_END = "<!-- ADR-INDEX:END -->"

ADR_DIR = "docs/adr"
ADR_INDEX = "docs/ADR.md"
LEGACY_MAPPING = "docs/adr/legacy-mapping.md"
TOMBSTONES = "docs/adr/tombstones.md"

SLUG_MAX_LEN = 40
SLUG_MAX_SEGMENTS = 5
STEM_MAX_LEN = 60
SIZE_MAX_LINES = 120
SIZE_MAX_BYTES = 10 * 1024

TOMBSTONES_TEMPLATE = """# ADR 墓碑表（tombstones）

> 追加式：只允许在「`main` 上已存在的 ADR 文件被移除」时追加一行；正常流程不删
> （`deprecated` / `superseded` 都留在原地）。
> `next` 把墓碑计入候选；`check` 允许序号空洞**仅当**被墓碑覆盖。

| ID | 退役日期 | 原因 | 替代 |
|---|---|---|---|
"""

USAGE = """用法:
  python3 scripts/adr.py next
  python3 scripts/adr.py new <slug> [--title T] [--date YYYY-MM-DD]
  python3 scripts/adr.py check [--root DIR] [--staged] [--selftest]
  python3 scripts/adr.py index [--root DIR]
  python3 scripts/adr.py dup [--root DIR]
  python3 scripts/adr.py migrate --plan [--out PATH] [--root DIR]
  python3 scripts/adr.py migrate --apply --mapping PATH [--root DIR]
  python3 scripts/adr.py renumber <old-id> <new-id> [--root DIR]

退出码: 0 通过；1 判错（[X]）；2 用法或环境错误。
"""


class UsageError(Exception):
    """用法或环境错误（退出码 2）。"""


class CapacityExhausted(UsageError):
    """ID 容量用尽（Z999 已用）。"""


# ── ID 基础 ─────────────────────────────────────────────────────────────────

def parse_id(value: str):
    """`ADR-A001` → ('A', 1)；非法（含 A000）→ None。"""
    m = ID_RE.match(value or "")
    if not m:
        return None
    num = int(m.group(2))
    if num < 1:
        return None
    return (m.group(1), num)


def id_ordinal(letter: str, num: int) -> int:
    return (ord(letter) - 65) * 999 + num


def id_from_ordinal(n: int) -> str:
    letter = chr(65 + (n - 1) // 999)
    num = ((n - 1) % 999) + 1
    return f"ADR-{letter}{num:03d}"


def next_id_from(candidates: set) -> str:
    """目录 ∪ 墓碑里最大 (字母, 编号) + 1；空 → A001；Z999 用掉 → 容量用尽。"""
    if not candidates:
        return "ADR-A001"
    letter, num = max(candidates, key=lambda x: (x[0], x[1]))
    if num < 999:
        return f"ADR-{letter}{num + 1:03d}"
    if letter < "Z":
        return f"ADR-{chr(ord(letter) + 1)}001"
    raise CapacityExhausted("容量用尽（Z999）：不拓宽宽度、不回卷；另立新前缀设计")


def validate_slug(slug: str) -> str | None:
    """返回错误说明（合法返回 None）。"""
    if not slug:
        return "slug 为空"
    if not SLUG_RE.match(slug):
        return f"slug 不是小写 ASCII kebab：{slug!r}"
    if len(slug) > SLUG_MAX_LEN:
        return f"slug 超过 {SLUG_MAX_LEN} 字符（{len(slug)}）：{slug}"
    if len(slug.split("-")) > SLUG_MAX_SEGMENTS:
        return f"slug 超过 {SLUG_MAX_SEGMENTS} 段：{slug}"
    return None


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── ADR 文件解析 ────────────────────────────────────────────────────────────

@dataclass
class Field:
    key: str
    first: str
    lines: list = field(default_factory=list)

    @property
    def value(self) -> str:
        return "\n".join([self.first] + self.lines).strip("\n")

    def raw(self) -> str:
        return "\n".join([self.first] + self.lines)


@dataclass
class AdrFile:
    path: str
    text: str
    lines: list
    h1: str | None = None
    h1_id: str | None = None
    h1_title: str = ""
    fields: dict = field(default_factory=dict)
    field_order: list = field(default_factory=list)
    duplicate_fields: list = field(default_factory=list)
    extras: list = field(default_factory=list)
    filename_id: str | None = None
    slug: str | None = None

    def has(self, key: str) -> bool:
        return key in self.fields

    def value(self, key: str) -> str:
        f = self.fields.get(key)
        return f.value if f else ""


def parse_adr_file(path: str, text: str) -> AdrFile:
    raw_lines = text.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines.pop()
    af = AdrFile(path=path, text=text, lines=raw_lines)
    base = path.rsplit("/", 1)[-1]
    fm = FILENAME_RE.match(base)
    if fm:
        af.filename_id = f"ADR-{fm.group(1)}{fm.group(2)}"
        af.slug = fm.group(3)

    h1_idx = None
    for i, line in enumerate(raw_lines):
        if line.startswith("# "):
            af.h1 = line
            h1_idx = i
            break
    if af.h1 is not None:
        hm = H1_RE.match(af.h1)
        if hm:
            af.h1_id = hm.group(1)
            af.h1_title = hm.group(2).strip()
        else:
            af.h1_title = af.h1[2:].strip()

    start = (h1_idx + 1) if h1_idx is not None else 0
    cur: Field | None = None
    for line in raw_lines[start:]:
        m = FIELD_RE.match(line)
        if m:
            key = m.group(1).strip()
            if key in af.fields:
                af.duplicate_fields.append(key)
            fld = Field(key=key, first=m.group(2))
            af.fields[key] = fld
            af.field_order.append(key)
            cur = fld
        elif line.strip() == "":
            cur = None
        else:
            if cur is not None:
                cur.lines.append(line)
            else:
                af.extras.append(line)
    return af


def status_first_word(value: str) -> str:
    m = re.match(r"\s*([A-Za-z]+)", value or "")
    return m.group(1).lower() if m else ""


def _token_list(value: str) -> list:
    return [t for t in re.split(r"[\s,，、;；]+", (value or "").strip()) if t]


def _parse_date(value: str):
    v = (value or "").strip()
    if not DATE_RE.match(v):
        return None
    try:
        return _dt.date.fromisoformat(v)
    except ValueError:
        return None


def _norm_title(title: str) -> str:
    return "".join(ch for ch in title.casefold() if ch.isalnum())


def _body_hash(af: AdrFile) -> str:
    parts = [af.value(k).strip() for k in ("Context", "Decision", "Consequences")]
    return hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()


_INLINE_CODE_RE = re.compile(r"`[^`\n]*`")


def _has_todo_sentinel(text: str) -> bool:
    """`<TODO` 哨兵检测：忽略行内代码里的提及（规范文本里的 `<TODO` 不是未填哨兵）。"""
    stripped = _INLINE_CODE_RE.sub("", text)
    return "<TODO" in stripped


# ── 索引生成 / 提取 ─────────────────────────────────────────────────────────

def generate_index_block(adr_files: list) -> str:
    """按 (字母, 编号) 倒序生成索引块（含 START/END 标记）。"""
    rows = []
    for af in adr_files:
        eid = af.h1_id if parse_id(af.h1_id or "") else (af.filename_id or "")
        if not parse_id(eid):
            continue
        date = af.value("Date").strip()
        title = af.h1_title or ""
        st = status_first_word(af.value("Status"))
        sup = ""
        if st == "superseded":
            toks = _token_list(af.value("Superseded by"))
            if len(toks) == 1 and parse_id(toks[0]):
                sup = f" → {toks[0]}"
        rows.append({
            "id": eid,
            "ord": id_ordinal(*parse_id(eid)),
            "date": date,
            "title": title.replace("|", "\\|"),
            "status": f"{st}{sup}" if st else "",
            "path": af.path.rsplit("/", 1)[-1],
        })
    # 同日多条锚点：按 ID 升序编号（首条无后缀，第二条 -2 …）
    by_date: dict = {}
    for r in sorted(rows, key=lambda r: r["ord"]):
        seq = by_date.setdefault(r["date"], 0)
        seq += 1
        by_date[r["date"]] = seq
        r["anchor"] = f"d-{r['date']}" + ("" if seq == 1 else f"-{seq}")
    out = [INDEX_START, "| ID | 日期 | 标题 | 状态 |", "|---|---|---|---|"]
    for r in sorted(rows, key=lambda r: -r["ord"]):
        out.append(
            f"| [{r['id']}](adr/{r['path']}) | "
            f"<a id=\"{r['anchor']}\"></a>{r['date']} | "
            f"{r['title']} | {r['status']} |"
        )
    out.append(INDEX_END)
    return "\n".join(out)


def extract_index_block(text: str):
    """返回 (block_text, start, end)；缺标记返回 None。"""
    s = text.find(INDEX_START)
    if s < 0:
        return None
    e = text.find(INDEX_END, s)
    if e < 0:
        return None
    e += len(INDEX_END)
    return (text[s:e], s, e)


# ── check 内核（纯函数） ────────────────────────────────────────────────────

@dataclass
class Report:
    rows: list = field(default_factory=list)
    entries: int = 0

    def add(self, level: str, msg: str) -> None:
        self.rows.append((level, msg))

    @property
    def errors(self) -> list:
        return [m for lvl, m in self.rows if lvl == "X"]

    @property
    def exit_code(self) -> int:
        return 1 if self.errors else 0

    def render(self) -> str:
        out = []
        for lvl, msg in self.rows:
            tag = {"ok": "ok", "i": "i", "X": "X"}[lvl]
            out.append(f"  [{tag}] {msg}")
        out.append(f"ADR 记录 {self.entries} 条 · 规则 12 组")
        return "\n".join(out)


def _rule(report: Report, rid: str, ok_name: str, errors: list, infos: list = None, detail: str = "") -> None:
    if errors:
        for e in errors:
            report.add("X", f"{rid} {e}")
    else:
        report.add("ok", f"{rid} {ok_name}" + (f"：{detail}" if detail else ""))
    for i in (infos or []):
        report.add("i", f"{rid} {i}")


def _tombstone_rows(text: str):
    """返回 (rows, errors)；rows = [(lineno, id, date, reason, replacement, raw)]。"""
    rows, errors = [], []
    lines = text.split("\n")
    seen_table = False
    for lineno, line in enumerate(lines, 1):
        if not line.strip().startswith("|"):
            continue
        s = line.strip()
        cells = [c.strip() for c in s.strip("|").split("|")]
        if cells and cells[0] == "ID":
            seen_table = True
            continue
        if all(re.fullmatch(r":?-{2,}:?", c or "-") or c == "" for c in cells):
            continue
        if not seen_table:
            # 表格之前出现的 `|` 行不是墓碑表
            continue
        if len(cells) != 4:
            errors.append(f"tombstones 行格式非法（第 {lineno} 行，应为 4 列 ID | 退役日期 | 原因 | 替代）：{s}")
            continue
        rows.append((lineno, cells[0], cells[1], cells[2], cells[3], s))
    return rows, errors


def _collect_adr_files(files: Mapping) -> tuple:
    """分类 docs 树 → (adr_files, extra_paths, r1_errors)。"""
    adr_files, r1_errors, extra = [], [], []
    adr_paths = sorted(p for p in files if p == ADR_DIR or p.startswith(ADR_DIR + "/"))
    for p in adr_paths:
        rel = p[len(ADR_DIR) + 1:] if p.startswith(ADR_DIR + "/") else ""
        if rel == "legacy-mapping.md" or rel == "tombstones.md":
            continue
        base = rel.rsplit("/", 1)[-1] if "/" in rel else rel
        if "/" in rel or not base:
            r1_errors.append(f"R1 目录出现非白名单文件：{p}")
            extra.append(p)
            continue
        m = FILENAME_RE.match(base)
        if not m:
            if base.startswith("ADR-"):
                r1_errors.append(f"R1 文件名形状非法（应为 ADR-<字母><3 位>-<slug>.md）：{p}")
            else:
                r1_errors.append(f"R1 目录出现非白名单文件：{p}")
            extra.append(p)
            continue
        slug = m.group(3)
        if validate_slug(slug):
            r1_errors.append(f"R1 {validate_slug(slug)}：{p}")
        if len(base[:-3]) > STEM_MAX_LEN:
            r1_errors.append(f"R1 文件主干超过 {STEM_MAX_LEN} 字符（{len(base[:-3])}）：{p}")
        adr_files.append(parse_adr_file(p, files[p]))
    return adr_files, extra, r1_errors


def check_tree(files: Mapping) -> Report:
    """校验内核：只吃「路径 → 文本」。

    路径形如 `docs/adr/ADR-A001-<slug>.md`、`docs/adr/legacy-mapping.md`、
    `docs/adr/tombstones.md`、`docs/ADR.md`（其余路径忽略）。
    """
    report = Report()
    norm = {p.replace("\\", "/"): t for p, t in files.items()}
    adr_files, _extra, r1_errors = _collect_adr_files(norm)
    index_text = norm.get(ADR_INDEX)

    # 前置：未迁移 / 被误删（fail-closed）
    if not adr_files:
        report.add("X", "尚未迁移或被误删：docs/adr/ 下没有任何 ADR 文件")
        return report
    if index_text is None:
        report.add("X", "尚未迁移或被误删：缺 docs/ADR.md")
        return report
    if extract_index_block(index_text) is None:
        report.add("X", "尚未迁移或被误删：docs/ADR.md 缺索引标记（ADR-INDEX:START / END）")
        return report

    report.entries = len(adr_files)
    by_id: dict = {}
    for af in adr_files:
        eid = af.h1_id if parse_id(af.h1_id or "") else af.filename_id
        if eid and eid not in by_id:
            by_id[eid] = af

    # R1 目录白名单 + 文件名
    _rule(report, "R1", "目录白名单与文件名", r1_errors,
          detail=f"{len(adr_files)} 个 ADR 文件 + legacy-mapping.md / tombstones.md")

    # R2 ID 三处一致
    r2_errors = []
    for af in adr_files:
        fn_id = af.filename_id
        h1_id = af.h1_id if af.h1 else None
        raw_id = af.value("ID").strip() if af.has("ID") else None
        if af.h1 is None or not af.h1 or not H1_RE.match(af.h1):
            r2_errors.append(f"H1 不符合 '# ADR-<ID>: <标题>'：{af.path}")
        if raw_id is None or raw_id == "":
            r2_errors.append(f"缺 ID 字段：{af.path}")
        elif not parse_id(raw_id):
            r2_errors.append(f"ID 形状非法：{raw_id!r}（ID 字段，{af.path}）")
        if af.h1 and H1_RE.match(af.h1):
            vals = {"文件名": fn_id or "?", "H1": h1_id or "?", "ID 字段": raw_id or "?"}
            if len(set(vals.values())) != 1:
                r2_errors.append(
                    "ID 三处不一致：文件名={} H1={} ID 字段={}（{}）".format(
                        vals["文件名"], vals["H1"], vals["ID 字段"], af.path))
    _rule(report, "R2", "ID 三处一致（文件名 / H1 / ID 字段）", r2_errors)

    # R3 唯一性（同 ID / 归一化标题 / 正文哈希）
    r3_errors = []
    id_paths: dict = {}
    for af in adr_files:
        ids = set()
        for v in (af.filename_id, af.h1_id, af.value("ID").strip()):
            if parse_id(v or ""):
                ids.add(v)
        for i in ids:
            id_paths.setdefault(i, []).append(af.path)
    for i, paths in sorted(id_paths.items()):
        uniq = sorted(set(paths))
        if len(uniq) > 1:
            r3_errors.append("重复 ID：{} 出现在 {}".format(i, " 与 ".join(uniq)))
    title_map: dict = {}
    body_map: dict = {}
    for af in adr_files:
        t = _norm_title(af.h1_title)
        if t:
            title_map.setdefault(t, []).append(af)
        if af.has("Context") and af.has("Decision") and af.has("Consequences"):
            body_map.setdefault(_body_hash(af), []).append(af)
    for t, group in sorted(title_map.items()):
        if len(group) > 1:
            r3_errors.append("归一化标题重复：{}（{}）".format(
                "、".join(a.path for a in group), group[0].h1_title))
    for h, group in sorted(body_map.items()):
        if len(group) > 1:
            r3_errors.append("正文哈希重复（复制）：{} 的 Context+Decision+Consequences 相同".format(
                "、".join(a.path for a in group)))
    _rule(report, "R3", "唯一性：ID / 归一化标题 / 正文哈希无重复", r3_errors)

    # R4 必填字段 / Date / <TODO 哨兵
    r4_errors = []
    for af in adr_files:
        for key in REQUIRED_FIELDS:
            if not af.has(key):
                r4_errors.append(f"缺必填字段：{key}（{af.path}）")
        for dup in af.duplicate_fields:
            r4_errors.append(f"字段重复出现：{dup}（{af.path}）")
        date_raw = af.value("Date").strip()
        if af.has("Date") and _parse_date(date_raw) is None:
            r4_errors.append(f"Date 非法：{date_raw!r}（{af.path}）")
        if _has_todo_sentinel(af.text):
            r4_errors.append(f"残留 <TODO 哨兵：{af.path}")
    _rule(report, "R4", "必填字段齐全 / Date 合法 / 无 <TODO 残留", r4_errors)

    # R5 Status 首词 / superseded 必备 Superseded by
    r5_errors = []
    for af in adr_files:
        w = status_first_word(af.value("Status"))
        if w not in STATUS_WORDS:
            r5_errors.append("Status 首词非法：{!r}（{}）".format(w, af.path))
        if w == "superseded" and not af.has("Superseded by"):
            r5_errors.append("superseded 缺 Superseded by：{}".format(af.path))
    _rule(report, "R5", "Status 首词闭集；superseded 必有 Superseded by", r5_errors)

    # R6 取代链
    r6_errors = []
    visited_pairs = set()
    sup_by: dict = {}
    proposed_supersedes = []
    for af in adr_files:
        eid = af.h1_id if parse_id(af.h1_id or "") else af.filename_id
        if not parse_id(eid or ""):
            continue
        w = status_first_word(af.value("Status"))
        has_sb = af.has("Superseded by")
        if has_sb:
            toks = _token_list(af.value("Superseded by"))
            if len(toks) != 1 or not parse_id(toks[0]):
                r6_errors.append("Superseded by 必须恰一个合法 ID：{!r}（{}）".format(
                    af.value("Superseded by").strip(), af.path))
            else:
                sup_by[eid] = toks[0]
            if w != "superseded":
                r6_errors.append("Superseded by 存在但 Status 不是 superseded（{} 是 {!r}）".format(af.path, w))
        if af.has("Supersedes"):
            toks = _token_list(af.value("Supersedes"))
            if not toks or any(not parse_id(t) for t in toks):
                r6_errors.append("Supersedes 必须是 ID 列表：{!r}（{}）".format(
                    af.value("Supersedes").strip(), af.path))
            if w == "deprecated":
                r6_errors.append("Supersedes 仅允许在 accepted / superseded 出现（{} 是 {!r}）".format(af.path, w))
            elif w == "proposed":
                # 基线例外：proposed 条目可以取代 superseded/proposed 的旧条；
                # 只有「proposed 取代 accepted 决策」才判错。
                proposed_supersedes.append((eid, af, toks))
    for eid, af, toks in proposed_supersedes:
        for tgt in toks:
            t_af = by_id.get(tgt)
            if t_af is not None and status_first_word(t_af.value("Status")) == "accepted":
                r6_errors.append(
                    "Supersedes 出现在 proposed 条目且目标是 accepted（proposed 不能取代已接受的决策）：{} 取代 {}（{}）".format(
                        eid, tgt, af.path))
    for eid, tgt in sorted(sup_by.items()):
        if tgt == eid:
            r6_errors.append("取代链自指：{} → Superseded by {}".format(eid, tgt))
            continue
        if tgt not in by_id:
            r6_errors.append("取代目标不存在：{} 的 Superseded by 指向 {}（{}）".format(
                eid, tgt, by_id[eid].path))
            continue
        other = by_id[tgt]
        other_toks = _token_list(other.value("Supersedes")) if other.has("Supersedes") else []
        if eid not in other_toks:
            key = tuple(sorted((eid, tgt)))
            if ("sb", key) not in visited_pairs:
                visited_pairs.add(("sb", key))
                r6_errors.append(
                    "取代链单向（两侧）：{} 的 Superseded by 指向 {}，但 {} 的 Supersedes 未列出 {}".format(
                        eid, tgt, tgt, eid))
    for af in adr_files:
        eid = af.h1_id if parse_id(af.h1_id or "") else af.filename_id
        if not af.has("Supersedes") or not parse_id(eid or ""):
            continue
        for tgt in _token_list(af.value("Supersedes")):
            if not parse_id(tgt):
                continue
            if tgt == eid:
                r6_errors.append("取代链自指：{} 的 Supersedes 列出自己".format(eid))
                continue
            if tgt not in by_id:
                r6_errors.append("取代目标不存在：{} 的 Supersedes 指向 {}（{}）".format(eid, tgt, af.path))
                continue
            back_toks = _token_list(by_id[tgt].value("Superseded by")) if by_id[tgt].has("Superseded by") else []
            if back_toks != [eid]:
                key = tuple(sorted((eid, tgt)))
                if ("su", key) not in visited_pairs:
                    visited_pairs.add(("su", key))
                    r6_errors.append(
                        "取代链单向（两侧）：{} 的 Supersedes 列出 {}，但 {} 的 Superseded by 未指回 {}".format(
                            eid, tgt, tgt, eid))
    # 环
    for start_id in sorted(sup_by):
        seen, cur, trail = set(), start_id, []
        while cur in sup_by:
            if cur in seen:
                cycle = " → ".join(trail + [cur])
                r6_errors.append(f"取代链成环：{cycle}")
                break
            seen.add(cur)
            trail.append(cur)
            cur = sup_by[cur]
    _rule(report, "R6", "取代链：单向互指 / 无自指 / 无环 / 目标存在", r6_errors)

    # R7 结构化字段的 ADR token
    r7_errors = []
    for af in adr_files:
        for key in STRUCTURED_FIELDS:
            if not af.has(key):
                continue
            val = af.value(key)
            for m in ADR_TOKEN_RE.finditer(val):
                tok = m.group(0)
                if not parse_id(tok):
                    r7_errors.append("ID 形状非法：{!r}（{} 字段，{}）".format(tok, key, af.path))
                elif tok not in by_id:
                    r7_errors.append("引用不可解析：{}（{} 字段，{}）".format(tok, key, af.path))
    _rule(report, "R7", "结构化字段引用可解析、形状合法", r7_errors)

    # R11 tombstones（先算，R8 需要墓碑集合）
    r11_errors = []
    tomb_ids = set()
    tomb_text = norm.get(TOMBSTONES)
    if tomb_text is not None:
        rows, errs = _tombstone_rows(tomb_text)
        r11_errors.extend(errs)
        for _ln, tid, tdate, reason, repl, _raw in rows:
            if not parse_id(tid):
                r11_errors.append(f"墓碑 ID 形状非法：{tid!r}")
                continue
            tomb_ids.add(tid)
            if _parse_date(tdate) is None:
                r11_errors.append(f"墓碑退役日期非法：{tdate!r}（{tid}）")
            if not reason.strip():
                r11_errors.append(f"墓碑缺原因：{tid}")
            if repl.strip() not in ("—", "-", "无", "") and not parse_id(repl.strip()):
                r11_errors.append(f"墓碑替代列既不是 ID 也不是「—」：{repl!r}（{tid}）")
            if tid in by_id:
                r11_errors.append(f"墓碑 ID 被复用：{tid} 同时存在 ADR 文件 {by_id[tid].path}")
    else:
        r11_errors.append("缺 docs/adr/tombstones.md（迁移产物应含空墓碑表）")

    # R8 序号连续（空洞仅可由墓碑补齐）
    r8_errors = []
    present_ords = {}
    for eid in by_id:
        p = parse_id(eid)
        present_ords[id_ordinal(*p)] = eid
    tomb_ords = set()
    for tid in tomb_ids:
        p = parse_id(tid)
        if p:
            tomb_ords.add(id_ordinal(*p))
    if present_ords:
        max_ord = max(set(present_ords) | tomb_ords)
        for n in range(1, max_ord + 1):
            if n in present_ords or n in tomb_ords:
                continue
            r8_errors.append(
                "缺号：{}（无墓碑覆盖；跑 python3 scripts/adr.py next 复核；不要手改序号）".format(
                    id_from_ordinal(n)))
    _rule(report, "R8", "序号连续（A001 起、无空洞，空洞须墓碑覆盖）", r8_errors,
          detail=f"{id_from_ordinal(1)} … {id_from_ordinal(max(present_ords) if present_ords else 1)}")

    # R9 ID 升序 ⇒ Date 非递减
    r9_errors = []
    dated = []
    for eid in by_id:
        p = parse_id(eid)
        d = _parse_date(by_id[eid].value("Date").strip())
        if p and d:
            dated.append((id_ordinal(*p), eid, d, by_id[eid].path))
    dated.sort()
    for i in range(1, len(dated)):
        prev, cur = dated[i - 1], dated[i]
        if cur[2] < prev[2]:
            r9_errors.append("日期倒挂：{}（{}）排在 {}（{}）之后却日期更早".format(
                cur[1], cur[2].isoformat(), prev[1], prev[2].isoformat()))
    _rule(report, "R9", "ID 升序 ⇒ Date 非递减", r9_errors)

    # R10 索引逐字节一致 + 索引链接可解析
    r10_errors = []
    block = extract_index_block(index_text)
    expected = generate_index_block(adr_files)
    if block is not None and block[0] != expected:
        r10_errors.append("索引过期：与 python3 scripts/adr.py index 输出不一致（跑 python3 scripts/adr.py index 重生成）")
    if block is not None:
        for m in MD_LINK_RE.finditer(block[0]):
            tgt = m.group(1).strip()
            if not tgt or tgt.startswith(("#", "http://", "https://", "mailto:")):
                continue
            path_part = tgt.split("#", 1)[0]
            resolved = "docs/" + path_part if not path_part.startswith("/") else path_part.lstrip("/")
            if resolved not in norm:
                r10_errors.append(f"索引链接不可解析：{tgt}")
    _rule(report, "R10", "索引与 adr.py index 输出逐字节一致、链接可解析", r10_errors)

    _rule(report, "R11", "tombstones 格式合法、墓碑不被复用", r11_errors,
          detail=f"{len(tomb_ids)} 条墓碑")

    # R12 规模提示（仅 [i]）
    r12_infos = []
    for af in adr_files:
        n_lines = len(af.text.splitlines())
        n_bytes = len(af.text.encode("utf-8"))
        if n_lines > SIZE_MAX_LINES or n_bytes > SIZE_MAX_BYTES:
            r12_infos.append(
                "{} 已超规模（{} 行 / {} 字节 > {} 行或 10 KB）：优先整条取代（新 ID + 旧条 Status: superseded）；"
                "不要加子编号、不要拆成 ADR-A001-1.md".format(
                    af.path.rsplit("/", 1)[-1], n_lines, n_bytes, SIZE_MAX_LINES))
    if r12_infos:
        for msg in r12_infos:
            report.add("i", f"R12 {msg}")
    else:
        report.add("ok", "R12 规模提示（> 120 行或 > 10 KB 仅提示，不判错）：无超限条目")
    return report


# ── 目录 / index 视图读取 ───────────────────────────────────────────────────

def read_tree(root) -> dict:
    root = Path(root)
    files: dict = {}
    adr_dir = root / ADR_DIR
    if adr_dir.is_dir():
        for p in sorted(adr_dir.rglob("*")):
            if p.is_file():
                rel = p.relative_to(root).as_posix()
                try:
                    files[rel] = p.read_text(encoding="utf-8")
                except (UnicodeDecodeError, OSError):
                    files[rel] = p.read_bytes().decode("utf-8", "replace")
    idx = root / ADR_INDEX
    if idx.is_file():
        files[ADR_INDEX] = idx.read_text(encoding="utf-8")
    return files


def read_staged_tree(root) -> dict:
    root = str(root)
    r = subprocess.run(["git", "-C", root, "ls-files", "-z", "--", ADR_DIR, ADR_INDEX],
                       capture_output=True)
    if r.returncode != 0:
        raise UsageError("git ls-files 失败：" + r.stderr.decode("utf-8", "replace").strip())
    paths = [p for p in r.stdout.decode("utf-8", "replace").split("\0") if p]
    files: dict = {}
    for p in paths:
        s = subprocess.run(["git", "-C", root, "show", f":{p}"], capture_output=True)
        if s.returncode != 0:
            raise UsageError(f"git show :{p} 失败：" + s.stderr.decode("utf-8", "replace").strip())
        files[p] = s.stdout.decode("utf-8", "replace")
    return files


def _entry_candidates(root: Path):
    """目录 ∪ 墓碑 的 (letter, num) 集合。"""
    cands = set()
    adr_dir = root / ADR_DIR
    if adr_dir.is_dir():
        for p in adr_dir.iterdir():
            if p.is_file():
                m = re.match(r"^ADR-([A-Z])([0-9]{3})", p.name)
                if m and int(m.group(2)) >= 1:
                    cands.add((m.group(1), int(m.group(2))))
    tomb = root / TOMBSTONES
    if tomb.is_file():
        rows, _ = _tombstone_rows(tomb.read_text(encoding="utf-8"))
        for _ln, tid, *_ in rows:
            p = parse_id(tid)
            if p:
                cands.add(p)
    return cands


def _adr_files_from_root(root: Path) -> list:
    files = read_tree(root)
    adr_files, _extra, _errs = _collect_adr_files(files)
    return adr_files


# ── 子命令 ──────────────────────────────────────────────────────────────────

def cmd_next(root) -> int:
    nid = next_id_from(_entry_candidates(Path(root)))
    print(nid)
    return 0


def cmd_new(root, slug: str, title: str | None, date_s: str | None) -> int:
    root = Path(root)
    err = validate_slug(slug)
    if err:
        raise UsageError(err)
    adr_dir = root / ADR_DIR
    if not adr_dir.is_dir():
        raise UsageError("尚未迁移：docs/adr/ 不存在")
    existing = [p.name for p in adr_dir.glob("ADR-*.md")]
    if any(SLUG_RE.match(slug) and n.endswith(f"-{slug}.md") for n in existing):
        raise UsageError(f"slug 已存在：{slug}")
    today = _dt.date.today().isoformat()
    if date_s is not None:
        if not DATE_RE.match(date_s) or date_s != today:
            raise UsageError(f"--date 只接受今天（{today}），拒绝回填日期：{date_s}")
        date_s = today
    date = today
    nid = next_id_from(_entry_candidates(root))
    num = parse_id(nid)
    stem = f"{nid}-{slug}"
    if len(stem) > STEM_MAX_LEN:
        raise UsageError(f"文件主干超过 {STEM_MAX_LEN} 字符：{stem}（{len(stem)}）")
    title_txt = title.strip() if title and title.strip() else "<TODO: 标题>"
    content = "\n".join([
        f"# {nid}: {title_txt}",
        "",
        f"- **ID**：{nid}",
        f"- **Date**：{date}",
        "- **Status**：proposed",
        "- **Related**：",
        "",
        "- **Context**：<TODO: Context>",
        "- **Decision**：<TODO: Decision>",
        "- **Consequences**：<TODO: Consequences>",
    ]) + "\n"
    out = adr_dir / f"{stem}.md"
    out.write_text(content, encoding="utf-8")
    print(f"已创建 {ADR_DIR}/{stem}.md（{nid}，Date {date}）")
    print("下一步：填 Context / Decision / Consequences → python3 scripts/adr.py index → python3 scripts/adr.py check")
    return 0


def cmd_index(root) -> int:
    root = Path(root)
    idx = root / ADR_INDEX
    if not idx.is_file():
        raise UsageError("缺 docs/ADR.md")
    text = idx.read_text(encoding="utf-8")
    block = extract_index_block(text)
    if block is None:
        raise UsageError("docs/ADR.md 缺索引标记（ADR-INDEX:START / END）")
    adr_dir = root / ADR_DIR
    if not adr_dir.is_dir():
        raise UsageError("尚未迁移：docs/adr/ 不存在")
    adr_files = _adr_files_from_root(root)
    new_block = generate_index_block(adr_files)
    old_block, s, e = block
    if old_block == new_block:
        print(f"索引已是最新（{len(adr_files)} 条），零改动")
        return 0
    idx.write_text(text[:s] + new_block + text[e:], encoding="utf-8")
    print(f"已更新 docs/ADR.md 索引（{len(adr_files)} 条）")
    return 0


def cmd_check(root, staged: bool = False) -> int:
    root = Path(root)
    if staged:
        files = read_staged_tree(root)
    else:
        files = read_tree(root)
    report = check_tree(files)
    print(report.render())
    return report.exit_code


def _tokens_for_jaccard(text: str) -> set:
    low = (text or "").casefold()
    toks = set(re.findall(r"[a-z0-9_]+", low))
    cjk = re.findall(r"[\u4e00-\u9fff]", low)
    if len(cjk) == 1:
        toks.add(cjk[0])
    for a, b in zip(cjk, cjk[1:]):
        toks.add(a + b)
    return toks


def _jaccard(a: set, b: set) -> float:
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def cmd_dup(root) -> int:
    root = Path(root)
    adr_files = _adr_files_from_root(root)
    entries = []
    for af in adr_files:
        if not parse_id(af.h1_id or "") and not parse_id(af.filename_id or ""):
            continue
        ctx = af.value("Context")
        first_para = ctx.split("\n\n", 1)[0].strip() if ctx else ""
        entries.append((af.h1_id or af.filename_id, af.h1_title, first_para))
    print("近似重复报告（阈值 0.8，只报告不改退出码）")
    found = 0
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            a, b = entries[i], entries[j]
            ts = _jaccard(_tokens_for_jaccard(a[1]), _tokens_for_jaccard(b[1]))
            cs = _jaccard(_tokens_for_jaccard(a[2]), _tokens_for_jaccard(b[2]))
            if ts >= 0.8:
                found += 1
                print(f"  标题近似：{a[0]} ↔ {b[0]}  Jaccard={ts:.2f}")
                print(f"    「{a[1]}」/「{b[1]}」")
                print("    建议：如果是同一条决策的改写，应整条取代旧条（新 ID + 旧条 Status: superseded），而不是新写一条")
            if cs >= 0.8:
                found += 1
                print(f"  Context 首段近似：{a[0]} ↔ {b[0]}  Jaccard={cs:.2f}")
                print("    建议：若为同一决策的改写，整条取代旧条而不是新写一条")
    if not found:
        print("  未发现近似重复")
    return 0


def cmd_renumber(root, old: str, new: str) -> int:
    root = Path(root)
    if not parse_id(old) or not parse_id(new):
        raise UsageError(f"ID 形状非法：{old!r} / {new!r}")
    if old == new:
        raise UsageError("新旧 ID 相同")
    adr_dir = root / ADR_DIR
    if not adr_dir.is_dir():
        raise UsageError("尚未迁移：docs/adr/ 不存在")
    src = None
    for p in sorted(adr_dir.glob("ADR-*.md")):
        if p.name.startswith(old + "-"):
            src = p
            break
    if src is None:
        raise UsageError(f"找不到 {old} 的 ADR 文件")
    # 已上 main 的 ID 不可改号
    r = subprocess.run(["git", "-C", str(root), "ls-tree", "-r", "--name-only", "origin/main",
                        "--", ADR_DIR], capture_output=True)
    if r.returncode != 0:
        raise UsageError("无法核对 origin/main（git ls-tree 失败）：" + r.stderr.decode("utf-8", "replace").strip())
    for line in r.stdout.decode("utf-8", "replace").splitlines():
        if line.rsplit("/", 1)[-1].startswith(old + "-"):
            raise UsageError(f"已上 main 的 ID 不可改号：{old}")
    # 目标号必须空闲（文件 + 墓碑）
    if any(p.name.startswith(new + "-") for p in adr_dir.glob("ADR-*.md")):
        raise UsageError(f"目标 ID 已存在：{new}")
    cands = _entry_candidates(root)
    if parse_id(new) in cands:
        raise UsageError(f"目标 ID 已用（目录或墓碑）：{new}")
    new_name = new + src.name[len(old):]
    token_re = re.compile(r"(?<![A-Za-z0-9.-])" + re.escape(old) + r"(?![A-Za-z0-9])")
    new_text = token_re.sub(new, src.read_text(encoding="utf-8"))
    # 同分支内的引用（docs/adr/*.md + docs/ADR.md）
    changed = []
    for p in sorted(list(adr_dir.glob("*.md")) + [root / ADR_INDEX]):
        if not p.is_file():
            continue
        t = p.read_text(encoding="utf-8")
        nt = token_re.sub(new, t)
        if p == src:
            nt = new_text
        if nt != t:
            p.write_text(nt, encoding="utf-8")
            changed.append(p.relative_to(root).as_posix())
    src.rename(src.with_name(new_name))
    changed.append(f"{ADR_DIR}/{new_name}（重命名）")
    idx = root / ADR_INDEX
    if idx.is_file() and extract_index_block(idx.read_text(encoding="utf-8")):
        cmd_index(root)
    print(f"已改号：{old} → {new}")
    for c in sorted(set(changed)):
        print(f"  · {c}")
    return 0


# ── migrate ─────────────────────────────────────────────────────────────────

@dataclass
class LegacyEntry:
    idx: int
    date: str
    title: str
    lines: list


def parse_legacy_source(text: str) -> list:
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    matches = []
    for i, line in enumerate(lines):
        m = LEGACY_HEAD_RE.match(line)
        if m:
            matches.append((i, m))
    entries = []
    for k, (ln, m) in enumerate(matches):
        end = matches[k + 1][0] if k + 1 < len(matches) else len(lines)
        body = lines[ln + 1:end]
        while body and (body[-1].strip() == "" or body[-1].strip() == "---"):
            body.pop()
        entries.append(LegacyEntry(k, m.group(1), m.group(2), body))
    return entries


def _extract_section(text: str, heading: str) -> str:
    lines = text.split("\n")
    start = None
    for i, line in enumerate(lines):
        if line.strip() == heading:
            start = i
            break
    if start is None:
        return ""
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].startswith("## "):
            end = j
            break
    chunk = lines[start:end]
    while chunk and chunk[-1].strip() == "":
        chunk.pop()
    return "\n".join(chunk)


def _split_table_row(line: str):
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, cur = [], []
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("|")
            i += 2
            continue
        if ch == "|":
            cells.append("".join(cur).strip())
            cur = []
            i += 1
            continue
        cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _escape_cell(s: str) -> str:
    return s.replace("|", "\\|").replace("\n", " ")


def _is_table_row(line: str) -> bool:
    return line.strip().startswith("|")


def _is_sep_row(line: str) -> bool:
    s = line.strip()
    if not s.startswith("|"):
        return False
    cells = _split_table_row(s)
    return bool(cells) and all(re.fullmatch(r":?-{2,}:?", c) or c == "" for c in cells)


def _status_citation(status_value: str) -> str:
    one_line = " ".join(status_value.split())
    m = re.search(r"superseded\s+by\s*(?:(\d{4}-\d{2}-\d{2})\s*)?「([^」]+)」", one_line)
    if not m:
        m = re.search(r"(?:(\d{4}-\d{2}-\d{2})\s*)?「([^」]+)」", one_line)
    if m:
        d, t = m.group(1), m.group(2)
        return f"被引标题「{t}」" + (f"（{d}）" if d else "")
    m2 = re.search(r"`([A-Za-z0-9_./-]+\.md)`", one_line)
    if m2:
        return f"引设计文档 `{m2.group(1)}`"
    return "（人判：见 Status note）"


def _needs_resolution(status_value: str) -> bool:
    w = status_first_word(status_value)
    return w == "superseded" or "取代" in status_value or "superseded" in status_value


def _legacy_meta(entries: list):
    order = sorted(range(len(entries)), key=lambda i: (entries[i].date, -entries[i].idx))
    assigned = {}
    for n, i in enumerate(order, 1):
        assigned[i] = id_from_ordinal(n)
    return assigned


def plan_mapping(source_text: str) -> str:
    entries = parse_legacy_source(source_text)
    if not entries:
        raise UsageError("docs/ADR.md 里找不到 `## YYYY-MM-DD: 标题` 条目（尚未迁移？）")
    for e in entries:
        for ln in e.lines:
            if ln.startswith("###"):
                raise UsageError(f"条目含 ### 子标题，无法自动迁移：{e.date}「{e.title}」")
    assigned = _legacy_meta(entries)
    by_id = sorted((assigned[i], entries[i]) for i in assigned)
    dates = sorted(e.date for e in entries)
    sha = sha256_text(source_text)
    out = [
        "# ADR 旧条目迁移映射（legacy-mapping）",
        "",
        "> 由迁移脚本一次生成、之后**冻结只读**：不随新条目更新。新条目只在 [docs/ADR.md](../ADR.md) 的索引里；查旧条目 → 本表。",
        "",
        f"- **源快照**：`docs/ADR.md` 迁移前 sha256 = `{sha}`",
        f"- **条目数**：{len(entries)}",
        f"- **日期区间**：{dates[0]} … {dates[-1]}",
        "- **排序规则**：`key = (Date ASC, 原文件块序号 DESC)`（最老优先；同日里位置越靠下 = 写得越早）",
        "- **slug 规则**：小写 ASCII kebab、1–5 段、≤ 40 字符；目录内唯一；迁移时逐条填入，重跑按本表输出、不重算",
        "- **生成方式**：由 `scripts/adr.py migrate --plan` 产出模板，人工补齐 slug 与取代解析表，再 `migrate --apply` 一次写盘；此后只读",
        "",
        "| ID | 日期 | 原标题 | slug |",
        "|---|---|---|---|",
    ]
    for eid, e in by_id:
        out.append(f"| {eid} | {e.date} | {_escape_cell(e.title)} |  |")
    out += [
        "",
        "## 取代解析表",
        "",
        "逐行「旧条 → Status 首词 → 目标 ID → 依据」。`superseded` 的旧条填**整条取代**它的目标 ID（`Superseded by` 机器字段 + 目标条 `Supersedes`）；`accepted` / `proposed` 的旧条是**部分取代**（只写在 note 里）——填 note 指向的 ADR ID（记进该条 `Related`），指向设计文档则填 `—`。工具不猜，由人填。",
        "",
        "| 旧条 ID | Status 首词 | 目标 ID | 依据 |",
        "|---|---|---|---|",
    ]
    for eid, e in by_id:
        af = _parse_entry_as_adr(eid, e)
        st = af.value("Status")
        if _needs_resolution(st):
            out.append(f"| {eid} | {status_first_word(st)} |  | {_escape_cell(_status_citation(st))} |")
    return "\n".join(out) + "\n"


@dataclass
class MappingRow:
    id: str
    date: str
    title: str
    slug: str


@dataclass
class ResolutionRow:
    old: str
    first_word: str
    target: str
    evidence: str


@dataclass
class MappingMeta:
    sha256: str
    count: int
    rows: list
    resolutions: list


def _parse_table_after(lines: list, header_cells: list):
    """在 lines 里找到表头与 header_cells 一致的表格，返回数据行 cells 列表。"""
    start = None
    for i, line in enumerate(lines):
        if not _is_table_row(line):
            continue
        cells = _split_table_row(line)
        if cells == header_cells:
            start = i
            break
    if start is None:
        return []
    rows = []
    for line in lines[start + 1:]:
        if not _is_table_row(line):
            break
        if _is_sep_row(line):
            continue
        rows.append(_split_table_row(line))
    return rows


def parse_mapping(text: str) -> MappingMeta:
    m = re.search(r"sha256\s*=\s*`?([0-9a-f]{64})`?", text)
    if not m:
        raise UsageError("mapping 头部缺「源快照 sha256」")
    sha = m.group(1)
    m2 = re.search(r"条目数\*\*[：:]\s*(\d+)", text)
    if not m2:
        raise UsageError("mapping 头部缺「条目数」")
    count = int(m2.group(1))
    lines = text.split("\n")
    rows = []
    for cells in _parse_table_after(lines, ["ID", "日期", "原标题", "slug"]):
        if len(cells) < 4:
            raise UsageError(f"mapping 主表行格式非法：{cells}")
        rows.append(MappingRow(cells[0], cells[1], cells[2], cells[3]))
    res = []
    for cells in _parse_table_after(lines, ["旧条 ID", "Status 首词", "目标 ID", "依据"]):
        if len(cells) < 4:
            raise UsageError(f"mapping 取代解析表行格式非法：{cells}")
        res.append(ResolutionRow(cells[0], cells[1], cells[2], cells[3]))
    return MappingMeta(sha, count, rows, res)


def _parse_entry_as_adr(eid: str, e: LegacyEntry) -> AdrFile:
    """把旧条目块按新文件的解析方式读一遍（只读 Status 等字段）。"""
    text = "# {}\n{}".format(eid, "\n".join(e.lines))
    return parse_adr_file(f"{ADR_DIR}/_legacy_.md", text)


def _normalize_status_value(value: str) -> str:
    """首词归一：`superseded by …「…」（note）` → `superseded（note）`；其余原样。"""
    w = status_first_word(value)
    if w == "superseded":
        idx = -1
        for ch in ("（", "("):
            p = value.find(ch)
            if p >= 0 and (idx < 0 or p < idx):
                idx = p
        if idx >= 0:
            return "superseded" + value[idx:].rstrip()
        return "superseded"
    return value


def _rewrite_links(text: str) -> str:
    """相对链接统加一级 `../`（条目从 docs/ 移到 docs/adr/）。"""

    def repl(m: re.Match) -> str:
        tgt = m.group(1)
        stripped = tgt.strip()
        if not stripped or stripped.startswith(("#", "http://", "https://", "mailto:", "tel:", "ftp://")):
            return m.group(0)
        if stripped.startswith("/"):
            return m.group(0)
        if stripped.startswith("../"):
            new_tgt = "../" + stripped
        else:
            new_tgt = "../" + stripped
        return "](" + new_tgt + ")"

    return MD_LINK_RE.sub(repl, text)


def _split_segments(lines: list) -> list:
    segs = []
    for line in lines:
        if FIELD_RE.match(line):
            segs.append({"kind": "field", "key": FIELD_RE.match(line).group(1).strip(), "lines": [line]})
        elif line.strip() == "":
            segs.append({"kind": "blank", "lines": [line]})
        else:
            if segs and segs[-1]["kind"] == "field":
                segs[-1]["lines"].append(line)
            else:
                segs.append({"kind": "raw", "lines": [line]})
    return segs


def transform_entry(e: LegacyEntry, aid: str, superseded_by: str | None,
                    supersedes: list, related_add: list) -> str:
    segs = _split_segments(e.lines)
    body = []
    for si, seg in enumerate(segs):
        if seg["kind"] == "blank":
            if si == 0:
                continue  # 标题后的空行由 ID / Date 行取代
            body.append("")
            continue
        if seg["kind"] == "raw":
            if not body or body[-1].strip() != "":
                body.append("")
            body.append(_rewrite_links("\n".join(seg["lines"])))
            continue
        key = seg["key"]
        lines = list(seg["lines"])
        if key == "Status":
            new_first = None
            for li, ln in enumerate(lines):
                mm = STATUS_LINE_RE.match(ln)
                if mm:
                    old_val = ln[mm.end(2):]
                    norm = _normalize_status_value(mm.group(2) + old_val)
                    new_line = mm.group(1) + norm
                    lines[li] = new_line
                    break
            out_lines = [_rewrite_links(x) for x in lines]
            out_lines.append(f"- **Superseded by**：{superseded_by}") if superseded_by else None
            if supersedes:
                out_lines.append("- **Supersedes**：" + ", ".join(supersedes))
            body.extend(out_lines)
            continue
        if key == "相关":
            lines[0] = re.sub(r"^(- \*\*相关\*\*)(?:：|:)", r"- **Related**：", lines[0], count=1)
            lines = [_rewrite_links(x) for x in lines]
            if related_add:
                lines[-1] = lines[-1] + "、" + "、".join(related_add)
            body.extend(lines)
            continue
        body.extend(_rewrite_links("\n".join(lines)).split("\n"))
    out = [f"# {aid}: {e.title}", "", f"- **ID**：{aid}", f"- **Date**：{e.date}"]
    out.extend(body)
    while out and out[-1].strip() == "":
        out.pop()
    return "\n".join(out) + "\n"


def _new_adr_index_doc(source_text: str, index_block: str) -> str:
    head = []
    lines = source_text.split("\n")
    for line in lines:
        if line.strip() == "## 格式":
            break
        head.append(line)
    while head and head[-1].strip() == "":
        head.pop()
    return "\n".join(head + ["", "## 索引", "", index_block]) + "\n"


def _expected_artifacts(source_text: str, meta: MappingMeta, mapping_text: str):
    """(source, mapping) → 全部产物（纯函数）。"""
    entries = parse_legacy_source(source_text)
    if len(entries) != meta.count:
        raise UsageError(f"源快照条目数 {len(entries)} 与 mapping 条目数 {meta.count} 不一致")
    if len(meta.rows) != meta.count:
        raise UsageError(f"mapping 主表行数 {len(meta.rows)} 与条目数 {meta.count} 不一致")
    # ID 序号连续 & 升序
    for i, row in enumerate(meta.rows, 1):
        if row.id != id_from_ordinal(i):
            raise UsageError(f"mapping 主表第 {i} 行 ID 不是 {id_from_ordinal(i)}：{row.id}")
    # slug 合法且唯一
    slugs = set()
    for row in meta.rows:
        err = validate_slug(row.slug)
        if err:
            raise UsageError(f"mapping 第 {row.id} 行 slug 非法：{err}")
        if row.slug in slugs:
            raise UsageError(f"mapping slug 重复：{row.slug}")
        slugs.add(row.slug)
        stem = f"{row.id}-{row.slug}"
        if len(stem) > STEM_MAX_LEN:
            raise UsageError(f"文件主干超过 {STEM_MAX_LEN} 字符：{stem}")
    assigned = _legacy_meta(entries)
    entry_by_id = {assigned[i]: entries[i] for i in assigned}
    for row in meta.rows:
        e = entry_by_id[row.id]
        if e.date != row.date:
            raise UsageError(f"mapping 第 {row.id} 行日期 {row.date} 与源快照 {e.date} 不一致")
        if e.title != row.title:
            raise UsageError(f"mapping 第 {row.id} 行标题与源快照不一致：{row.title!r} ≠ {e.title!r}")
        for ln in e.lines:
            if ln.startswith("###"):
                raise UsageError(f"条目含 ### 子标题，无法自动迁移：{row.id}")
        af = _parse_entry_as_adr(row.id, e)
        for key in ("Status", "Context", "Decision", "Consequences", "相关"):
            if not af.has(key):
                raise UsageError(f"源条目 {row.id} 缺字段：{key}（{row.date}「{row.title}」）")
        if af.duplicate_fields:
            raise UsageError(f"源条目 {row.id} 有重复字段：{af.duplicate_fields}")
    # 解析表
    all_ids = {r.id for r in meta.rows}
    res_by_old = {}
    for r in meta.resolutions:
        if r.old not in all_ids:
            raise UsageError(f"取代解析表的旧条 ID 不在主表：{r.old}")
        if r.old in res_by_old:
            raise UsageError(f"取代解析表里旧条重复：{r.old}")
        af = _parse_entry_as_adr(r.old, entry_by_id[r.old])
        actual_w = status_first_word(af.value("Status"))
        if r.first_word != actual_w:
            raise UsageError(f"取代解析表 {r.old} 的 Status 首词 {r.first_word!r} 与源条目 {actual_w!r} 不一致")
        res_by_old[r.old] = r
    need = set()
    for row in meta.rows:
        af = _parse_entry_as_adr(row.id, entry_by_id[row.id])
        if _needs_resolution(af.value("Status")):
            need.add(row.id)
    missing = sorted(need - set(res_by_old))
    if missing:
        raise UsageError("取代解析表不完整，缺：" + "、".join(missing))
    superseded_by: dict = {}
    supersedes_add: dict = {}
    related_add: dict = {}
    for row in meta.rows:
        r = res_by_old.get(row.id)
        if r is None:
            continue
        tgt = r.target.strip()
        if r.first_word == "superseded":
            if not parse_id(tgt) or tgt not in all_ids:
                raise UsageError(f"取代解析表 {row.id}（superseded）的目标 ID 非法或不存在：{tgt!r}")
            if tgt == row.id:
                raise UsageError(f"取代解析表 {row.id} 自指")
            superseded_by[row.id] = tgt
            supersedes_add.setdefault(tgt, []).append(row.id)
        else:
            if tgt in ("", "—", "-"):
                continue
            if not parse_id(tgt) or tgt not in all_ids:
                raise UsageError(f"取代解析表 {row.id} 的目标 ID 非法或不存在：{tgt!r}")
            related_add.setdefault(row.id, []).append(tgt)
    artifacts = {}
    for row in meta.rows:
        content = transform_entry(
            entry_by_id[row.id], row.id,
            superseded_by.get(row.id),
            supersedes_add.get(row.id, []),
            related_add.get(row.id, []),
        )
        artifacts[f"{ADR_DIR}/{row.id}-{row.slug}.md"] = content
    artifacts[LEGACY_MAPPING] = mapping_text.rstrip("\n") + "\n"
    artifacts[TOMBSTONES] = TOMBSTONES_TEMPLATE
    adr_files = [parse_adr_file(p, t) for p, t in artifacts.items()
                 if p.startswith(ADR_DIR + "/ADR-") and p.endswith(".md")]
    index_block = generate_index_block(adr_files)
    artifacts[ADR_INDEX] = _new_adr_index_doc(source_text, index_block)
    return artifacts


def _validate_links(artifacts: dict, root: Path, index_text: str) -> list:
    errors = []
    rel_root = {}
    for p in artifacts:
        rel_root[p] = True
    for path, text in artifacts.items():
        base = (root / path).parent
        for m in MD_LINK_RE.finditer(text):
            tgt = m.group(1).strip()
            if not tgt or tgt.startswith(("#", "http://", "https://", "mailto:", "tel:", "ftp://")):
                continue
            if tgt.startswith("/"):
                errors.append(f"链接不得用仓库根路径：{tgt}（{path}）")
                continue
            path_part = tgt.split("#", 1)[0]
            if not path_part:
                continue
            target = (root / path).parent.joinpath(path_part).resolve()
            rel = None
            try:
                rel = target.relative_to(root.resolve()).as_posix()
            except ValueError:
                pass
            if rel is None or not (target.exists() or rel in artifacts):
                errors.append(f"链接重写后不可解析：{tgt}（{path}）")
    return errors


def cmd_migrate(root, plan: bool, apply: bool, mapping_path: str | None, out_path: str | None) -> int:
    root = Path(root)
    if plan and apply:
        raise UsageError("--plan 与 --apply 只能选一个")
    if not plan and not apply:
        raise UsageError("migrate 需要 --plan 或 --apply")
    if plan:
        src = root / ADR_INDEX
        if not src.is_file():
            raise UsageError("缺 docs/ADR.md")
        text = plan_mapping(src.read_text(encoding="utf-8"))
        if out_path:
            Path(out_path).write_text(text, encoding="utf-8")
            print(f"已写出 mapping 模板：{out_path}（请补齐 slug 与取代解析表）")
        else:
            sys.stdout.write(text)
        return 0
    if not mapping_path:
        raise UsageError("migrate --apply 需要 --mapping PATH")
    mp = Path(mapping_path)
    if not mp.is_file():
        raise UsageError(f"mapping 文件不存在：{mapping_path}")
    mapping_text = mp.read_text(encoding="utf-8")
    meta = parse_mapping(mapping_text)
    idx = root / ADR_INDEX
    if not idx.is_file():
        raise UsageError("缺 docs/ADR.md")
    source_text = idx.read_text(encoding="utf-8")
    cur_sha = sha256_text(source_text)

    if cur_sha == meta.sha256:
        artifacts = _expected_artifacts(source_text, meta, mapping_text)
        # 内存里先跑 check（fail-closed，失败不落盘）
        report = check_tree(artifacts)
        if report.exit_code != 0:
            print(report.render(), file=sys.stderr)
            raise UsageError("迁移产物未通过 adr.py check，未写盘")
        link_errors = _validate_links(artifacts, root, artifacts[ADR_INDEX])
        if link_errors:
            for e in link_errors:
                print("  [X] " + e, file=sys.stderr)
            raise UsageError("链接重写后不可解析，未写盘")
        adr_dir = root / ADR_DIR
        existing = []
        if adr_dir.is_dir():
            existing = [p for p in adr_dir.rglob("*") if p.is_file()]
        if existing:
            on_disk = read_tree(root)
            if on_disk == {k: v for k, v in artifacts.items()}:
                print("已是迁移终态：零 diff（幂等）")
                return 0
            raise UsageError("docs/adr/ 非空且与预期产物不同，拒绝覆盖")
        # 写盘
        adr_dir.mkdir(parents=True, exist_ok=True)
        for path, text in sorted(artifacts.items()):
            if path == ADR_INDEX:
                continue
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        idx.write_text(artifacts[ADR_INDEX], encoding="utf-8")
        n = sum(1 for p in artifacts if p.startswith(ADR_DIR + "/ADR-"))
        print(f"迁移完成：{n} 条 → {ADR_DIR}/ADR-A001…，写 {LEGACY_MAPPING} / {TOMBSTONES} / {ADR_INDEX}")
        return 0

    # 已迁移终态（幂等）判定
    lm = root / LEGACY_MAPPING
    if not lm.is_file():
        raise UsageError("源快照 sha256 与 mapping 头部不一致，且 docs/adr/legacy-mapping.md 不存在（既不是迁移前，也不是迁移后）")
    if lm.read_text(encoding="utf-8").rstrip("\n") != mapping_text.rstrip("\n"):
        raise UsageError("docs/adr/legacy-mapping.md 与 --mapping 文件内容不一致")
    adr_dir = root / ADR_DIR
    on_disk_files = {}
    for p in sorted(adr_dir.rglob("*")):
        if p.is_file():
            on_disk_files[p.relative_to(root).as_posix()] = p.read_text(encoding="utf-8", errors="replace")
    expected_paths = {f"{ADR_DIR}/{r.id}-{r.slug}.md" for r in meta.rows} | {LEGACY_MAPPING, TOMBSTONES}
    actual_paths = set(on_disk_files)
    if actual_paths != expected_paths:
        extra = sorted(actual_paths - expected_paths)
        lack = sorted(expected_paths - actual_paths)
        raise UsageError("已迁移目录文件集合与 mapping 不一致（多出 {} / 缺少 {}）".format(
            extra or "无", lack or "无"))
    adr_files = []
    for r in meta.rows:
        p = f"{ADR_DIR}/{r.id}-{r.slug}.md"
        adr_files.append(parse_adr_file(p, on_disk_files[p]))
    block = generate_index_block(adr_files)
    got = extract_index_block(source_text)
    if got is None or got[0] != block:
        raise UsageError("docs/ADR.md 索引块与目录不一致（跑 python3 scripts/adr.py index）")
    print("已是迁移终态：零 diff（幂等）")
    return 0


# ── selftest（内存 fixture，不读仓库） ──────────────────────────────────────

def _mk_adr(eid: str, slug: str, date: str, title: str, status: str = "accepted",
            supersedes: str = None, superseded_by: str = None, related: str = None,
            context: str = "背景与约束。", decision: str = "决定了什么。",
            consequences: str = "结果与代价。", tags: str = None) -> str:
    lines = [f"# {eid}: {title}", "", f"- **ID**：{eid}", f"- **Date**：{date}",
             f"- **Status**：{status}"]
    if supersedes:
        lines.append(f"- **Supersedes**：{supersedes}")
    if superseded_by:
        lines.append(f"- **Superseded by**：{superseded_by}")
    lines.append("- **Related**：" + (related if related is not None else "见 [网关设计](../design/gateway.md)。"))
    if tags:
        lines.append(f"- **Tags**：{tags}")
    lines += ["", f"- **Context**：{context}", f"- **Decision**：{decision}",
              f"- **Consequences**：{consequences}"]
    return "\n".join(lines) + "\n"


def _fixture_files(extra: dict = None) -> dict:
    files = {
        f"{ADR_DIR}/ADR-A001-skills-three-layers.md": _mk_adr(
            "ADR-A001", "skills-three-layers", "2026-06-27", "技能三层分类",
            status="superseded（见 ADR-A002）", superseded_by="ADR-A002",
            context="技能此前混在一层。"),
        f"{ADR_DIR}/ADR-A002-lifecycle-and-execution-flow.md": _mk_adr(
            "ADR-A002", "lifecycle-and-execution-flow", "2026-06-28", "生命周期与执行 Flow 分离",
            supersedes="ADR-A001", context="状态机与执行流程混为一体。"),
        LEGACY_MAPPING: "# ADR 旧条目迁移映射（fixture）\n",
        TOMBSTONES: TOMBSTONES_TEMPLATE,
    }
    adr_files = [parse_adr_file(p, t) for p, t in files.items() if p.startswith(ADR_DIR + "/ADR-")]
    files[ADR_INDEX] = ("# 架构决策记录（ADR）\n\n## 为什么记录\n\nfixture。\n\n## 索引\n\n"
                        + generate_index_block(adr_files) + "\n")
    if extra:
        files.update(extra)
    return files


def run_selftest() -> int:
    fails = 0
    total = 0

    def ok(label: str, cond: bool, detail: str = "") -> None:
        nonlocal fails, total
        total += 1
        if cond:
            print(f"  [ok] {label}")
        else:
            fails += 1
            print(f"  [X] {label}" + (f" — {detail}" if detail else ""))

    # next 进位 / 容量
    ok("next 空目录 → ADR-A001", next_id_from(set()) == "ADR-A001")
    ok("next A999 → ADR-B001", next_id_from({("A", 999)}) == "ADR-B001")
    ok("next A107 → ADR-A108", next_id_from({("A", 107)}) == "ADR-A108")
    try:
        next_id_from({("Z", 999)})
        ok("next Z999 → 退出 2（容量用尽）", False)
    except CapacityExhausted as exc:
        ok("next Z999 → 退出 2（容量用尽）", "容量用尽" in str(exc))
    bad_ids = ["ADR-AA001", "ADR-a001", "ADR-001", "ADR-A000", "ADR-A001.1",
               "ADR-A001a", "ADR-A01", "A001"]
    ok("ID 形状拒收清单", all(parse_id(x) is None for x in bad_ids))

    base = _fixture_files()
    rep = check_tree(base)
    ok("check 正样本：最小合法树 → exit 0", rep.exit_code == 0, rep.render())

    # 空目录（未迁移）
    rep = check_tree({})
    ok("check 负样本：未迁移 → exit 1", rep.exit_code == 1 and "尚未迁移" in rep.render())

    # 墓碑补齐空洞
    gap_files = _fixture_files({
        f"{ADR_DIR}/ADR-A003-skills-three-layers-two.md": _mk_adr(
            "ADR-A003", "skills-three-layers-two", "2026-06-29", "技能三层分类（续）",
            context="另一段背景。"),
        TOMBSTONES: TOMBSTONES_TEMPLATE + "| ADR-A002 | 2026-06-28 | 合并进 A003 | ADR-A003 |\n",
    })
    # 去掉 A001/A002，改成 A001 + A003（A002 墓碑）
    gap_files.pop(f"{ADR_DIR}/ADR-A002-lifecycle-and-execution-flow.md")
    gap_files[f"{ADR_DIR}/ADR-A001-skills-three-layers.md"] = _mk_adr(
        "ADR-A001", "skills-three-layers", "2026-06-27", "技能三层分类")
    adr_files = [parse_adr_file(p, t) for p, t in gap_files.items() if p.startswith(ADR_DIR + "/ADR-")]
    gap_files[ADR_INDEX] = "# ADR\n\n## 索引\n\n" + generate_index_block(adr_files) + "\n"
    rep = check_tree(gap_files)
    ok("check 正样本：墓碑补齐空洞 → exit 0", rep.exit_code == 0, rep.render())

    # R3 重复 ID
    dup = _fixture_files({
        f"{ADR_DIR}/ADR-A001-skills-three-layers-copy.md": _mk_adr(
            "ADR-A001", "skills-three-layers-copy", "2026-06-27", "重复的一条"),
    })
    rep = check_tree(dup)
    ok("R3 负样本：重复 ID", rep.exit_code == 1 and "重复 ID" in rep.render(), rep.render())

    # R2 三处不一致
    mismatch = _fixture_files()
    p1 = f"{ADR_DIR}/ADR-A001-skills-three-layers.md"
    mismatch[p1] = mismatch[p1].replace("# ADR-A001:", "# ADR-A009:")
    rep = check_tree(mismatch)
    ok("R2 负样本：ID 三处不一致", rep.exit_code == 1 and "三处不一致" in rep.render(), rep.render())

    # R6 单向无互指
    oneway = _fixture_files()
    p2 = f"{ADR_DIR}/ADR-A002-lifecycle-and-execution-flow.md"
    oneway[p2] = "\n".join(l for l in oneway[p2].split("\n") if not l.startswith("- **Supersedes**")) + "\n"
    rep = check_tree(oneway)
    ok("R6 负样本：Superseded by 单向无互指", rep.exit_code == 1 and "取代链单向" in rep.render(), rep.render())

    # R5 superseded 缺 Superseded by
    nosb = _fixture_files()
    nosb[p1] = "\n".join(l for l in nosb[p1].split("\n") if not l.startswith("- **Superseded by**")) + "\n"
    rep = check_tree(nosb)
    ok("R5 负样本：superseded 缺 Superseded by",
       rep.exit_code == 1 and "superseded 缺 Superseded by" in rep.render(), rep.render())

    # R10 索引过期
    stale = _fixture_files()
    stale[ADR_INDEX] = stale[ADR_INDEX].replace("技能三层分类", "技能三层分类（改）")
    rep = check_tree(stale)
    ok("R10 负样本：索引过期", rep.exit_code == 1 and "索引过期" in rep.render(), rep.render())

    # R8 空洞无墓碑
    gap = _fixture_files({
        f"{ADR_DIR}/ADR-A004-extra-entry.md": _mk_adr(
            "ADR-A004", "extra-entry", "2026-06-29", "第四条", context="另一段背景。"),
    })
    adr_files = [parse_adr_file(p, t) for p, t in gap.items() if p.startswith(ADR_DIR + "/ADR-")]
    gap[ADR_INDEX] = "# ADR\n\n## 索引\n\n" + generate_index_block(adr_files) + "\n"
    rep = check_tree(gap)
    ok("R8 负样本：序号空洞无墓碑", rep.exit_code == 1 and "缺号" in rep.render(), rep.render())

    # R1 / R7 形状非法
    shape = _fixture_files({
        f"{ADR_DIR}/ADR-AA001-x.md": _mk_adr("ADR-AA001", "x", "2026-06-27", "非法形状"),
    })
    rep = check_tree(shape)
    ok("R1 负样本：文件名形状非法", rep.exit_code == 1 and "形状非法" in rep.render(), rep.render())

    # R9 日期倒挂
    inv = _fixture_files()
    inv[p1] = inv[p1].replace("- **Date**：2026-06-27", "- **Date**：2026-06-29")
    rep = check_tree(inv)
    ok("R9 负样本：日期倒挂", rep.exit_code == 1 and "日期倒挂" in rep.render(), rep.render())

    # R4 <TODO 残留
    todo = _fixture_files({f"{ADR_DIR}/ADR-A003-todo-entry.md": _mk_adr(
        "ADR-A003", "todo-entry", "2026-06-29", "未填完", context="<TODO: Context>")})
    adr_files = [parse_adr_file(p, t) for p, t in todo.items() if p.startswith(ADR_DIR + "/ADR-")]
    todo[ADR_INDEX] = "# ADR\n\n## 索引\n\n" + generate_index_block(adr_files) + "\n"
    rep = check_tree(todo)
    ok("R4 负样本：<TODO 残留", rep.exit_code == 1 and "<TODO" in rep.render(), rep.render())

    # R12 仅提示
    big = _fixture_files()
    big[p1] = big[p1] + ("填充行。\n" * 130)
    rep = check_tree(big)
    ok("R12 正样本：超规模仅 [i] 提示、exit 0",
       rep.exit_code == 0 and "[i] R12" in rep.render(), rep.render())

    if fails:
        print(f"=== adr.py selftest 失败：{total - fails}/{total} ===")
        return 1
    print(f"=== adr.py selftest 通过：{total}/{total} ===")
    return 0


# ── 入口 ────────────────────────────────────────────────────────────────────

ALIASES = {
    "--next": "next", "--new": "new", "--check": "check", "--index": "index",
    "--dup": "dup", "--migrate": "migrate", "--renumber": "renumber",
}
COMMANDS = ("next", "new", "check", "index", "dup", "migrate", "renumber")


def main(argv=None) -> int:
    raw = list(sys.argv[1:] if argv is None else argv)
    if not raw:
        sys.stderr.write(USAGE)
        return 2
    root = "."
    rest = []
    i = 0
    while i < len(raw):
        a = raw[i]
        if a == "--root":
            if i + 1 >= len(raw):
                sys.stderr.write("X --root 缺值\n")
                return 2
            root = raw[i + 1]
            i += 2
            continue
        if a.startswith("--root="):
            root = a.split("=", 1)[1]
            i += 1
            continue
        rest.append(a)
        i += 1
    if not rest:
        sys.stderr.write(USAGE)
        return 2
    cmd = ALIASES.get(rest[0], rest[0])
    args = rest[1:]
    if cmd in ("-h", "--help", "help"):
        sys.stdout.write(USAGE)
        return 0
    if cmd not in COMMANDS:
        sys.stderr.write(f"X 未知子命令：{rest[0]}\n{USAGE}")
        return 2
    try:
        if cmd == "next":
            return cmd_next(root)
        if cmd == "new":
            p = argparse.ArgumentParser(prog="adr.py new", add_help=False)
            p.add_argument("slug")
            p.add_argument("--title", default=None)
            p.add_argument("--date", dest="date", default=None)
            ns, unknown = p.parse_known_args(args)
            if unknown:
                raise UsageError("未知参数：" + " ".join(unknown))
            return cmd_new(root, ns.slug, ns.title, ns.date)
        if cmd == "check":
            staged = False
            selftest = False
            for a in args:
                if a == "--staged":
                    staged = True
                elif a == "--selftest":
                    selftest = True
                elif a in ("-h", "--help"):
                    sys.stdout.write(USAGE)
                    return 0
                else:
                    raise UsageError(f"check 未知参数：{a}")
            if selftest:
                return run_selftest()
            return cmd_check(root, staged=staged)
        if cmd == "index":
            if args:
                raise UsageError("index 不接受位置参数")
            return cmd_index(root)
        if cmd == "dup":
            if args:
                raise UsageError("dup 不接受位置参数")
            return cmd_dup(root)
        if cmd == "renumber":
            if len(args) != 2:
                raise UsageError("用法：adr.py renumber <old-id> <new-id>")
            return cmd_renumber(root, args[0], args[1])
        if cmd == "migrate":
            plan = "--plan" in args
            apply = "--apply" in args
            mapping_path = None
            out_path = None
            j = 0
            while j < len(args):
                a = args[j]
                if a in ("--plan", "--apply"):
                    j += 1
                    continue
                if a == "--mapping":
                    if j + 1 >= len(args):
                        raise UsageError("--mapping 缺值")
                    mapping_path = args[j + 1]
                    j += 2
                    continue
                if a == "--out":
                    if j + 1 >= len(args):
                        raise UsageError("--out 缺值")
                    out_path = args[j + 1]
                    j += 2
                    continue
                raise UsageError(f"migrate 未知参数：{a}")
            return cmd_migrate(root, plan, apply, mapping_path, out_path)
    except UsageError as exc:
        print(f"X {exc}", file=sys.stderr)
        return 2
    return 2


if __name__ == "__main__":
    sys.exit(main())
