"""tests/test_adr_tool.py — scripts/adr.py 的回归测试（R1–R12 + migrate 幂等）。

Design: docs/design/adr-stable-id.md
"""
from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "adr.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("adr_tool", SCRIPT)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["adr_tool"] = mod  # dataclass 解析需要模块已登记
    spec.loader.exec_module(mod)
    return mod


adr = _load_module()


# ── fixture 构造 ─────────────────────────────────────────────────────────────

def mk_entry(eid, date, title, status="accepted", supersedes=None,
             superseded_by=None, related="见 [网关](../design/gateway.md)。",
             context=None, decision=None, consequences=None,
             extra_fields=()):
    if context is None:
        context = f"背景（{eid}）。"
    if decision is None:
        decision = f"决定（{eid}）。"
    if consequences is None:
        consequences = f"后果（{eid}）。"
    lines = [f"# {eid}: {title}", "", f"- **ID**：{eid}", f"- **Date**：{date}",
             f"- **Status**：{status}"]
    if supersedes:
        lines.append(f"- **Supersedes**：{supersedes}")
    if superseded_by:
        lines.append(f"- **Superseded by**：{superseded_by}")
    lines.append(f"- **Related**：{related}")
    for x in extra_fields:
        lines.append(x)
    lines += ["", f"- **Context**：{context}", f"- **Decision**：{decision}",
              f"- **Consequences**：{consequences}"]
    return "\n".join(lines) + "\n"


TOMBSTONES_HEAD = (
    "# ADR 墓碑表（tombstones）\n\n"
    "| ID | 退役日期 | 原因 | 替代 |\n|---|---|---|---|\n"
)


def build_tree(root: Path, adr_files: dict, *, tombstones_rows: str = "") -> Path:
    """把 {文件名: 内容} 写到 root/docs/adr/ 并生成 docs/ADR.md 索引 + 墓碑表。"""
    adr_dir = root / "docs" / "adr"
    adr_dir.mkdir(parents=True, exist_ok=True)
    for name, text in adr_files.items():
        (adr_dir / name).write_text(text, encoding="utf-8")
    (adr_dir / "legacy-mapping.md").write_text("# ADR 旧条目迁移映射\n", encoding="utf-8")
    (adr_dir / "tombstones.md").write_text(TOMBSTONES_HEAD + tombstones_rows, encoding="utf-8")
    parsed = [adr.parse_adr_file(p, t) for p, t in adr_files.items()]
    index = adr.generate_index_block(parsed)
    (root / "docs" / "ADR.md").write_text(
        "# 架构决策记录（ADR）\n\n## 索引\n\n" + index + "\n", encoding="utf-8")
    return root


def base_pair():
    """最小合法树：A003 → A002 → A001 的取代链（互指齐全）。"""
    return {
        "ADR-A001-skills-three-layers.md": mk_entry(
            "ADR-A001", "2026-06-27", "技能三层分类", status="accepted",
            supersedes="ADR-A002"),
        "ADR-A002-flow-first.md": mk_entry(
            "ADR-A002", "2026-06-28", "生命周期与执行 Flow 分离", status="superseded（归档）",
            superseded_by="ADR-A001", supersedes="ADR-A003"),
        "ADR-A003-mirror.md": mk_entry(
            "ADR-A003", "2026-06-29", "镜像条目", status="superseded（部分）",
            superseded_by="ADR-A002"),
    }


def run_cli(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args],
                          capture_output=True, text=True, timeout=60)


def run_check(root: Path) -> subprocess.CompletedProcess:
    return run_cli("check", "--root", str(root))


def assert_x(proc: subprocess.CompletedProcess, *keywords: str) -> None:
    assert proc.returncode == 1, proc.stdout + proc.stderr
    for kw in keywords:
        assert kw in proc.stdout, f"缺关键字 {kw!r}\n{proc.stdout}"


# ── ID 分配与形状 ────────────────────────────────────────────────────────────

def test_next_empty(tmp_path):
    proc = run_cli("next", "--root", str(tmp_path))
    assert proc.returncode == 0
    assert proc.stdout.strip() == "ADR-A001"


def test_next_rollover_a999(tmp_path):
    d = tmp_path / "docs" / "adr"
    d.mkdir(parents=True)
    (d / "ADR-A999-x.md").write_text("x", encoding="utf-8")
    proc = run_cli("next", "--root", str(tmp_path))
    assert proc.returncode == 0
    assert proc.stdout.strip() == "ADR-B001"


