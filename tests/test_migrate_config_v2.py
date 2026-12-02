"""配置迁移 v2（``scripts/migrate-config-v2.py``）· 同值搬迁、零行为变化.

三条纪律（卡面验收）：

1. **dry-run 不写盘**，且 diff 只动旧键那一行；
2. **apply 后同值**：``model.compress_threshold`` 的值原封不动落到
   ``context.compression.threshold``，其它字节（注释 / 键序）逐字不变；
3. **绝不改** ``model.context_length``；新旧键取值冲突 ⇒ 报冲突并跳过（不猜）。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "migrate-config-v2.py"

LEGACY_YAML = """\
model:
  # 输出预算（注释必须活下来）
  max_tokens: 8192
  compress_threshold: 0.35
  context_length: 524288
  default: deepseek-flash
context:
  compression:
    enabled: true
    threshold: 0.35
"""

CONFLICT_YAML = """\
model:
  compress_threshold: 0.35
  context_length: 524288
context:
  compression:
    threshold: 0.80
"""


@pytest.fixture(scope="module")
def migration():
    spec = importlib.util.spec_from_file_location("migrate_config_v2", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    # dataclass 在 3.14 会按 __module__ 回查 sys.modules ⇒ 必须先登记
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _instance(tmp_path: Path, text: str, name: str = "alpha") -> Path:
    """造一个实例目录 + 一个 profile.yaml。"""
    profile_dir = tmp_path / "profiles" / name
    profile_dir.mkdir(parents=True)
    (profile_dir / "profile.yaml").write_text(text, encoding="utf-8")
    return tmp_path


def test_dry_run_does_not_write(migration, tmp_path):
    base = _instance(tmp_path, LEGACY_YAML)
    path = base / "profiles" / "alpha" / "profile.yaml"
    before = path.read_text(encoding="utf-8")
    assert migration.main(["--dry-run", "--base", str(base)]) == 0
    assert path.read_text(encoding="utf-8") == before


def test_apply_moves_value_and_keeps_everything_else(migration, tmp_path):
    base = _instance(tmp_path, LEGACY_YAML)
    path = base / "profiles" / "alpha" / "profile.yaml"

    assert migration.main(["--apply", "--base", str(base)]) == 0

    text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert "compress_threshold" not in data["model"]
    assert data["model"]["context_length"] == 524288      # 窗口一个字没动
    assert data["model"]["max_tokens"] == 8192
    assert data["context"]["compression"]["threshold"] == 0.35
    # 文本级最小 diff：只少了那一行，注释还在
    assert text == LEGACY_YAML.replace("  compress_threshold: 0.35\n", "")
    assert "# 输出预算（注释必须活下来）" in text
    # 备份存在
    assert list(path.parent.glob("profile.yaml.bak.*"))


def test_apply_is_idempotent(migration, tmp_path):
    base = _instance(tmp_path, LEGACY_YAML)
    path = base / "profiles" / "alpha" / "profile.yaml"
    assert migration.main(["--apply", "--base", str(base)]) == 0
    once = path.read_text(encoding="utf-8")
    assert migration.main(["--apply", "--base", str(base)]) == 0
    assert path.read_text(encoding="utf-8") == once   # 第二次没有改动


def test_conflicting_values_are_reported_not_guessed(migration, tmp_path):
    base = _instance(tmp_path, CONFLICT_YAML)
    path = base / "profiles" / "alpha" / "profile.yaml"
    before = path.read_text(encoding="utf-8")

    assert migration.main(["--apply", "--base", str(base)]) == 2
    assert path.read_text(encoding="utf-8") == before   # 不落盘、不猜


def test_multiline_description_does_not_block_migration(migration, tmp_path):
    """真实 profile 里有跨行 description —— 整行删除不依赖节点边界，不该被卡住。"""
    text = LEGACY_YAML + (
        "profile:\n"
        "  name: alpha\n"
        "  description: 第一行说明，\n"
        "    第二行说明。\n"
    )
    base = _instance(tmp_path, text)
    path = base / "profiles" / "alpha" / "profile.yaml"
    assert migration.main(["--apply", "--base", str(base)]) == 0
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert "compress_threshold" not in data["model"]
    assert data["profile"]["description"].startswith("第一行说明")
