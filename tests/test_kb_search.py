"""C8 验收 · 项目知识库检索（``knowledge/search.py``）.

设计依据 · Design: ``docs/design/project-kb-search.md``
上游 · Upstream: ``knowledge/scaffold.py``（布局）、``flow/project_store.py``（库绑定）

本文件断言的五条验收：

  1. ⭐ **中文两字词可命中**，且每条命中都带 ``path`` + ``line``（引用可回溯），
     形状恰好 ``{path, line, snippet, updated_at}``；
  2. ⭐ **路径过滤生效**（单串 / 序列两种形态），过滤后不会混进别的目录；
  3. ⭐ **超时返回空**（不返回半截结果）；``rg`` 缺失时降级扫描，命中与 rg 路径一致；
  4. ⭐ **``PROJECT.md`` 硬上限 2k token**：超限**拒绝加载**并告警，且不阻断检索；
  5. ⭐ ``facts.yaml`` 解析成结构化事实；形状不对**明确报错**，不静默兜底。

边界：只用 ``tmp_path`` 造知识库，不碰真实项目目录、不访问网络；只有一条用例用
临时 ``flow.db`` 验证「按 ``project_id`` 找到库」的绑定路径。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest

from shepherd.flow import db as flow_db
from shepherd.flow import project_store
from shepherd.knowledge import search as S
from shepherd.locales import LocaleManager

PROJECT_MD = """# 项目知识库 · 示例项目

> 入口 MOC，硬上限 2000 token。

## 索引

