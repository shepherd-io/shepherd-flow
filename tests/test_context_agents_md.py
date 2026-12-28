"""团队规范加载器测试 · ``context/agents_md.py``.

覆盖（对应 design/agents-md.md 的规则编号）：

1. 只有实例文件 ⇒ 一段，标题是 instance
2. 实例 + profile ⇒ 顺序 instance 在前、profile 在后
3. instance + profile + project ⇒ 三段按由宽到窄排列
4. 三份都不存在 ⇒ 空串
5. 空白文件跳过，不产生空标题
6. 不缓存：改文件后立刻看到新内容
7. ``SHEPHERD_HOME`` 指向临时目录 ⇒ 路径跟随，不读真实 home
8. 单文件超过 64 KiB ⇒ 截断标记存在、长度受限
9. 非普通文件（同名目录）⇒ 跳过
10. 只认大写 ``AGENTS.md``，不做 ``agents.md`` 小写兜底
11. 三份都超限 ⇒ 总注入受 128 KiB 约束
12. 零副作用：不建目录、不建文件
13. 非法 ``profile_id`` / ``project_id`` ⇒ 该层跳过 + warning（不打正文；``..`` 不再
    把实例级那份文件当项目规范读第二遍）—— design §3.1 / §七
14. ``repo_paths=`` keyword-only 契约（0.8.0 M1 只收下参数，输出与 0.7.x 逐字一致）
15. 仓库根层（0.8.0 M2 · design §3.2/§七）：``<path>/AGENTS.md`` 注入与
    ``repo:<绝对路径>`` 标签、instance → profile → repo → project 顺序、
    多路径按传入顺序（primary 在前）、不存在 / 相对 / 是文件跳过、
    符号链接文件 / 同名目录跳过、``realpath`` 越界跳过、
    ``REPO_MAX_ROOTS`` 上限（超出进未注入清单 + 日志，不静默丢弃）、
    空项目上下文 / 非法 ``project_id`` ⇒ 仓库层不读
16. 嵌套层 nested（0.8.0 M3 · design §3.3/§3.4/§七）：标签 ``nested:<绝对路径>``、
    深度与同层相对路径排序（浅→深）、1–3 层可发现 / 第 4 层不可发现、
    隐藏与噪音目录跳过、符号链接文件与目录不读、``realpath`` 越界跳过、
    ``AGENTS.md`` 同名目录跳过、``NESTED_MAX_DIRS`` / ``REPO_MAX_ROOTS`` 触发的
    发现上限声明页脚与未注入清单、无项目上下文 ⇒ 不读嵌套层
17. 预算分配与文案（0.8.0 M4 · design §五/§八/§十二）：分配顺序倒置
    （project → profile → instance → nested 深层先 → repo 根 primary 在前；输出仍按读序）、
    既有「总量 128 KiB」用例按新契约改写、前言两档优先级文案（管理员层 > 仓库层，
    与 ``tool_use_enforcer`` 同口径）、未注入清单 ≤8 条 + ``…等 N 份``、
    同一棵树连读两轮逐字节相同、无文件 ⇒ 空串不变
"""

from __future__ import annotations

import logging
import os

import pytest

from shepherd.context.agents_md import (
    MAX_FILE_BYTES,
    MAX_TOTAL_BYTES,
    load_agents_md,
)
from shepherd.paths import (
    get_instance_agents_path,
    get_profile_agents_path,
    get_project_agents_path,
)

INSTANCE_HEADING = "## 团队规范 · AGENTS.md（instance）"


@pytest.fixture
def home(tmp_path, monkeypatch):
    """把 ``SHEPHERD_HOME`` 指向临时目录（不碰真实实例数据）。"""
    root = tmp_path / "shepherd-home"
    root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("SHEPHERD_HOME", str(root))
    # profiles 根也要跟着走，否则会读到真实 profiles/<id>/AGENTS.md
    monkeypatch.delenv("SHEPHERD_PROFILES_DIR", raising=False)
    # projects 根同理：conftest 为项目家测试钉了临时目录，这里要回到
    # SHEPHERD_HOME/projects，才能验证「路径跟随 SHEPHERD_HOME」。
    monkeypatch.delenv("SHEPHERD_PROJECTS_DIR", raising=False)
    return root


