"""Shared test fixtures for Shepherd."""

from __future__ import annotations

import importlib
import os
import tempfile

import pytest

from shepherd.gateway import review_insight_inbox as ri
from shepherd.tools.registry import ToolRegistry
from shepherd.tools.tool_policy import CLASS_READ, RISK_READ_ONLY, declare

# ── 会话级：在**任何测试模块被导入之前**把"实例数据目录"整组摘走 ────────────
# 为什么必须在 import 期做（不能只靠下面的 autouse fixture）：
# `shepherd.gateway.run_feishu` 这类模块在 **import 期**就把 DB 路径读成了模块常量，
# 并**构造了持有路径的对象**（`backend` / `context_builder` / `gateway` /
# `review_agent`，其中 `ApprovalEngine()` 会在模块级直接 `sqlite3.connect()`）。
# pytest 的 autouse fixture 要等用例执行才跑 —— 那时 import 早已完成，改环境变量
# 救不回来（对象里的路径改不掉）。
#
# 🔴 为什么**必须连 `HOME` 一起改**：框架里还有一批模块把默认值写成了
# `expanduser("~/.shepherd/data/…")`，**不走 paths 出口**
# （`process/requirement_log.py`、`cron/storage.py`、`context/builder.py` …）——
# 只钉 `SHEPHERD_*` 环境变量挡不住它们。（`approval/engine.py` 已收口到 paths 出口
# 并自建父目录，不再在手拼簇里 —— 那条路径正是「全新机器首次启动即崩」的根因。）
# 这条隔离保证与 `test_import_smoke` 顶部那段**同源**（那里是同一问题的局部修法：
# "HOME → 临时目录，这一条不可省"），这里把它**推广到整个测试会话**。
#
# 不这么做的后果（实测）：跑一遍测试就在**开发者家目录**留下
# `~/.shepherd/data/*.db-wal/-shm`；HOME 换个地方（CI / 别的 coding 工具 /
# 另一个 profile）还会凭空造出一批**空库** —— 那个空壳 `flow.db` 正是
# "本机有生产库"判据误判的来源（见 `test_project_paths`）。
#
# ⚠️ `SHEPHERD_HOME` 反过来**钉住真身**（在改 HOME **之前**取）：profiles / skills
#    仍在真实数据目录里，`run_feishu` 导入时要读真实 profile 配置 —— 改了它会全线
#    导入失败。所以只看两个变量：`HOME`（`~` 展开）走临时，`SHEPHERD_HOME` 走真身。
_TEST_HOME = tempfile.mkdtemp(prefix="shepherd-test-home-")
_TEST_DATA_DIR = os.path.join(_TEST_HOME, ".shepherd", "data")
# 目录必须先存在：`ApprovalEngine()` 等在 import 期就 connect，
# 父目录不存在会 `unable to open database file`（假红）。
os.makedirs(_TEST_DATA_DIR, exist_ok=True)

os.environ.setdefault("SHEPHERD_HOME", os.path.expanduser("~/.shepherd"))
os.environ["HOME"] = _TEST_HOME
for _env_var, _file_name in (
    ("SHEPHERD_DB_PATH", "memory.db"),
    ("SHEPHERD_RUNTIME_DB_PATH", "runtime.db"),
    ("SHEPHERD_FLOW_DB_PATH", "flow.db"),
    ("SHEPHERD_AUDIT_DB_PATH", "audit.db"),
    # 身份账本：飞书入口解析（union_id → uid）会建号 / 写绑定 —— 测试绝不能落进
    # 真实 `~/.shepherd/data/identity.db`（那会把 `ou_test` 之类写进生产账本）。
    ("SHEPHERD_IDENTITY_DB", "identity.db"),
):
    os.environ[_env_var] = os.path.join(_TEST_DATA_DIR, _file_name)