- [发布笔记](decisions/deploy.md)
- [编码坑](pitfalls/encoding.md)
- [外部文档](https://example.com/docs)
- [回到顶部](#索引)
- [库外路径](../../../etc/passwd)
"""

FACTS_YAML = """project:
  id: "prj-a"
  name: "示例项目"
repos:
  - path: "src/example"
    branch: "main"
services:
  - name: "gateway"
    port: 8080
ports:
  - port: 8080
    owner: "gateway"
databases:
  - engine: "sqlite"
    path: "data/example.db"
owners:
  - name: "platform"
"""

DEPLOY_MD = """# 部署

部署流程：先构建产物，再发布到生产。
端口 8080，健康检查 /ready。
"""

ENCODING_MD = """# 编码坑

部署脚本在 GBK 终端下乱码。
"""

CLOSED_MD = """# 结论：上线

部署完成，服务已起。
"""


# ── fixtures ────────────────────────────────────────────────────────

@pytest.fixture()
def kb(tmp_path) -> Path:
    """一棵最小知识库（入口 + 事实 + 三个分区笔记）."""
    root = tmp_path / "home" / "projects" / "prj-a" / "knowledge"
    for relative in ("decisions", "pitfalls", "issues"):
        (root / relative).mkdir(parents=True)
    (root / "PROJECT.md").write_text(PROJECT_MD, encoding="utf-8")
    (root / "facts.yaml").write_text(FACTS_YAML, encoding="utf-8")
    (root / "decisions" / "deploy.md").write_text(DEPLOY_MD, encoding="utf-8")
    (root / "pitfalls" / "encoding.md").write_text(ENCODING_MD, encoding="utf-8")
    (root / "issues" / "closed-1.md").write_text(CLOSED_MD, encoding="utf-8")
    return root


@pytest.fixture()
def project(tmp_path, monkeypatch):
    """临时 ``flow.db`` + 一个项目（真实 ``ensure_schema()`` 建表）."""
    path = str(tmp_path / "flow-kb-search.db")
    monkeypatch.setattr(flow_db, "DB_PATH", path)
    monkeypatch.setattr(flow_db, "FLOW_DB_PATH", path)
    flow_db.ensure_schema()

    conn = sqlite3.connect(path)
    try:
        conn.execute(
            "INSERT INTO projects (id, name, project_key) VALUES ('prj-a', '项目A', 'PA')"
        )
        conn.commit()
    finally:
        conn.close()
    return "prj-a"


def _require_rg() -> None:
    if shutil.which("rg") is None:
        pytest.skip("ripgrep 未安装：该用例验的是 rg 路径本身")


def _assert_hit_shape(hit: dict) -> None:
    """引用必须带路径 —— 四个键一个不多一个不少."""
    assert set(hit) == {"path", "line", "snippet", "updated_at"}
    assert isinstance(hit["path"], str) and hit["path"]
    assert not Path(hit["path"]).is_absolute(), "引用路径应相对知识库根"
    assert ".." not in Path(hit["path"]).parts
    assert isinstance(hit["line"], int) and hit["line"] >= 1
    assert isinstance(hit["snippet"], str)
    assert isinstance(hit["updated_at"], str)


# ── 1. 命中与形状 ───────────────────────────────────────────────────

def test_chinese_two_char_word_hits_and_carries_path(kb):
    hits = S.search_project("部署", root=kb)

    assert hits, "中文两字词必须命中"
    for hit in hits:
        _assert_hit_shape(hit)
        assert "部署" in hit["snippet"]
    assert {hit["path"] for hit in hits} == {
        "decisions/deploy.md",
        "pitfalls/encoding.md",
        "issues/closed-1.md",
    }
    # 排序稳定：(path, line) 递增
    assert [(h["path"], h["line"]) for h in hits] == sorted(
        (h["path"], h["line"]) for h in hits
    )


def test_updated_at_is_file_mtime_utc(kb):
    target = kb / "issues" / "closed-1.md"
    os.utime(target, (1700000000, 1700000000))  # 2023-11-14T22:13:20Z

    hits = S.search_project("部署完成", root=kb)

    assert len(hits) == 1
    assert hits[0]["path"] == "issues/closed-1.md"
    assert hits[0]["updated_at"] == "2023-11-14T22:13:20+00:00"


def test_max_results_caps_hits(kb):
    hits = S.search_project("部署", root=kb, max_results=1)

    assert len(hits) == 1


# ── 2. 路径过滤 ─────────────────────────────────────────────────────

def test_path_glob_single_string(kb):
    hits = S.search_project("部署", "decisions/*.md", root=kb)

    assert {hit["path"] for hit in hits} == {"decisions/deploy.md"}
    assert len(hits) == 2, "同一文件多处命中各算一条（引用要指到行）"


def test_path_glob_sequence(kb):
    hits = S.search_project("部署", ["pitfalls/*.md", "issues/*.md"], root=kb)

    assert {hit["path"] for hit in hits} == {"pitfalls/encoding.md", "issues/closed-1.md"}


def test_context_lines_expand_snippet(kb):
    hits = S.search_project("先构建产物", root=kb, context=2)

    assert len(hits) == 1
    snippet = hits[0]["snippet"].splitlines()
    # 匹配行 + 上下各一行（首行夹取）
    assert any("部署流程" in line for line in snippet)
    assert any("端口 8080" in line for line in snippet)

    tight = S.search_project("先构建产物", root=kb, context=0)
    assert tight[0]["snippet"] == "部署流程：先构建产物，再发布到生产。"


# ── 3. 超时与降级 ───────────────────────────────────────────────────

def test_timeout_returns_empty(monkeypatch, kb):
    def _boom(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=args[0] if args else "rg", timeout=S.TIMEOUT_S)

    monkeypatch.setattr(S, "_rg_binary", lambda: "/usr/bin/rg")
    monkeypatch.setattr(S.subprocess, "run", _boom)

    assert S.search_project("部署", root=kb) == []


def test_missing_rg_falls_back_to_python_scan(monkeypatch, kb):
    monkeypatch.setattr(S, "_rg_binary", lambda: None)

    hits = S.search_project("部署", root=kb)

    assert {hit["path"] for hit in hits} == {
        "decisions/deploy.md",
        "pitfalls/encoding.md",
        "issues/closed-1.md",
    }
    for hit in hits:
        _assert_hit_shape(hit)
        assert "部署" in hit["snippet"]


def test_fallback_respects_path_glob(monkeypatch, kb):
    monkeypatch.setattr(S, "_rg_binary", lambda: None)

    hits = S.search_project("部署", "decisions/*.md", root=kb)

    assert {hit["path"] for hit in hits} == {"decisions/deploy.md"}


def test_rg_and_fallback_agree_on_matches(monkeypatch, kb):
    _require_rg()
    from_rg = S.search_project("部署", root=kb)

    monkeypatch.setattr(S, "_rg_binary", lambda: None)
    from_python = S.search_project("部署", root=kb)

    assert [(hit["path"], hit["line"]) for hit in from_rg] == [
        (hit["path"], hit["line"]) for hit in from_python
    ]


def test_fallback_skips_binary_and_meta_dirs(monkeypatch, kb):
    monkeypatch.setattr(S, "_rg_binary", lambda: None)
    (kb / ".git").mkdir()
    (kb / ".git" / "notes.md").write_text("部署 不应被检索", encoding="utf-8")
    (kb / "blob.bin").write_bytes(b"\x00\x01" + "部署".encode() + b"\x00")

    hits = S.search_project("部署", root=kb)

    assert {hit["path"] for hit in hits} == {
        "decisions/deploy.md",
        "pitfalls/encoding.md",
        "issues/closed-1.md",
    }


def test_blank_query_is_rejected(kb):
    with pytest.raises(S.KnowledgeError):
        S.search_project("   ", root=kb)


# ── 4. PROJECT.md 硬上限 ────────────────────────────────────────────

def test_load_project_md_reports_tokens(kb):
    doc = S.load_project_md(root=kb)

    assert doc.path == "PROJECT.md"
    assert doc.tokens == S.estimate_tokens(doc.text)
    assert doc.tokens > 0
    assert "索引" in doc.text


def test_estimate_tokens_counts_cjk_as_one(kb):
    assert S.estimate_tokens("") == 0
    assert S.estimate_tokens("部署流程") == 4          # 4 个汉字 ≈ 4 token
    assert S.estimate_tokens("abcd") == 1              # 4 个 ASCII ≈ 1 token
    assert S.estimate_tokens("a b c d") == 1           # 空白不计
    assert S.estimate_tokens("部署 ab") == 3


def test_oversized_project_md_refuses_to_load(kb):
    (kb / "PROJECT.md").write_text("部署" * (S.PROJECT_MD_MAX_TOKENS + 100), encoding="utf-8")

    with pytest.raises(S.ProjectMdTooLarge) as excinfo:
        S.load_project_md(root=kb)

    assert str(S.PROJECT_MD_MAX_TOKENS) in str(excinfo.value)


def test_oversized_project_md_warns_but_search_still_works(kb):
    (kb / "PROJECT.md").write_text("部署" * (S.PROJECT_MD_MAX_TOKENS + 100), encoding="utf-8")

    bundle = S.project_context("部署", root=kb)

    assert bundle["project_md"] is None
    assert bundle["warnings"] and str(S.PROJECT_MD_MAX_TOKENS) in bundle["warnings"][0]
    assert {hit["path"] for hit in bundle["hits"]} >= {"decisions/deploy.md"}


def test_missing_project_md_is_a_warning_not_a_crash(kb):
    (kb / "PROJECT.md").unlink()

    bundle = S.project_context("部署", root=kb)

    assert bundle["project_md"] is None
    assert any("PROJECT.md" in warning for warning in bundle["warnings"])
    assert bundle["hits"]


# ── 5. facts.yaml 结构化 ────────────────────────────────────────────

def test_facts_are_parsed_into_structured_sections(kb):
    facts = S.load_facts(root=kb)

    assert facts["project"] == {"id": "prj-a", "name": "示例项目"}
    assert facts["repos"] == [{"path": "src/example", "branch": "main"}]
    assert facts["services"][0]["name"] == "gateway"
    assert facts["ports"][0]["port"] == 8080
    assert facts["databases"][0]["engine"] == "sqlite"
    # 未知分区原样保留（事实表会长新分区，不因此拒绝加载）
    assert facts["owners"] == [{"name": "platform"}]


def test_facts_reject_scalar_entry(kb):
    (kb / "facts.yaml").write_text("project:\n  id: prj-a\nrepos:\n  - just-a-string\n", encoding="utf-8")

    with pytest.raises(S.KnowledgeError):
        S.load_facts(root=kb)


def test_facts_reject_broken_yaml(kb):
    (kb / "facts.yaml").write_text("project: [unclosed\n", encoding="utf-8")

    with pytest.raises(S.KnowledgeError):
        S.load_facts(root=kb)


# ── 6. 检索协议与顺链接 ─────────────────────────────────────────────

def test_project_context_bundles_protocol_steps(kb):
    bundle = S.project_context("部署", root=kb)

    assert set(bundle) == {"root", "project_md", "facts", "hits", "next_reads", "warnings"}
    assert bundle["project_md"]["path"] == "PROJECT.md"
    assert bundle["facts"]["project"]["id"] == "prj-a"
    assert bundle["hits"]
    assert bundle["warnings"] == []


def test_next_reads_follow_local_links_only(kb):
    bundle = S.project_context("GBK", root=kb)

    assert [hit["path"] for hit in bundle["hits"]] == ["pitfalls/encoding.md"]
    # 入口里的库内链接：decisions/deploy.md 与 pitfalls/encoding.md
    # 命中文件本身不再重复列出；外部链接 / 纯锚点 / 库外路径一律忽略
    assert bundle["next_reads"] == ["decisions/deploy.md"]
    assert not any("example.com" in path for path in bundle["next_reads"])
    assert not any("etc/passwd" in path for path in bundle["next_reads"])


# ── 7. 库定位（project_kb 绑定） ────────────────────────────────────

def test_project_id_resolves_bound_repo(kb, project):
    project_store.set_kb(project, repo_path=str(kb), vault_name=project)

    hits = S.search_project("部署", project_id=project)

    assert hits
    assert S.resolve_kb_root(project_id=project) == kb.resolve()


def test_unbound_project_reports_missing_kb(kb, project):
    expected = LocaleManager().t("knowledge.search_missing_kb")

    with pytest.raises(S.KnowledgeError) as excinfo:
        S.search_project("部署", project_id=project)

    assert str(excinfo.value) == expected


def test_root_required_when_no_project(kb):
    with pytest.raises(S.KnowledgeError):
        S.search_project("部署")


def test_resolve_root_rejects_missing_directory(tmp_path):
    with pytest.raises(S.KnowledgeError):
        S.resolve_kb_root(root=tmp_path / "nope")