def _write(path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


# ── 1. 只有实例文件 ────────────────────────────────

def test_instance_only(home):
    _write(home / "AGENTS.md", "实例团队规范：先读文档再动手。\n")

    text = load_agents_md("alpha")

    assert INSTANCE_HEADING in text
    assert "先读文档再动手" in text
    # 只有一份文件 ⇒ 只有一段（实例标题出现一次）
    assert text.count("## 团队规范 · AGENTS.md（") == 1
    # 顺序即优先级，文案必须写明
    assert "越靠后越具体" in text


# ── 2. 实例 + profile ──────────────────────────────

def test_instance_then_profile(home):
    _write(home / "AGENTS.md", "实例级：提交前跑预检。\n")
    _write(home / "profiles" / "alpha" / "AGENTS.md", "alpha 级：只改自己的目录。\n")

    text = load_agents_md("alpha")

    i_instance = text.index("（instance）")
    i_profile = text.index("（profile:alpha）")
    assert i_instance < i_profile, "顺序必须是 instance → profile（由宽到窄）"
    assert text.index("提交前跑预检") < text.index("只改自己的目录")


# ── 3. 三份都有（传 project_id）────────────────────

def test_instance_profile_project_order(home):
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")
    _write(home / "profiles" / "alpha" / "AGENTS.md", "PROFILE-BODY\n")
    _write(home / "projects" / "shepherd" / "AGENTS.md", "PROJECT-BODY\n")

    text = load_agents_md("alpha", project_id="shepherd")

    order = [
        text.index("（instance）"),
        text.index("（profile:alpha）"),
        text.index("（project:shepherd）"),
    ]
    assert order == sorted(order)
    assert text.index("INSTANCE-BODY") < text.index("PROFILE-BODY") < text.index("PROJECT-BODY")


def test_project_ignored_when_project_id_empty(home):
    _write(home / "projects" / "shepherd" / "AGENTS.md", "PROJECT-BODY\n")

    assert load_agents_md("alpha") == ""
    assert "PROJECT-BODY" in load_agents_md("alpha", project_id="shepherd")


# ── 4. 全都不存在 ──────────────────────────────────

def test_nothing_exists_returns_empty(home):
    assert load_agents_md("alpha", project_id="shepherd") == ""


# ── 5. 空白文件跳过 ────────────────────────────────

def test_blank_file_skipped(home):
    _write(home / "AGENTS.md", "   \n\n\t\n")
    _write(home / "profiles" / "alpha" / "AGENTS.md", "PROFILE-BODY\n")

    text = load_agents_md("alpha")

    assert "（instance）" not in text, "空白文件不得产生空标题"
    assert "（profile:alpha）" in text
    assert text.count("## 团队规范 · AGENTS.md（") == 1


# ── 6. 不缓存 ──────────────────────────────────────

def test_no_cache_rereads_every_call(home):
    path = home / "AGENTS.md"
    _write(path, "第一版：先读文档。\n")
    assert "第一版" in load_agents_md("alpha")

    _write(path, "第二版：先写测试。\n")
    second = load_agents_md("alpha")
    assert "第二版" in second
    assert "第一版" not in second


# ── 7. 路径跟随 SHEPHERD_HOME ──────────────────────

def test_paths_follow_shepherd_home(home):
    assert get_instance_agents_path() == os.path.join(str(home), "AGENTS.md")
    assert get_profile_agents_path("alpha") == os.path.join(str(home), "profiles", "alpha", "AGENTS.md")
    assert get_project_agents_path("shepherd") == os.path.join(
        str(home), "projects", "shepherd", "AGENTS.md"
    )
    # 真实 home 里的同名文件绝不能混进来
    assert os.path.expanduser("~/.shepherd/AGENTS.md") != get_instance_agents_path()


# ── 8. 单文件 64 KiB 截断 ──────────────────────────

def test_single_file_truncated_at_64k(home):
    original = "x" * (MAX_FILE_BYTES + 5000)
    _write(home / "AGENTS.md", original)

    text = load_agents_md("alpha")

    assert "已截断，原文" in text
    assert f"原文 {len(original.encode('utf-8'))} 字节" in text
    # 正文被截到 64 KiB 附近（加标题与截断标记，不该到原文大小）
    assert len(text.encode("utf-8")) < MAX_FILE_BYTES + 4096


# ── 9. 非普通文件跳过 ──────────────────────────────

def test_non_regular_file_skipped(home):
    (home / "AGENTS.md").mkdir(parents=True)  # 同名目录
    _write(home / "profiles" / "alpha" / "AGENTS.md", "PROFILE-BODY\n")

    text = load_agents_md("alpha")

    assert "（instance）" not in text
    assert "PROFILE-BODY" in text


def test_broken_symlink_skipped(home):
    (home / "AGENTS.md").symlink_to(home / "missing-target.md")

    assert load_agents_md("alpha") == ""


# ── 10. 只认大写 ───────────────────────────────────

def test_lowercase_agents_md_not_read(home):
    _write(home / "agents.md", "小写文件是私有笔记，不该被当成团队规范。\n")

    assert load_agents_md("alpha") == ""


# ── 11. 总量 128 KiB（0.8.0 契约变更：分配顺序倒置）────────

def test_total_cap_080_contract_change_allocates_project_first(home):
    """0.8.0 **契约变更**（design §八）：总量 128 KiB 的分配顺序倒置，不是放宽或收紧.

    旧行为（0.7.x）：按读序先到先得 ⇒ instance 先进、profile 被截、project 未注入。
    新行为（0.8.0 M4）：按优先级从高到低发配额 ⇒ **project 进、profile 被截、
    instance 未注入**（最具体的管理员层先拿预算，被挤掉的是最宽的层）。
    """
    _write(home / "AGENTS.md", "i" * (MAX_FILE_BYTES - 100))
    _write(home / "profiles" / "alpha" / "AGENTS.md", "p" * (MAX_FILE_BYTES - 100))
    _write(home / "projects" / "shepherd" / "AGENTS.md", "r" * (MAX_FILE_BYTES - 100))

    text = load_agents_md("alpha", project_id="shepherd")

    # 最高优先级 project 整份注入
    assert "（project:shepherd）" in text
    assert "r" * (MAX_FILE_BYTES - 100) in text
    # 次高 profile 被总量截断
    assert "（profile:alpha）" in text
    assert "总注入上限" in text
    # 最低优先级 instance 整份跳过，并在未注入清单里明说
    assert "（instance）" not in text
    assert "以下文件未注入：instance" in text
    # 总量受 128 KiB 约束（标题/说明/截断标记/页脚只占几百字节余量）
    assert len(text.encode("utf-8")) <= MAX_TOTAL_BYTES + 1024
    # 输出仍按读序（instance 缺席 ⇒ profile 在 project 之前）
    assert text.index("（profile:alpha）") < text.index("（project:shepherd）")


# ── 12. 零副作用 ───────────────────────────────────

def test_loading_creates_nothing(home):
    """加载器只读：没有文件时不建文件，有文件时也不建新东西。

    「不创建任何目录或文件」是验收项（design/agents-md.md §七）：
    `paths.get_*_agents_path()` 只返回路径，加载器只 `open(..., "rb")`。
    """
    before = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
    assert load_agents_md("alpha", project_id="shepherd") == ""
    after = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
    assert after == before, "没有文件时不得创建任何目录/文件"

    _write(home / "AGENTS.md", "实例团队规范\n")
    before = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
    assert "实例团队规范" in load_agents_md("alpha", project_id="shepherd")
    after = sorted(p.relative_to(home).as_posix() for p in home.rglob("*"))
    assert after == before, "有文件时也不得创建目录/文件（项目级不存在就不建）"


# ── 13. 非法 id：该层跳过 + warning ─────────────────────

#: 能把路径拼到目录之外 / 拼出第二个名字的 id（design §3.1）。
_BAD_IDS = ["..", ".", "a/b", "a\\b", "/abs", "../alpha", "x\x00y"]


@pytest.mark.parametrize("bad", _BAD_IDS)
def test_invalid_project_id_skips_project_layer(home, caplog, bad):
    """非法 ``project_id`` ⇒ 项目层跳过 + ``logger.warning``（不打正文）."""
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")

    with caplog.at_level(logging.WARNING, logger="shepherd.context.agents_md"):
        text = load_agents_md("alpha", project_id=bad)

    assert "（instance）" in text, "实例层不受影响（只有该层被跳过）"
    assert "（project:" not in text, f"非法 project_id 仍被拼进路径: {bad!r}"
    assert "非法 project_id" in caplog.text
    assert "INSTANCE-BODY" not in caplog.text, "warning 不得打文件内容"


@pytest.mark.parametrize("bad", _BAD_IDS)
def test_invalid_profile_id_skips_profile_layer(home, caplog, bad):
    """非法 ``profile_id`` ⇒ profile 层跳过 + ``logger.warning``（不打正文）."""
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")

    with caplog.at_level(logging.WARNING, logger="shepherd.context.agents_md"):
        text = load_agents_md(bad)

    assert "（instance）" in text, "实例层不受影响（只有该层被跳过）"
    assert "（profile:" not in text, f"非法 profile_id 仍被拼进路径: {bad!r}"
    assert "非法 profile_id" in caplog.text
    assert "INSTANCE-BODY" not in caplog.text, "warning 不得打文件内容"


def test_dotdot_project_id_does_not_reread_instance_file(home, caplog):
    """``project_id='..'``（= ``projects/../AGENTS.md``）不得把实例级那份读第二遍.

    这是「非法 id 校验」要挡住的真实越界形态：修复前它会以
    ``## 团队规范 · AGENTS.md（project:..）`` 再注一次实例文件正文。
    """
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")

    with caplog.at_level(logging.WARNING, logger="shepherd.context.agents_md"):
        text = load_agents_md("alpha", project_id="..")

    assert text.count("## 团队规范 · AGENTS.md（") == 1
    assert "（project:..）" not in text
    assert "INSTANCE-BODY" in text
    assert "非法 project_id" in caplog.text


def test_dotdot_profile_id_does_not_reread_instance_file(home, caplog):
    """``profile_id='..'``（= ``profiles/../AGENTS.md``）同理：只留 instance 一段."""
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")

    with caplog.at_level(logging.WARNING, logger="shepherd.context.agents_md"):
        text = load_agents_md("..")

    assert text.count("## 团队规范 · AGENTS.md（") == 1
    assert "（profile:..）" not in text
    assert "非法 profile_id" in caplog.text


def test_valid_ids_emit_no_warning(home, caplog):
    """正向对照：合法 id（含 ``-`` / 数字 / 字母）照常读，不产生非法 id 告警."""
    _write(home / "profiles" / "agent-a1" / "AGENTS.md", "PROFILE-BODY\n")
    _write(home / "projects" / "project-1a2b3c4d" / "AGENTS.md", "PROJECT-BODY\n")

    with caplog.at_level(logging.WARNING, logger="shepherd.context.agents_md"):
        text = load_agents_md("agent-a1", project_id="project-1a2b3c4d")

    assert "PROFILE-BODY" in text and "PROJECT-BODY" in text
    assert "非法" not in caplog.text


# ── 14. repo_paths 参数（0.8.0 M1）──────────────────────


def test_repo_paths_kwarg_leaves_output_unchanged(home, tmp_path):
    """``repo_paths=`` 是 keyword-only 且 M1 只收下参数：输出与 0.7.x 逐字一致。

    仓库层候选（``<path>/AGENTS.md``）在 0.8.0 M2 落地；这里用**不存在的路径**
    钉住「空 project_id ⇒ 仓库层不成立」「参数收下但本步不改输出」两条契约
    （M2 落地后这两条仍然成立）。
    """
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")
    _write(home / "profiles" / "alpha" / "AGENTS.md", "PROFILE-BODY\n")
    missing_repo = str(tmp_path / "no-such-repo")

    legacy = load_agents_md("alpha")
    assert load_agents_md("alpha", repo_paths=[missing_repo]) == legacy

    with_project = load_agents_md("alpha", project_id="shepherd")
    assert load_agents_md(
        "alpha", project_id="shepherd", repo_paths=(missing_repo,)
    ) == with_project

    with pytest.raises(TypeError):
        load_agents_md("alpha", "shepherd", [missing_repo])  # type: ignore[misc]


# ── 15. 仓库根层 repo（0.8.0 M2 · design §3.2 / §七）────────────


def _make_repo(path, body: str = "REPO-BODY\n"):
    """建一个带 ``AGENTS.md`` 的工程目录，返回其绝对路径。"""
    path.mkdir(parents=True, exist_ok=True)
    _write(path / "AGENTS.md", body)
    return str(path)


def test_repo_root_injected_with_tag_and_order(home, tmp_path):
    """仓库根层候选 ``<path>/AGENTS.md`` ⇒ ``repo:<绝对路径>``，顺序在 profile 之后、project 之前."""
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")
    _write(home / "profiles" / "alpha" / "AGENTS.md", "PROFILE-BODY\n")
    _write(home / "projects" / "shepherd" / "AGENTS.md", "PROJECT-BODY\n")
    repo = _make_repo(tmp_path / "repo-primary")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    heading = f"## 团队规范 · AGENTS.md（repo:{repo}）"
    assert heading in text
    order = [
        text.index("（instance）"),
        text.index("（profile:alpha）"),
        text.index(f"（repo:{repo}）"),
        text.index("（project:shepherd）"),
    ]
    assert order == sorted(order), "顺序必须是 instance → profile → repo → project"
    assert (
        text.index("INSTANCE-BODY")
        < text.index("PROFILE-BODY")
        < text.index("REPO-BODY")
        < text.index("PROJECT-BODY")
    )


def test_repo_root_only_with_project_context(home, tmp_path, caplog):
    """``project_id`` 为空 ⇒ 仓库层不成立（仓库层只在项目上下文里读取，design §六）."""
    repo = _make_repo(tmp_path / "repo-primary")

    assert load_agents_md("alpha", repo_paths=[repo]) == ""

    with caplog.at_level(logging.WARNING, logger="shepherd.context.agents_md"):
        text = load_agents_md("alpha", project_id="..", repo_paths=[repo])
    assert "REPO-BODY" not in text
    assert "（repo:" not in text
    assert "非法 project_id" in caplog.text, "非法 project_id 同样按「没有项目上下文」处理"


def test_repo_paths_follow_passed_order_primary_first(home, tmp_path):
    """多工程路径按传入顺序（primary 在前）—— 不是按名字或 id 排序."""
    primary = _make_repo(tmp_path / "zz-primary", "PRIMARY-BODY\n")
    secondary = _make_repo(tmp_path / "aa-secondary", "SECONDARY-BODY\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[primary, secondary])
    assert text.index(f"（repo:{primary}）") < text.index(f"（repo:{secondary}）")
    assert text.index("PRIMARY-BODY") < text.index("SECONDARY-BODY")

    swapped = load_agents_md("alpha", project_id="shepherd", repo_paths=[secondary, primary])
    assert swapped.index(f"（repo:{secondary}）") < swapped.index(f"（repo:{primary}）")
    assert swapped.index("SECONDARY-BODY") < swapped.index("PRIMARY-BODY")


def test_repo_path_not_absolute_missing_or_not_dir_skipped(home, tmp_path, caplog):
    """不存在 / 相对路径 / 是文件（不是目录）的工程路径 ⇒ 跳过（输出与不传逐字相同）."""
    missing = str(tmp_path / "no-such-repo")
    a_file = tmp_path / "not-a-dir.txt"
    _write(a_file, "just a file\n")
    blank = ""

    legacy = load_agents_md("alpha", project_id="shepherd")
    assert legacy == ""
    with caplog.at_level(logging.DEBUG, logger="shepherd.context.agents_md"):
        text = load_agents_md(
            "alpha",
            project_id="shepherd",
            repo_paths=[missing, "relative/repo", str(a_file), blank],
        )
    assert text == legacy
    assert "跳过" in caplog.text


def test_repo_root_agents_md_missing_or_blank_keeps_output_unchanged(home, tmp_path):
    """工程目录存在但没有 AGENTS.md / 空白文件 ⇒ 不产生空标题，输出逐字不变."""
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")
    empty_repo = tmp_path / "empty-repo"
    empty_repo.mkdir(parents=True)
    blank_repo = _make_repo(tmp_path / "blank-repo", "  \n\t\n")

    baseline = load_agents_md("alpha", project_id="shepherd")
    text = load_agents_md(
        "alpha", project_id="shepherd", repo_paths=[str(empty_repo), blank_repo]
    )
    assert text == baseline
    assert "（repo:" not in text


def test_repo_root_symlink_agents_md_skipped(home, tmp_path):
    """仓库里 ``AGENTS.md`` 是符号链接 ⇒ 不读（``os.lstat`` 普通文件判定，design §七.2）.

    两种形态都钉住：① 指向**仓库外**的凭据文件（lstat + realpath 越界双重拦住）；
    ② 指向**仓库内**的普通文件 —— realpath 仍在工程路径之内，**只有** lstat
    普通文件判定挡得住（反证：把 ``_is_regular_file`` 换成跟随软链的判定 ⇒ 这条必红）。
    """
    outside = tmp_path / "outside-secret.md"
    _write(outside, "OUTSIDE-SECRET\n")
    repo_out = tmp_path / "repo-symlink-out"
    repo_out.mkdir()
    (repo_out / "AGENTS.md").symlink_to(outside)
    assert load_agents_md("alpha", project_id="shepherd", repo_paths=[str(repo_out)]) == ""

    repo_in = tmp_path / "repo-symlink-in"
    repo_in.mkdir()
    _write(repo_in / "notes.md", "IN-REPO-TARGET\n")
    (repo_in / "AGENTS.md").symlink_to(repo_in / "notes.md")
    assert load_agents_md("alpha", project_id="shepherd", repo_paths=[str(repo_in)]) == ""


def test_repo_root_agents_md_directory_skipped(home, tmp_path):
    """仓库里 ``AGENTS.md`` 是同名目录 ⇒ 跳过，其余层照常."""
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")
    repo = tmp_path / "repo-dir"
    (repo / "AGENTS.md").mkdir(parents=True)

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[str(repo)])
    assert "（repo:" not in text
    assert "INSTANCE-BODY" in text


def test_repo_root_candidate_outside_realpath_skipped(home, tmp_path, monkeypatch):
    """候选的 ``realpath`` 不落在工程路径之内 ⇒ 跳过（纵深防御，design §七.3）."""
    repo = _make_repo(tmp_path / "repo-escape")
    real_realpath = os.path.realpath
    candidate = os.path.join(repo, "AGENTS.md")
    escaped = str(tmp_path / "elsewhere" / "AGENTS.md")

    def fake_realpath(path):
        if os.path.abspath(str(path)) == os.path.abspath(candidate):
            return escaped
        return real_realpath(path)

    monkeypatch.setattr("shepherd.context.agents_md.os.path.realpath", fake_realpath)

    assert load_agents_md("alpha", project_id="shepherd", repo_paths=[repo]) == ""


def test_repo_roots_capped_at_repo_max_roots(home, tmp_path, caplog):
    """``REPO_MAX_ROOTS`` 上限：只注入前 8 条工程路径；超出部分进未注入清单 + 日志."""
    from shepherd.context.agents_md import REPO_MAX_ROOTS, _discover_repo_candidates

    assert REPO_MAX_ROOTS == 8, "硬上限冻结为 8（design §3.4：不是配置项）"
    repos = [
        _make_repo(tmp_path / f"repo-{i:02d}", f"REPO-BODY-{i:02d}\n")
        for i in range(REPO_MAX_ROOTS + 2)
    ]

    with caplog.at_level(logging.INFO, logger="shepherd.context.agents_md"):
        text = load_agents_md("alpha", project_id="shepherd", repo_paths=repos)

    for i in range(REPO_MAX_ROOTS):
        assert f"（repo:{repos[i]}）" in text
        assert f"REPO-BODY-{i:02d}" in text
    for overflow in repos[REPO_MAX_ROOTS:]:
        assert f"（repo:{overflow}）" not in text
        assert overflow in caplog.text, "超上限的工程路径不得静默丢弃（至少落日志）"

    candidates, dropped = _discover_repo_candidates(repos)
    assert len(candidates) == REPO_MAX_ROOTS
    assert dropped == [f"repo:{p}" for p in repos[REPO_MAX_ROOTS:]]


def test_bad_repo_paths_do_not_consume_root_quota(home, tmp_path):
    """不存在的工程路径不算「已发现」—— 不占用 ``REPO_MAX_ROOTS`` 配额."""
    from shepherd.context.agents_md import REPO_MAX_ROOTS

    repos = [
        _make_repo(tmp_path / f"repo-{i:02d}", f"REPO-BODY-{i:02d}\n")
        for i in range(REPO_MAX_ROOTS)
    ]

    noise = [str(tmp_path / f"missing-{i}") for i in range(3)]

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=noise + repos)
    assert f"REPO-BODY-{REPO_MAX_ROOTS - 1:02d}" in text