# 项目家根（#26c）**会话级**也钉到临时目录：上面那个 autouse 夹具是**用例级**的，
# 而「测试里起子进程」（CLI 端到端）继承的是 ``os.environ`` —— 没有这条兜底时，
# 在 collect / import 阶段起的子进程会写进**真实**实例目录。
os.environ.setdefault(
    "SHEPHERD_PROJECTS_DIR", os.path.join(_TEST_HOME, ".shepherd", "projects")
)
# 工作区根（#t/workspace 单团队）**会话级**同样钉到临时目录：完成闸门
# （workspace/gate.py）会读 ``SHEPHERD_WORKSPACE`` / ``workspace.mode`` 推导出的
# 团队根 —— 不隔离的话，开发者机器上**真实**的 scratch/ 会让「故事完成」类用例
# 因为别人的临时文件而假红（也会让测试读到生产知识库）。
os.environ.setdefault(
    "SHEPHERD_WORKSPACE", os.path.join(_TEST_HOME, ".shepherd", "workspaces", "team")
)


def _temp_db_path(tmp_path, *parts: str) -> str:
    """临时库路径 —— **先把父目录建好**再返回。

    `sqlite3.connect()` **不会**创建目录：父目录不存在就是
    ``unable to open database file``。而这些环境变量会被**子进程继承**
    （护栏 `test_import_smoke` 就是拿 `dict(os.environ)` 起子进程的），
    于是"环境里恰有个指向不存在目录的变量"会让**无关的**护栏**假红** ——
    本次正是这样踩到的：加了 memory 隔离之后，`shepherd.gateway.run_feishu`
    的 import 链（`gateway/router.py` 的默认 `memory.db`）在子进程里连不上库。

    隔离用的路径**必须能被连接**，否则隔离本身就成了假红来源。
    """
    path = tmp_path.joinpath(*parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)