def test_next_exhausted_z999(tmp_path):
    d = tmp_path / "docs" / "adr"
    d.mkdir(parents=True)
    (d / "ADR-Z999-x.md").write_text("x", encoding="utf-8")
    proc = run_cli("next", "--root", str(tmp_path))
    assert proc.returncode == 2
    assert "容量用尽" in proc.stderr


def test_id_shape_rejection_list():
    bad = ["ADR-AA001", "ADR-a001", "ADR-001", "ADR-A000", "ADR-A001.1",
           "ADR-A001a", "ADR-A01", "ADR-A1", "ADR-A001-1", "A001", ""]
    for value in bad:
        assert adr.parse_id(value) is None, value
    assert adr.parse_id("ADR-A001") == ("A", 1)
    assert adr.parse_id("ADR-Z999") == ("Z", 999)


def test_prefix_alias_next(tmp_path):
    proc = run_cli("--next", "--root", str(tmp_path))
    assert proc.returncode == 0
    assert proc.stdout.strip() == "ADR-A001"


# ── check 正样本 ─────────────────────────────────────────────────────────────

def test_check_valid_tree(tmp_path):
    build_tree(tmp_path, base_pair())
    proc = run_check(tmp_path)
    assert proc.returncode == 0, proc.stdout
    assert "ADR 记录 3 条 · 规则 12 组" in proc.stdout
    assert proc.stdout.count("[ok]") == 12


def test_check_unmigrated_tree(tmp_path):
    proc = run_check(tmp_path)
    assert proc.returncode == 1
    assert "尚未迁移" in proc.stdout


def test_tombstone_fills_gap(tmp_path):
    files = {
        "ADR-A001-skills-three-layers.md": mk_entry(
            "ADR-A001", "2026-06-27", "技能三层分类", status="accepted"),
        "ADR-A003-mirror.md": mk_entry(
            "ADR-A003", "2026-06-29", "镜像条目", status="accepted"),
    }
    build_tree(tmp_path, files,
               tombstones_rows="| ADR-A002 | 2026-06-28 | 合并进 A003 | ADR-A003 |\n")
    proc = run_check(tmp_path)
    assert proc.returncode == 0, proc.stdout


# ── check 负样本（R1–R11 各一） ──────────────────────────────────────────────

def test_r1_bad_filename_shape(tmp_path):
    files = base_pair()
    files["ADR-AA001-x.md"] = mk_entry("ADR-AA001", "2026-06-30", "非法形状")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R1", "形状非法")


def test_r1_non_whitelisted_file(tmp_path):
    files = base_pair()
    files["notes.md"] = "# 随手记\n"
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R1", "非白名单")


def test_r2_id_mismatch(tmp_path):
    files = base_pair()
    files["ADR-A002-flow-first.md"] = files["ADR-A002-flow-first.md"].replace(
        "# ADR-A002:", "# ADR-A009:")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R2", "三处不一致")


def test_r3_duplicate_id(tmp_path):
    files = base_pair()
    files["ADR-A001-dup.md"] = mk_entry("ADR-A001", "2026-06-27", "另一条同号")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R3", "重复 ID")


def test_r3_duplicate_body_hash(tmp_path):
    files = base_pair()
    files["ADR-A004-clone.md"] = mk_entry(
        "ADR-A004", "2026-06-30", "完全不同的标题",
        context="背景（ADR-A001）。", decision="决定（ADR-A001）。",
        consequences="后果（ADR-A001）。")
    build_tree(tmp_path, files)
    # A001/A004 正文三段字节相同 → 复制
    assert_x(run_check(tmp_path), "R3", "正文哈希重复")


def test_r4_missing_field_and_todo(tmp_path):
    files = base_pair()
    text = files["ADR-A001-skills-three-layers.md"]
    files["ADR-A001-skills-three-layers.md"] = text.replace(
        "- **Consequences**：后果（ADR-A001）。\n", "")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R4", "缺必填字段", "Consequences")

    files2 = base_pair()
    files2["ADR-A001-skills-three-layers.md"] = files2["ADR-A001-skills-three-layers.md"].replace(
        "背景（ADR-A001）。", "<TODO: Context>")
    build_tree(tmp_path / "b", files2)
    assert_x(run_check(tmp_path / "b"), "R4", "<TODO")


