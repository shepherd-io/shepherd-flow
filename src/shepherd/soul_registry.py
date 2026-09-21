"""框架内置 SOUL 注册表 · Framework built-in SOUL registry — **只读**人格层。

`souls/<id>.md` 是**框架人格层**：由 git 管理、用户不可编辑、任何人只读可查看。
它与 profile 层 SOUL（``$SHEPHERD_HOME/profiles/<id>/SOUL.md``）分工不同：

  框架层（本模块） — 框架自带的**执行体**人格（刻印者 / 复盘者 / 各 profile 的内置人格）
  profile 层       — 每个智能体自己的身份（随部署走，用户可编辑）

只读保证有两道闸门：

  1. **写保护**：``security/self_guard.py`` 把 ``souls/*.md`` 纳入**铁底线**
     （工具层 deny，含 platform-admin）—— 见
     ``SelfIdentity._default_protected_files`` 的 v2.4 条目。
     理由：刻印／复盘改为**独立执行体**后，这两份 SOUL 就是它们的**全部人格定义**
     ⇒ 若可被改写，智能体就能改自己的刻印人格 ⇒ **记忆偏见污染**。
  2. **只读入口**：本模块只提供 list / read，**没有任何写入 API** ——
     修改只能由人经 git 落地（人能看，改不了）。

中英镜像 · Bilingual mirror：``<id>.md``（中文）＋ ``<id>.en.md``（英文）。
``language`` 选择返回哪一份；英文落空时**回落到中文版**（与既有
``gateway.core._load_profile_soul`` 的「主份优先」语义一致），保证任何一份缺失
都不会让执行体**失去人格**。

Design: docs/design/session-and-memory.md（人格分层）
"""

from __future__ import annotations

import os
from typing import Optional

from .paths import get_framework_root

# 语言取值 · Language values（与 locales 的 zh/en 对齐）
LANGUAGES = ("zh", "en")

# 英文镜像后缀 · English mirror suffix
_EN_SUFFIX = ".en.md"


def get_framework_souls_dir() -> str:
    """框架 SOUL 目录 · Framework SOUL dir (``<framework_root>/souls``)."""
    return os.path.join(get_framework_root(), "souls")


def _safe_name(name: str) -> str:
    """名字合法性 · Validate a SOUL name (防目录穿越).

    只接受单段 ``[A-Za-z0-9._-]+`` 且**不以点开头**的名字（拒绝 ``..`` 与
    ``.en`` 这类歧义名，也拒绝任何路径分隔符）—— 只读入口同样不开后门。
    """
    if not name or name.startswith("."):
        return ""
    if os.sep in name or "/" in name or (os.altsep and os.altsep in name):
        return ""
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    return name if all(ch in allowed for ch in name) else ""


def framework_soul_path(name: str, language: str = "zh") -> Optional[str]:
    """框架 SOUL 的**实际**文件路径 · Resolved path for one SOUL + language.

    ``language='en'`` 时优先 ``<name>.en.md``，缺失则回落 ``<name>.md``；
    两者都不存在 ⇒ ``None``。
    """
    safe = _safe_name(name)
    if not safe:
        return None
    base = get_framework_souls_dir()
    candidates = (
        [os.path.join(base, safe + _EN_SUFFIX), os.path.join(base, safe + ".md")]
        if language == "en"
        else [os.path.join(base, safe + ".md")]
    )
    for path in candidates:
        if os.path.isfile(path):
            return path
    return None


def read_framework_soul(name: str, language: str = "zh") -> str:
    """读取框架 SOUL 内容（只读）· Read framework SOUL content (read-only).

    找不到 ⇒ 空串（调用方按「无人格」处置，不得回退到别的身份）。
    """
    path = framework_soul_path(name, language=language)
    if not path:
        return ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    except Exception:
        return ""


def list_framework_souls() -> list[dict]:
    """列出全部框架 SOUL（只读视图）· List all framework SOULs (read-only view).

    返回**逻辑条目**（一份 SOUL 一条，而不是一个文件一条）：
    ``{'name', 'path', 'has_en', 'chars' , 'chars_en'}`` —— 中英两份是同一人格的
    镜像，列表里不该出现两条。``.en.md`` 不会被单独列出。
    """
    base = get_framework_souls_dir()
    if not os.path.isdir(base):
        return []
    names: list[str] = []
    for entry in sorted(os.listdir(base)):
        if not entry.endswith(".md") or entry.endswith(_EN_SUFFIX):
            continue
        names.append(entry[: -len(".md")])
    out: list[dict] = []
    for name in names:
        has_en = os.path.isfile(os.path.join(base, name + _EN_SUFFIX))
        out.append(
            {
                "name": name,
                "path": os.path.join(base, name + ".md"),
                "has_en": has_en,
                "chars": len(read_framework_soul(name)),
                "chars_en": len(read_framework_soul(name, language="en")),
            }
        )
    return out
