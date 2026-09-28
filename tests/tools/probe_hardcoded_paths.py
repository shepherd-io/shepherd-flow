"""体检：把 `SHEPHERD_HOME` 指到别处，看这 12 处硬编码**跟不跟走**。

判据：`SHEPHERD_HOME` 是"数据目录搬家的唯一开关"（`paths.py` 的出口全从它推导）。
换了它之后仍解析到**老家**的，就是"半迁移"隐患 —— 静默、没有任何报错。
"""

from __future__ import annotations

import importlib
import os
import tempfile

# 🔴 `HOME` 也要摘走：`create_audit_logger()` 这类函数**建库是即时的**（不是懒连接），
# 探针一旦让它们解析到家目录，就会在你自己的家目录里**造出一个真库**。
# HOME 指到临时 ⇒ 同样的信号（"它只看 HOME、不看 SHEPHERD_HOME"）且零副作用。
PROBE_HOME = tempfile.mkdtemp(prefix="probe-home-")
os.environ["HOME"] = PROBE_HOME

PROBE = tempfile.mkdtemp(prefix="shepherd-home-probe-")
os.environ["SHEPHERD_HOME"] = PROBE
os.environ.pop("SHEPHERD_DATA_DIR", None)
# 四个库的显式覆盖也清掉：只看"默认值"这一条腿
for var in (
    "SHEPHERD_DB_PATH",
    "SHEPHERD_RUNTIME_DB_PATH",
    "SHEPHERD_FLOW_DB_PATH",
    "SHEPHERD_AUDIT_DB_PATH",
):
    os.environ.pop(var, None)

#: "家目录派生"的落点 —— 命中它 = 该处只认 `~`、不认 `SHEPHERD_HOME`
HOME_PREFIX = os.path.join(PROBE_HOME, ".shepherd")
print(f"探针 SHEPHERD_HOME = {PROBE}")
print(f"探针 HOME          = {PROBE_HOME}")
print("（命中「家目录派生」= 换 SHEPHERD_HOME 它不跟走）\n")

rows: list[tuple[str, str, str]] = []


def probe(label: str, path: str) -> None:
    resolved = os.path.abspath(os.path.expanduser(str(path)))
    if resolved.startswith(PROBE):
        verdict = "✅ 跟走"
    elif resolved.startswith(HOME_PREFIX):
        verdict = "❌ 家目录派生"
    else:
        verdict = "⚠️ 第三方路径"
    rows.append((label, resolved, verdict))


# ① 模块级常量
engine = importlib.import_module("shepherd.approval.engine")
probe("approval/engine.py DEFAULT_DB_PATH", engine.DEFAULT_DB_PATH)
probe("approval/engine.py 取库路径（含 env 腿）", engine._db_path() if hasattr(engine, "_db_path") else engine.DEFAULT_DB_PATH)

cron_storage = importlib.import_module("shepherd.cron.storage")
probe("cron/storage.py RUNTIME_DB_PATH（常量）", cron_storage.RUNTIME_DB_PATH)
if hasattr(cron_storage, "_get_db_path"):
    probe("cron/storage.py _get_db_path()", cron_storage._get_db_path())

req = importlib.import_module("shepherd.process.requirement_log")
probe("process/requirement_log.py FLOW_DB_PATH", req.FLOW_DB_PATH)

db_query = importlib.import_module("shepherd.tools.db_query")
if hasattr(db_query, "_data_dir"):
    probe("tools/db_query.py 数据目录", db_query._data_dir())

# ② 函数型
pc = importlib.import_module("shepherd.flow.project_context")
probe("flow/project_context.audit_db_path()", pc.audit_db_path())

sg = importlib.import_module("shepherd.security.self_guard")
probe("security/self_guard.audit_db_path()", sg.audit_db_path())

audit = importlib.import_module("shepherd.security.audit")
# create_audit_logger 只在构造时存路径（连接是懒的）⇒ 探针不写库；下方仍做家目录指纹对比
try:
    probe("security/audit.create_audit_logger()", audit.create_audit_logger().db_path)
except Exception as exc:  # noqa: BLE001 - 探针不该因单个模块挂掉
    print(f"  （security/audit 探针跳过：{exc}）")

# ③ 出口本身（对照：这些**应该**跟走）
paths = importlib.import_module("shepherd.paths")
probe("paths.get_data_dir()", paths.get_data_dir())
probe("paths.get_memory_db_path()", paths.get_memory_db_path())
probe("paths.get_runtime_db_path()", paths.get_runtime_db_path())
probe("paths.get_flow_db_path()", paths.get_flow_db_path())

# ④ 硬编码簇（模块内联，无出口）：直接看源码里那一行解析成什么
ts = importlib.import_module("shepherd.tools.write_signal")  # noqa: F841 - 仅确认模块可导入
probe("tools/write_signal.py 内联 memory.db", "~/.shepherd/data/memory.db")

width = max(len(label) for label, _, _ in rows)
for label, resolved, verdict in rows:
    print(f"  {verdict:12s} {label:{width}s}  →  {resolved}")