# ── 16. 嵌套层 nested（0.8.0 M3 · design §3.3 / §3.4 / §七）────────────


def test_nested_depth_order_shallow_to_deep(home, tmp_path):
    """嵌套层读序 = (相对深度升序, 相对路径字典序)：浅→深、同层按名；标签 nested:<绝对路径>."""
    repo = _make_repo(tmp_path / "repo-nested", "REPO-BODY\n")
    _write(tmp_path / "repo-nested" / "z" / "AGENTS.md", "NESTED-Z\n")
    _write(tmp_path / "repo-nested" / "a" / "AGENTS.md", "NESTED-A\n")
    _write(tmp_path / "repo-nested" / "b" / "AGENTS.md", "NESTED-B\n")
    _write(tmp_path / "repo-nested" / "a" / "b" / "AGENTS.md", "NESTED-AB\n")
    _write(tmp_path / "repo-nested" / "a" / "b" / "c" / "AGENTS.md", "NESTED-ABC\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    base = tmp_path / "repo-nested"
    expected = [
        f"nested:{base / 'a' / 'AGENTS.md'}",
        f"nested:{base / 'b' / 'AGENTS.md'}",
        f"nested:{base / 'z' / 'AGENTS.md'}",
        f"nested:{base / 'a' / 'b' / 'AGENTS.md'}",
        f"nested:{base / 'a' / 'b' / 'c' / 'AGENTS.md'}",
    ]
    positions = [text.index(label) for label in expected]
    assert positions == sorted(positions), "nested 必须浅→深、同层按相对路径字典序"
    assert text.index(f"（repo:{repo}）") < positions[0], "repo 根必须在 nested 之前"
    assert (
        text.index("REPO-BODY")
        < text.index("NESTED-A")
        < text.index("NESTED-B")
        < text.index("NESTED-Z")
        < text.index("NESTED-AB")
        < text.index("NESTED-ABC")
    )


def test_nested_depth_limit_three_layers(home, tmp_path):
    """1–3 层可发现，第 4 层不可发现（NESTED_MAX_DEPTH=3，根自身是 repo 层）."""
    from shepherd.context.agents_md import NESTED_MAX_DEPTH

    assert NESTED_MAX_DEPTH == 3, "深度上限冻结为 3（design §3.4：不是配置项）"

    repo = _make_repo(tmp_path / "repo-depth", "REPO-BODY\n")
    base = tmp_path / "repo-depth"
    _write(base / "l1" / "AGENTS.md", "DEPTH-1\n")
    _write(base / "l1" / "l2" / "AGENTS.md", "DEPTH-2\n")
    _write(base / "l1" / "l2" / "l3" / "AGENTS.md", "DEPTH-3\n")
    _write(base / "l1" / "l2" / "l3" / "l4" / "AGENTS.md", "DEPTH-4\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    assert "DEPTH-1" in text and "DEPTH-2" in text and "DEPTH-3" in text
    assert "DEPTH-4" not in text, "第 4 层目录不可发现"
    assert str(base / "l1" / "l2" / "l3" / "l4" / "AGENTS.md") not in text


def test_nested_skips_hidden_and_noise_directories(home, tmp_path):
    """隐藏目录与噪音目录（node_modules / __pycache__ / dist / build / target / coverage）不进入."""
    repo = _make_repo(tmp_path / "repo-skip", "REPO-BODY\n")
    base = tmp_path / "repo-skip"
    skipped = [
        ".hidden",
        ".git",
        ".venv",
        "node_modules",
        "__pycache__",
        "dist",
        "build",
        "target",
        "coverage",
    ]
    for name in skipped:
        _write(base / name / "AGENTS.md", f"SKIPPED-{name}\n")
    _write(base / "services" / "AGENTS.md", "VISIBLE-NESTED\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    assert "VISIBLE-NESTED" in text
    for name in skipped:
        assert f"SKIPPED-{name}" not in text, f"不得进入 {name}/"
        assert str(base / name / "AGENTS.md") not in text


def test_nested_symlink_file_and_directory_skipped(home, tmp_path):
    """符号链接 AGENTS.md 不读；符号链接目录不进入（含指向仓库内的软链目录）."""
    outside_dir = tmp_path / "outside-dir"
    _write(outside_dir / "AGENTS.md", "OUTSIDE-DIR-BODY\n")
    outside_file = tmp_path / "outside-secret.md"
    _write(outside_file, "OUTSIDE-FILE-BODY\n")

    repo = _make_repo(tmp_path / "repo-symlink", "REPO-BODY\n")
    base = tmp_path / "repo-symlink"
    # 符号链接文件 → 仓库外 / 仓库内：两种都不得读
    (base / "sym-file").mkdir()
    (base / "sym-file" / "AGENTS.md").symlink_to(outside_file)
    (base / "sym-inner").mkdir()
    _write(base / "sym-inner" / "notes.md", "INNER-TARGET-BODY\n")
    (base / "sym-inner" / "AGENTS.md").symlink_to(base / "sym-inner" / "notes.md")
    # 符号链接目录 → 仓库外 / 仓库内：都不得进入
    (base / "link-dir-out").symlink_to(outside_dir)
    _write(base / "real-dir" / "AGENTS.md", "REAL-DIR-BODY\n")
    (base / "link-dir-in").symlink_to(base / "real-dir")
    _write(base / "ok" / "AGENTS.md", "OK-NESTED\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    assert "OUTSIDE-FILE-BODY" not in text
    assert "OUTSIDE-DIR-BODY" not in text
    assert "INNER-TARGET-BODY" not in text
    assert str(base / "sym-file" / "AGENTS.md") not in text
    assert str(base / "sym-inner" / "AGENTS.md") not in text
    assert str(base / "link-dir-out") not in text
    assert "OK-NESTED" in text and "REAL-DIR-BODY" in text
    # 仓库内软链目录不得造成 real-dir 的 AGENTS.md 被注入两次
    assert text.count("REAL-DIR-BODY") == 1


def test_nested_candidate_outside_realpath_skipped(home, tmp_path, monkeypatch):
    """嵌套候选的 realpath 不落在工程路径内 ⇒ 跳过（纵深防御，design §七.3）."""
    repo = _make_repo(tmp_path / "repo-nested-escape", "REPO-BODY\n")
    _write(tmp_path / "repo-nested-escape" / "sub" / "AGENTS.md", "ESCAPED-BODY\n")
    _write(tmp_path / "repo-nested-escape" / "ok" / "AGENTS.md", "OK-BODY\n")

    real_realpath = os.path.realpath
    candidate = os.path.join(repo, "sub", "AGENTS.md")
    escaped = str(tmp_path / "elsewhere" / "AGENTS.md")

    def fake_realpath(path):
        if os.path.abspath(str(path)) == os.path.abspath(candidate):
            return escaped
        return real_realpath(path)

    monkeypatch.setattr("shepherd.context.agents_md.os.path.realpath", fake_realpath)

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])
    assert "ESCAPED-BODY" not in text
    assert "OK-BODY" in text


def test_nested_agents_md_directory_skipped(home, tmp_path, caplog):
    """嵌套目录里 ``AGENTS.md`` 是同名目录 ⇒ 跳过，其余嵌套照常."""
    repo = _make_repo(tmp_path / "repo-nested-dir", "REPO-BODY\n")
    base = tmp_path / "repo-nested-dir"
    (base / "sub" / "AGENTS.md").mkdir(parents=True)
    _write(base / "other" / "AGENTS.md", "OTHER-NESTED\n")

    with caplog.at_level(logging.DEBUG, logger="shepherd.context.agents_md"):
        text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    assert "OTHER-NESTED" in text
    assert str(base / "sub" / "AGENTS.md") not in text


def test_nested_max_dirs_footer_declares_limit(home, tmp_path):
    """``NESTED_MAX_DIRS`` 触发：扫描到顶即停，页脚含发现上限声明与未注入清单."""
    from shepherd.context.agents_md import NESTED_MAX_DIRS

    assert NESTED_MAX_DIRS == 200, "目录数上限冻结为 200（design §3.4：不是配置项）"

    repo = _make_repo(tmp_path / "repo-wide", "REPO-BODY\n")
    base = tmp_path / "repo-wide"
    total = NESTED_MAX_DIRS + 5
    for i in range(total):
        _write(base / f"dir-{i:03d}" / "AGENTS.md", f"WIDE-{i:03d}\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    assert "团队规范发现上限" in text
    assert f"≤{NESTED_MAX_DIRS} 目录" in text
    assert f"以下文件未注入：nested:{repo}" in text
    # 根目录本身占 1 个检查名额 ⇒ 前 199 个子目录进、后面的目录不被扫描
    assert "WIDE-000" in text
    assert f"（nested:{base / 'dir-000' / 'AGENTS.md'}）" in text
    assert f"WIDE-{NESTED_MAX_DIRS - 2:03d}" in text
    assert f"WIDE-{NESTED_MAX_DIRS - 1:03d}" not in text
    assert f"WIDE-{total - 1:03d}" not in text


def test_repo_max_roots_footer_declares_limit(home, tmp_path):
    """``REPO_MAX_ROOTS`` 触发：页脚含发现上限声明与未注入清单（与 repo 层对齐）."""
    from shepherd.context.agents_md import REPO_MAX_ROOTS

    repos = [
        _make_repo(tmp_path / f"repo-cap-{i:02d}", f"CAP-REPO-{i:02d}\n")
        for i in range(REPO_MAX_ROOTS + 2)
    ]

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=repos)

    assert "团队规范发现上限" in text
    assert f"≤{REPO_MAX_ROOTS} 个仓库路径" in text
    assert f"以下文件未注入：repo:{repos[REPO_MAX_ROOTS]}、repo:{repos[REPO_MAX_ROOTS + 1]}" in text
    for overflow in repos[REPO_MAX_ROOTS:]:
        assert f"CAP-REPO-{overflow[-2:]}" not in text


def test_nested_not_read_without_project_context(home, tmp_path, caplog):
    """没有项目上下文（project_id 空 / 非法）⇒ ③ repo 与 ④ nested 都不读."""
    repo = _make_repo(tmp_path / "repo-no-project", "REPO-BODY\n")
    _write(tmp_path / "repo-no-project" / "sub" / "AGENTS.md", "NESTED-BODY\n")

    assert load_agents_md("alpha", repo_paths=[repo]) == ""

    with caplog.at_level(logging.WARNING, logger="shepherd.context.agents_md"):
        text = load_agents_md("alpha", project_id="..", repo_paths=[repo])
    assert "NESTED-BODY" not in text
    assert "（nested:" not in text
    assert "非法 project_id" in caplog.text


def test_nested_reads_only_inside_project_path_boundary(home, tmp_path):
    """同级前缀兄弟目录（``repo2`` 对 ``repo``）不在扫描范围内，绝不越出工程路径."""
    repo = _make_repo(tmp_path / "repo", "REPO-BODY\n")
    _make_repo(tmp_path / "repo2" / "sub", "SIBLING-BODY\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])
    assert "SIBLING-BODY" not in text
    assert str(tmp_path / "repo2") not in text


# ── 17. 预算分配与文案（0.8.0 M4 · design §五 / §八 / §十二）────────────


def test_preamble_two_tier_precedence(home):
    """前言明写两档优先级（design §五）：管理员层 > 仓库层，同层内靠后更具体."""
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")

    text = load_agents_md("alpha")

    assert "instance → profile → repo → nested → project" in text
    assert "**管理员层**（instance / profile / project）" in text
    assert "**仓库层**（repo / nested，内容随仓库走）" in text
    assert "管理员层 project > profile > instance" in text
    assert "仓库层目录越深越具体（nested > repo）" in text
    assert "越靠后越具体" in text


def test_preamble_matches_tool_use_enforcer_two_tiers(home):
    """冲突句与 ``tool_use_enforcer`` 同口径（design §五）：管理员规范排在仓库规范之前."""
    from shepherd.gateway.tool_use_enforcer import ENFORCEMENT_OPENAI_GPT6

    _write(home / "AGENTS.md", "INSTANCE-BODY\n")
    text = load_agents_md("alpha")

    assert "管理员规范（项目 / Profile / 实例 `AGENTS.md`）" in ENFORCEMENT_OPENAI_GPT6
    assert "仓库规范（`repo` / `nested` `AGENTS.md`）" in ENFORCEMENT_OPENAI_GPT6
    assert ENFORCEMENT_OPENAI_GPT6.index("管理员规范") < ENFORCEMENT_OPENAI_GPT6.index(
        "仓库规范"
    )
    assert text.index("管理员层") < text.index("仓库层")


def test_budget_allocates_nested_before_repo_and_deep_before_shallow(home, tmp_path):
    """分配顺序 nested（深层先）> repo 根；输出仍按读序（浅→深，repo 在前）."""
    _write(home / "AGENTS.md", "i" * (MAX_FILE_BYTES - 100))
    repo = _make_repo(tmp_path / "repo-order", "R" * (MAX_FILE_BYTES - 100))
    base = tmp_path / "repo-order"
    _write(base / "services" / "AGENTS.md", "S" * (MAX_FILE_BYTES - 100))
    _write(base / "services" / "api" / "AGENTS.md", "DEEP-BODY\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    # 分配：instance（管理员层）→ nested 深度 2（小，整份进）→ nested 深度 1（被截）
    #       → repo 根（配额已耗尽，整份跳过）
    assert "DEEP-BODY" in text
    assert "总注入上限" in text
    assert "R" * (MAX_FILE_BYTES - 100) not in text
    assert "（repo:" not in text
    assert f"以下文件未注入：repo:{repo}" in text
    # 输出仍按读序：repo 根在前、nested 浅→深
    shallow_heading = f"（nested:{base / 'services' / 'AGENTS.md'}）"
    deep_heading = f"（nested:{base / 'services' / 'api' / 'AGENTS.md'}）"
    assert shallow_heading in text and deep_heading in text
    assert text.index(shallow_heading) < text.index(deep_heading)


def test_format_uninjected_caps_at_eight_and_reports_total():
    """未注入清单 ≤8 条标签，超出写 ``…等 N 份``（N = 全部未注入份数，design §八.4）."""
    from shepherd.context.agents_md import MAX_UNINJECTED_LISTED, _format_uninjected

    assert MAX_UNINJECTED_LISTED == 8
    labels = [f"repo:/srv/r{i}" for i in range(10)]

    capped = _format_uninjected(labels)
    for i in range(8):
        assert f"repo:/srv/r{i}" in capped
    assert "repo:/srv/r8" not in capped and "repo:/srv/r9" not in capped
    assert capped.endswith("…等 10 份")
    assert _format_uninjected(labels[:8]) == "、".join(labels[:8])


def test_discovery_overflow_list_capped_at_eight_with_total_count(home, tmp_path):
    """发现上限触发的未注入清单最多列 8 条，超出写 ``…等 N 份``."""
    from shepherd.context.agents_md import REPO_MAX_ROOTS

    repos = [
        _make_repo(tmp_path / f"cap-{i:02d}", f"CAP-{i:02d}\n")
        for i in range(REPO_MAX_ROOTS + 10)
    ]

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=repos)

    footer = next(ln for ln in text.splitlines() if "团队规范发现上限" in ln)
    assert "以下文件未注入：" in footer
    assert "…等 10 份" in footer
    assert footer.count("repo:") == 8
    # 溢出的是 repos[8..17] 共 10 条：列前 8 条（repos[8..15]），其余折叠成计数
    assert f"repo:{repos[15]}" in footer
    assert f"repo:{repos[16]}" not in footer


def test_total_cap_skipped_list_capped_at_eight_with_total_count(home, tmp_path):
    """总量上限触发的未注入清单同样 ≤8 条 + ``…等 N 份``（N = 全部未注入份数）."""
    _write(home / "projects" / "shepherd" / "AGENTS.md", "p" * (MAX_FILE_BYTES - 100))
    _write(home / "profiles" / "alpha" / "AGENTS.md", "q" * (MAX_FILE_BYTES - 100))
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")
    repo = tmp_path / "repo-many"
    repo.mkdir()
    for i in range(10):
        _write(repo / f"d{i:02d}" / "AGENTS.md", f"NESTED-{i:02d}\n")
    _write(repo / "AGENTS.md", "REPO-BODY\n")

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[str(repo)])

    # project 整份 + profile 被截 ⇒ 配额耗尽；instance + 10 nested + repo 根 = 12 份未注入
    assert "（project:shepherd）" in text
    assert "（profile:alpha）" in text
    assert "（instance）" not in text
    assert "NESTED-00" not in text
    footer = next(ln for ln in text.splitlines() if "以下文件未注入：" in ln)
    assert "…等 12 份" in footer
    assert footer.count("nested:") == 7  # 8 条里第 1 条是 instance，余下 7 条 nested
    assert str(repo / "d06" / "AGENTS.md") in footer
    assert str(repo / "d07" / "AGENTS.md") not in footer
    assert f"repo:{repo}" not in footer


def test_same_tree_twice_is_byte_identical(home, tmp_path):
    """同一棵树连读两轮 ⇒ 输出逐字节相同（前缀稳定性，design §十）."""
    _write(home / "AGENTS.md", "INSTANCE-BODY\n")
    _write(home / "profiles" / "alpha" / "AGENTS.md", "PROFILE-BODY\n")
    _write(home / "projects" / "shepherd" / "AGENTS.md", "PROJECT-BODY\n")
    repo = _make_repo(tmp_path / "repo-stable", "REPO-BODY\n")
    base = tmp_path / "repo-stable"
    _write(base / "b" / "AGENTS.md", "NESTED-B\n")
    _write(base / "a" / "AGENTS.md", "NESTED-A\n")
    _write(base / "a" / "deep" / "AGENTS.md", "NESTED-A-DEEP\n")

    first = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])
    second = load_agents_md("alpha", project_id="shepherd", repo_paths=[repo])

    assert first == second
    assert first.encode("utf-8") == second.encode("utf-8")
    assert first != ""


def test_no_files_with_repo_paths_returns_empty_string(home, tmp_path):
    """没有任何文件（含给了 repo_paths）⇒ 仍返回空串（一个字节都不加）."""
    repo = tmp_path / "empty-repo"
    repo.mkdir()

    text = load_agents_md("alpha", project_id="shepherd", repo_paths=[str(repo)])

    assert text == ""
    assert "管理员层" not in text