def test_r5_status_word_and_missing_superseded_by(tmp_path):
    files = base_pair()
    files["ADR-A003-mirror.md"] = files["ADR-A003-mirror.md"].replace(
        "- **Status**：superseded（部分）", "- **Status**：unknown（部分）")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R5", "Status 首词非法")

    files2 = base_pair()
    files2["ADR-A003-mirror.md"] = "\n".join(
        l for l in files2["ADR-A003-mirror.md"].split("\n")
        if not l.startswith("- **Superseded by**")) + "\n"
    build_tree(tmp_path / "b", files2)
    assert_x(run_check(tmp_path / "b"), "R5", "superseded 缺 Superseded by")


def test_r6_one_way_pointer(tmp_path):
    files = base_pair()
    files["ADR-A002-flow-first.md"] = "\n".join(
        l for l in files["ADR-A002-flow-first.md"].split("\n")
        if not l.startswith("- **Supersedes**")) + "\n"
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R6", "取代链单向")


def test_r6_cycle_and_self_pointer(tmp_path):
    files = base_pair()
    files["ADR-A002-flow-first.md"] = mk_entry(
        "ADR-A002", "2026-06-28", "生命周期与执行 Flow 分离", status="superseded（归档）",
        superseded_by="ADR-A003", supersedes="ADR-A003")
    files["ADR-A003-mirror.md"] = mk_entry(
        "ADR-A003", "2026-06-29", "镜像条目", status="superseded（部分）",
        superseded_by="ADR-A002", supersedes="ADR-A002")
    # A001 不再取代 A002，避免把环掩盖在「互指」噪声里
    files["ADR-A001-skills-three-layers.md"] = mk_entry(
        "ADR-A001", "2026-06-27", "技能三层分类", status="accepted")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R6", "取代链成环")


def test_r7_unresolvable_token(tmp_path):
    files = base_pair()
    files["ADR-A001-skills-three-layers.md"] = files["ADR-A001-skills-three-layers.md"].replace(
        "见 [网关](../design/gateway.md)。", "见 ADR-A099。")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R7", "引用不可解析", "ADR-A099")


def test_r8_gap_without_tombstone(tmp_path):
    files = base_pair()
    files["ADR-A005-late.md"] = mk_entry("ADR-A005", "2026-07-01", "迟到的条目")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R8", "缺号", "ADR-A004")


def test_r9_date_inversion(tmp_path):
    files = base_pair()
    files["ADR-A001-skills-three-layers.md"] = files["ADR-A001-skills-three-layers.md"].replace(
        "- **Date**：2026-06-27", "- **Date**：2026-07-05")
    build_tree(tmp_path, files)
    assert_x(run_check(tmp_path), "R9", "日期倒挂")


def test_r10_stale_index(tmp_path):
    build_tree(tmp_path, base_pair())
    p = tmp_path / "docs" / "ADR.md"
    p.write_text(p.read_text(encoding="utf-8").replace("技能三层分类", "技能三层分类（改）"),
                 encoding="utf-8")
    assert_x(run_check(tmp_path), "R10", "索引过期")


def test_r11_bad_tombstone_row(tmp_path):
    files = base_pair()
    files.pop("ADR-A002-flow-first.md")
    build_tree(tmp_path, files,
               tombstones_rows="| ADR-A002 | 2026-06-28 | 合并 |\n")
    assert_x(run_check(tmp_path), "R11", "行格式非法")


def test_r12_over_size_only_info(tmp_path):
    files = base_pair()
    files["ADR-A001-skills-three-layers.md"] += "补充。\n" * 130
    build_tree(tmp_path, files)
    proc = run_check(tmp_path)
    assert proc.returncode == 0, proc.stdout
    assert "[i] R12" in proc.stdout


# ── migrate（幂等） ──────────────────────────────────────────────────────────

LEGACY_SOURCE = """\
# 架构决策记录（ADR）

> 块引用。

## 为什么记录

代码说明怎么做，不说明为什么。

## 格式

旧格式说明（迁移后丢弃）。

## 2026-01-02: 新条目 B

- **Status**：accepted（落地 [设计](design/x.md)）
- **相关**：[设计](design/x.md)

- **Context**：背景 B。
- **Decision**：决定 B。
- **Consequences**：后果 B。

---

## 2026-01-01: 旧条目 A

- **Status**：superseded by「新条目 B」（状态集）
- **相关**：见 [旧设计](design/y.md)

- **Context**：背景 A。
- **Decision**：决定 A。
- **Consequences**：后果 A。

---
"""