@pytest.fixture(autouse=True)
def _isolate_audit_db(tmp_path, monkeypatch):
    """Point the audit logger at a temp file so tests never touch production
    ~/.shepherd/data/audit.db (mirrors SHEPHERD_RUNTIME_DB_PATH isolation)."""
    monkeypatch.setenv(
        "SHEPHERD_AUDIT_DB_PATH",
        _temp_db_path(tmp_path, "audit-test", "audit.db"),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_flow_db(tmp_path, monkeypatch):
    """Point flow.db at a temp file so tests never touch production
    ~/.shepherd/data/flow.db.

    Why this is autouse: the gateway wires avatar (incarnation) lifecycle into
    the session create/end paths, and that state lives in flow.db. Any test
    that drives ``GatewayCore``/``SessionManager`` would otherwise write
    incarnation rows into the real instance database.

    ⚠️ Two distinct module objects can exist for the same file
    (``shepherd.flow.db`` via src/ on sys.path, ``src.shepherd.flow.db`` via the
    repo root) — patch both, since ``avatar._connect`` reads ``DB_PATH`` at call
    time either way. Tests that want their own flow.db still win: they
    monkeypatch the same attributes afterwards.

    ⚠️ **环境变量是第二条入口，必须一起覆盖**：会话级只把
    ``SHEPHERD_FLOW_DB_PATH`` 钉到**共享**的 ``<test data dir>/flow.db``（见本文件
    顶部），而 ``paths.get_flow_db_path()`` 是**调用期**读环境变量的 ——
    ``cron/scheduler.py::_run_backup()``、story carrier 等都走这条出口。只 patch
    模块属性的话，这些调用方会读到那份**跨用例共享**的文件：先跑的用例建过它、
    但只有部分表 ⇒ 备份逐表核对 14 张状态表时缺表 ⇒ ``status="incomplete"``
    （实测：单文件跑 43 passed，全量跑才红 —— 顺序相关的假红）。
    两条入口同时钉住，隔离才闭环。
    """
    flow_path = str(tmp_path / "flow-test.db")
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", flow_path)
    for name in ("shepherd.flow.db", "src.shepherd.flow.db"):
        try:
            module = importlib.import_module(name)
        except Exception:  # pragma: no cover - the src.* alias is optional
            continue
        monkeypatch.setattr(module, "DB_PATH", flow_path)
        monkeypatch.setattr(module, "FLOW_DB_PATH", flow_path)
    yield flow_path


@pytest.fixture(autouse=True)
def _isolate_runtime_db(tmp_path, monkeypatch):
    """Point the **runtime** DB at a temp file so tests never create/write the
    developer's ``~/.shepherd/data/runtime.db``.

    Why this is autouse: 这条路径由**调用期**解析（``paths.get_runtime_db_path()``）
    —— 审批库 / 系统消息登记 / 复盘结论收件箱 / cron 都走它。不隔离就会打开实例
    真库：留下 ``-wal`` / ``-shm`` 边车文件，在干净机器上则是**凭空造库**。
    （会话级兜底见本文件顶部：import 期就把路径摘到临时目录。）
    """
    monkeypatch.setenv(
        "SHEPHERD_RUNTIME_DB_PATH",
        _temp_db_path(tmp_path, "runtime-test", "runtime.db"),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_cot_state_file(tmp_path, monkeypatch):
    """把 CoT 孤儿收尾状态文件钉到临时目录.

    Why this is autouse: ``feishu_cot._register_orphan()`` 在**每次拿到 cot_id 时**
    都会落盘。测试里用 MagicMock 冒充适配器（``cot_create_sync().get()`` 返回
    MagicMock）就会把 ``<MagicMock …>`` 写成 cot_id —— 没隔离时直接写进
    ``<实例>/data/feishu-cot-open.json``，于是**每次网关启动**都拿假 ID 去补收尾，
    稳定刷 WARN 且永远收不掉（2026-12-03 实例文件里实测 3 条 oc_test/oc_demo）。

    两条入口一起钉：环境变量（``state_path()`` 调用期读）＋ 模块级全局 override
    （``set_state_path()`` 是进程级全局，用例之间会泄漏）。
    """
    monkeypatch.setenv(
        "SHEPHERD_FEISHU_COT_STATE", str(tmp_path / "feishu-cot-open.json")
    )
    for name in ("shepherd.gateway.feishu_cot", "src.shepherd.gateway.feishu_cot"):
        try:
            module = importlib.import_module(name)
        except Exception:  # pragma: no cover - the src.* alias is optional
            continue
        module.set_state_path("")
        # 登记表也是进程级全局：上个用例留下的 CotSession 会让本用例
        # ``tool_start()`` 直接返回 True（以为气泡还开着），文本工具组就不发了
        # —— 实测表现为 test_status_reporter 的「一条消息」用例随执行顺序红/绿。
        module.reset()
    yield
    for name in ("shepherd.gateway.feishu_cot", "src.shepherd.gateway.feishu_cot"):
        try:
            module = importlib.import_module(name)
        except Exception:  # pragma: no cover
            continue
        module.set_state_path("")
        module.reset()


@pytest.fixture(autouse=True)
def _isolate_memory_db(tmp_path, monkeypatch):
    """Point the **memory** DB at a temp file so tests never create/write the
    developer's ``~/.shepherd/data/memory.db``（出口同为 ``SHEPHERD_DB_PATH``）."""
    monkeypatch.setenv(
        "SHEPHERD_DB_PATH",
        _temp_db_path(tmp_path, "memory-test", "memory.db"),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_system_message_db(tmp_path, monkeypatch):
    """Point the gateway **system-message registry** at a temp file so tests never
    tag rows in the production ``~/.shepherd/data/runtime.db``.

    Why this is autouse: the registry is written by the delivery layer
    (``DeliveryEngine.deliver`` ⇒ ``record_outbound``) whenever a Feishu-bound
    send succeeds, so any test that drives the delivery engine with a fake
    adapter would otherwise write into the live runtime DB.
    """
    monkeypatch.setenv(
        "SHEPHERD_SYSTEM_MESSAGE_DB_PATH",
        _temp_db_path(tmp_path, "system-messages-test", "runtime.db"),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_review_insight_db(tmp_path, monkeypatch):
    """Point the gateway **review-insight inbox** at a temp file so tests never
    queue review conclusions into the production ``~/.shepherd/data/runtime.db``.

    Why this is autouse: the learning-review loop (``learning_task``) writes its
    conclusion items into that inbox whenever a review round runs, and the inbox
    falls back to the runtime DB when unset — a test that drives the loop would
    otherwise leave rows in the live instance database.
    """
    monkeypatch.setenv(
        ri.ENV_DB_PATH,
        _temp_db_path(tmp_path, "review-insight-test", "runtime.db"),
    )
    yield


@pytest.fixture(autouse=True)
def _isolate_flute_closure_state():
    """投递归属的**声明 / 待答 / 未闭合**是进程级状态（跨回合 —— 生产语义如此）。

    用例之间必须隔离：它就是**进程级**的，一个用例发出的 ``feedback``（或登记的
    声明）会在**别的**用例里被 ``closure_notice()`` 注入入站正文（实测：``待答=peer-b``
    漏进协议协商用例，把逐字断言的正文弄脏）。逐条清干净，短命状态不跨用例。
    """
    try:
        from shepherd import flute_closure
    except Exception:  # pragma: no cover - 导入环兜底
        yield
        return
    flute_closure.reset_state()
    yield
    flute_closure.reset_state()


@pytest.fixture(autouse=True)
def _isolate_projects_dir(tmp_path, monkeypatch):
    """把**项目家**根（``$SHEPHERD_HOME/projects``）钉到临时目录。

    Why this is autouse: 自 #26c 起「第一次挂路径 / 第一次建 issue」会在磁盘上落
    ``projects/<id>/project.yaml``（见 design/project-home.md）。不隔离的话，跑一遍
    测试就会在**真实实例目录**里造出一批 ``project-xxxxxxxx/``。

    🔴 用**环境变量**（``SHEPHERD_PROJECTS_DIR``）而不是 monkeypatch 模块属性：
    CLI 端到端用例用 ``subprocess`` 起 ``python -m shepherd.cli``，
    ``env={**os.environ}`` 会继承环境变量而**不会**继承进程内的模块补丁 ——
    实测漏掉这条时真的在 ``~/.shepherd/projects/`` 里落了两个测试项目。
    """
    root = str(tmp_path / "projects")
    monkeypatch.setenv("SHEPHERD_PROJECTS_DIR", root)
    yield root


@pytest.fixture
def registry():
    """Return an empty ToolRegistry."""
    return ToolRegistry()


@pytest.fixture
def echo_tool():
    """A minimal tool that echoes its input."""
    async def _echo(text: str = "hello") -> str:
        return f"echo: {text}"

    return {
        "name": "echo",
        "description": "Echo back the input",
        "input_schema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Text to echo"},
            },
            "required": [],
        },
        "handler": _echo,
        # 注册入口 fail-closed：没有策略声明的工具装不进去（见
        # ``tools/registry.py::register``）。夹具标 ``conditional=True`` —— 它是
        # 探针，不是基座工具，免得别处的防漂移守卫把它当成漏注册。
        "policy": declare(
            tool="echo",
            sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            conditional=True,
        ),
    }


@pytest.fixture
def failing_tool():
    """A tool that always raises an exception."""
    async def _fail(**kwargs) -> str:
        raise RuntimeError("simulated tool failure")

    return {
        "name": "failer",
        "description": "Always fails",
        "input_schema": {"type": "object", "properties": {}},
        "handler": _fail,
        "policy": declare(
            tool="failer",
            sole={"risk": RISK_READ_ONLY, "summary_turn": True, "class": CLASS_READ},
            conditional=True,
        ),
    }


@pytest.fixture
def base_config():
    """Minimal config dict used by agent_loop."""
    return {
        "model": "test-model",
        "base_url": "http://localhost",
        "max_turns": 5,
    }
