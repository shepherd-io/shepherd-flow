"""路径出口：三个库必须**整组**跟着 `SHEPHERD_HOME` 搬。

半迁移是**静默**的 —— 只要有一个库自己拼 `~/.shepherd/...`，改了 `SHEPHERD_HOME`
之后进程照跑、数据却分了家，没有任何一处会报错（只是"数据看起来不见了"）。
设计依据：`docs/design/configuration.md` §三「路径解析」。
"""

from __future__ import annotations

import os
import subprocess
import sys

from shepherd import paths


def test_three_db_paths_follow_shepherd_home(monkeypatch, tmp_path):
    """`SHEPHERD_HOME` 一改，记忆库 / 运行时库 / 流程库**整组**跟着搬。"""
    monkeypatch.setenv("SHEPHERD_HOME", str(tmp_path))
    for name in ("SHEPHERD_DB_PATH", "SHEPHERD_RUNTIME_DB_PATH", "SHEPHERD_FLOW_DB_PATH"):
        monkeypatch.delenv(name, raising=False)

    data = str(tmp_path / "data")
    assert paths.get_data_dir() == data
    assert paths.get_memory_db_path() == os.path.join(data, "memory.db")
    assert paths.get_runtime_db_path() == os.path.join(data, "runtime.db")
    assert paths.get_flow_db_path() == os.path.join(data, "flow.db")


def test_flow_db_path_explicit_env_wins(monkeypatch):
    """显式环境变量优先（容器 / 特殊部署用）。"""
    monkeypatch.setenv("SHEPHERD_HOME", "/srv/home")
    monkeypatch.setenv("SHEPHERD_FLOW_DB_PATH", "/srv/elsewhere/flow.db")
    assert paths.get_flow_db_path() == "/srv/elsewhere/flow.db"


def test_flow_db_module_constant_comes_from_the_outlet(tmp_path):
    """`flow/db.py` 的模块常量必须来自**同一个出口**，不自己拼 `~/.shepherd/...`。

    在新进程里验（模块常量是 **import 期**计算的，进程内改环境变量测不到）——
    这条正是"手拼路径"那个缺陷的回归判据：它会跟着 `SHEPHERD_HOME` 走。
    """
    env = {k: v for k, v in os.environ.items() if k != "SHEPHERD_FLOW_DB_PATH"}
    env["SHEPHERD_HOME"] = str(tmp_path)

    result = subprocess.run(
        [sys.executable, "-c", "import shepherd.flow.db as d; print(d.FLOW_DB_PATH)"],
        capture_output=True,
        text=True,
        env=env,
        timeout=120,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(tmp_path / "data" / "flow.db")
