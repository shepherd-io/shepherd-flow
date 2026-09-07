"""Skill Graph 轻量索引生成器（L1/L2 技能关键词索引规格）。

产出 `.skill-index.json`：技能名 → keywords + 元数据 + 来源信号。数据源：

1. **技能自身**：SKILL.md frontmatter ``metadata.keywords``（显式）→ description 分词（回退），
   由 FlowScanner 一次遍历产出（与 flow triggers 扫描共用扫描器）。
2. **INJECT_SKILL 规则**：shepherd-story / shepherd-flute（knowledge 型技能，关键词→技能
   映射由引擎常驻规则表达）→ 补进索引，标注 ``inject_skill: true``。
3. **preload_skills 人工配置**：各 profile 的 ``capabilities.preload_skills`` 是人工标注的
   「该场景常用技能」→ 汇总为 ``preloaded_by`` 信号。

落盘位置：``$SHEPHERD_HOME/skills/.skill-index.json``（与 .usage.json 同根、可写运行时根）。
本文件为纯解析 + 单次落盘，无副作用热路径——由网关启动时调用一次。

Schema（轻量版）::

    {
      "version": 1,
      "generated_at": "...",
      "skills": {
        "<skill-name>": {
          "keywords": ["通讯录", "团队", ...],   # metadata.keywords 或 description 分词
          "category": "process|knowledge|capability",
          "inject_skill": false,                  # INJECT_SKILL 规则 target 时为 true
          "preloaded_by": ["profile-id", ...]     # 哪些 profile 显式 preload
        }
      }
    }
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from ..paths import get_shepherd_home, get_user_skills_dir

# schema 版本号（未来字段演化用）
_INDEX_VERSION = 1


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _read_profiles_preload(base_dir: str | None = None) -> dict[str, list[str]]:
    """扫描 profiles/*/profile.yaml 的 capabilities.preload_skills。

    Returns:
        {技能名: [preload 它的 profile id 列表]}（仅收集显式 preload 的条目）。
    """
    import yaml

    base = base_dir or get_shepherd_home()
    profiles_dir = Path(base) / "profiles"
    result: dict[str, list[str]] = {}
    if not profiles_dir.is_dir():
        return result
    for profile_dir in sorted(profiles_dir.iterdir()):
        profile_id = profile_dir.name
        cfg_path = profile_dir / "profile.yaml"
        if not cfg_path.is_file():
            continue
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                cfg = yaml.safe_load(f) or {}
            preload = (cfg.get("capabilities", {}) or {}).get("preload_skills", [])
            if not isinstance(preload, list):
                continue
            for skill in preload:
                if isinstance(skill, str) and skill.strip():
                    result.setdefault(skill.strip(), []).append(profile_id)
        except Exception:
            continue  # 单个 profile 解析失败不阻塞
    return result


def build_skill_index(
    skill_dirs: list[str] | None = None,
    *,
    include_inject_rules: bool = True,
    profile_base_dir: str | None = None,
) -> dict:
    """构建技能关键词索引（纯内存计算，不落盘）。

    与 flow triggers 扫描共用 FlowScanner（一次遍历产出 rules + keywords + meta）。

    Args:
        skill_dirs: 扫描目录（缺省 → [用户级 L2, 框架内置 L1]；高层优先）。
        include_inject_rules: 是否并入引擎 INJECT_SKILL 规则信号（默认 true）。
        profile_base_dir: profile 根（缺省 → $SHEPHERD_HOME）。

    Returns:
        {"version": 1, "generated_at": ..., "skills": {技能名: {...}}}
    """
    from ..gateway.flow_enforcer import _INJECT_RULES
    from ..skills.flow_scanner import FlowScanner

    dirs = skill_dirs or [get_user_skills_dir(), _framework_skills_dir()]
    scanner = FlowScanner(skill_dirs=dirs)
    report = scanner.scan()

    inject_targets: set[str] = set()
    if include_inject_rules:
        inject_targets = {r.target for r in _INJECT_RULES if r.action.name == "INJECT_SKILL"}

    preload_map = _read_profiles_preload(profile_base_dir)

    skills: dict[str, dict] = {}
    for name in report.scanned_skills:
        meta = report.skill_meta.get(name, {})
        skills[name] = {
            "keywords": report.skill_keywords.get(name, []),
            "category": meta.get("category", ""),
            "inject_skill": name in inject_targets,
            "preloaded_by": preload_map.get(name, []),
        }

    return {
        "version": _INDEX_VERSION,
        "generated_at": _now(),
        "skills": skills,
    }


def write_skill_index(
    path: str | None = None,
    *,
    skill_dirs: list[str] | None = None,
    profile_base_dir: str | None = None,
) -> str | None:
    """生成并原子落盘 .skill-index.json。失败返回 None（静默，不阻塞主流程）。

    Args:
        path: 目标路径（缺省 → $SHEPHERD_HOME/skills/.skill-index.json）。

    Returns:
        写入的路径；失败返回 None。
    """
    try:
        index = build_skill_index(
            skill_dirs=skill_dirs,
            include_inject_rules=True,
            profile_base_dir=profile_base_dir,
        )
        if path is None:
            root = get_user_skills_dir()
            Path(root).mkdir(parents=True, exist_ok=True)
            path = os.path.join(root, ".skill-index.json")
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(index, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        return path
    except Exception:
        return None


def _framework_skills_dir() -> str:
    """框架内置技能目录（延迟导入避免顶层循环依赖）。"""
    from ..paths import get_skills_dir

    return get_skills_dir()


def load_skill_index(path: str | None = None) -> dict:
    """读取 .skill-index.json；缺失/损坏返回空 dict。"""
    try:
        if path is None:
            path = os.path.join(get_user_skills_dir(), ".skill-index.json")
        if not os.path.isfile(path):
            return {}
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}