def _tree_hashes(root: Path) -> dict:
    out = {}
    for p in sorted((root / "docs").rglob("*.md")):
        out[p.relative_to(root).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def test_migrate_plan_apply_idempotent(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "ADR.md").write_text(LEGACY_SOURCE, encoding="utf-8")
    (tmp_path / "docs" / "design").mkdir()
    (tmp_path / "docs" / "design" / "x.md").write_text("# x\n", encoding="utf-8")
    (tmp_path / "docs" / "design" / "y.md").write_text("# y\n", encoding="utf-8")

    plan = tmp_path / "mapping.md"
    proc = run_cli("migrate", "--plan", "--root", str(tmp_path), "--out", str(plan))
    assert proc.returncode == 0, proc.stderr
    text = plan.read_text(encoding="utf-8")
    assert "| ADR-A001 | 2026-01-01 | 旧条目 A |  |" in text
    assert "| ADR-A002 | 2026-01-02 | 新条目 B |  |" in text

    text = text.replace("| ADR-A001 | 2026-01-01 | 旧条目 A |  |",
                        "| ADR-A001 | 2026-01-01 | 旧条目 A | old-entry-a |")
    text = text.replace("| ADR-A002 | 2026-01-02 | 新条目 B |  |",
                        "| ADR-A002 | 2026-01-02 | 新条目 B | new-entry-b |")
    # 取代解析表：A001 的 Status 首词是 superseded，目标指 A002
    text = text.replace("| ADR-A001 | superseded |  |",
                        "| ADR-A001 | superseded | ADR-A002 |")
    plan.write_text(text, encoding="utf-8")

    proc = run_cli("migrate", "--apply", "--root", str(tmp_path), "--mapping", str(plan))
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / "docs" / "adr" / "ADR-A001-old-entry-a.md").is_file()
    assert (tmp_path / "docs" / "adr" / "ADR-A002-new-entry-b.md").is_file()
    a1 = (tmp_path / "docs" / "adr" / "ADR-A001-old-entry-a.md").read_text(encoding="utf-8")
    assert "- **Status**：superseded（状态集）" in a1
    assert "- **Superseded by**：ADR-A002" in a1
    assert "- **Related**：见 [旧设计](../design/y.md)" in a1
    a2 = (tmp_path / "docs" / "adr" / "ADR-A002-new-entry-b.md").read_text(encoding="utf-8")
    assert "- **Supersedes**：ADR-A001" in a2
    assert "](../design/x.md)" in a2

    first = _tree_hashes(tmp_path)
    proc2 = run_cli("migrate", "--apply", "--root", str(tmp_path), "--mapping", str(plan))
    assert proc2.returncode == 0, proc2.stderr
    assert "零 diff" in proc2.stdout
    assert _tree_hashes(tmp_path) == first

    # 产物能过 check（fixture 外链文档不参与 R1）
    proc3 = run_check(tmp_path)
    assert proc3.returncode == 0, proc3.stdout


def test_new_creates_skeleton_and_check_flags_todo(tmp_path):
    build_tree(tmp_path, base_pair())
    proc = run_cli("new", "brand-new-decision", "--root", str(tmp_path))
    assert proc.returncode == 0, proc.stderr
    created = tmp_path / "docs" / "adr" / "ADR-A004-brand-new-decision.md"
    assert created.is_file()
    text = created.read_text(encoding="utf-8")
    assert "# ADR-A004: <TODO: 标题>" in text
    assert "- **Status**：proposed" in text
    # 未填 → check 判错
    assert_x(run_check(tmp_path), "R4", "<TODO")


def test_new_rejects_existing_slug_and_bad_date(tmp_path):
    build_tree(tmp_path, base_pair())
    proc = run_cli("new", "skills-three-layers", "--root", str(tmp_path))
    assert proc.returncode == 2
    proc2 = run_cli("new", "another-one", "--date", "2020-01-01", "--root", str(tmp_path))
    assert proc2.returncode == 2


def test_index_regenerates_stale_block(tmp_path):
    build_tree(tmp_path, base_pair())
    p = tmp_path / "docs" / "ADR.md"
    p.write_text(p.read_text(encoding="utf-8").replace("技能三层分类", "被改坏了"),
                 encoding="utf-8")
    assert_x(run_check(tmp_path), "R10", "索引过期")
    proc = run_cli("index", "--root", str(tmp_path))
    assert proc.returncode == 0
    proc2 = run_check(tmp_path)
    assert proc2.returncode == 0, proc2.stdout


@pytest.mark.parametrize("slug", ["Bad_Slug", "a" * 41, "one-two-three-four-five-six", ""])
def test_slug_validation(tmp_path, slug):
    err = adr.validate_slug(slug)
    assert err, slug
