"""垂类加载器 · Vertical loader.

一个垂类 = 一份 ``vertical.yaml`` + 领域资产 + 一张脸。
它**不**自己起服务、不自己写登录、不自己存会话 —— 这些都归内核。

    SHEPHERD_VERTICAL=/path/to/vertical

没配就不加载：牧羊人照常跑，只是右栏用默认面板、没有领域注入。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

API_VERSION = 1


@dataclass
class Vertical:
    name: str
    display_name: str
    root: Path
    ui_mode: str = "shell"          # shell | standalone
    panel: str = ""                 # 相对 root，例如 panel/index.html
    theme: str = ""                 # 相对 root，例如 ui/theme.css
    standalone_url: str = ""
    skills_dir: str = ""
    context_file: str = ""          # 领域上下文，追加进系统提示
    roles: list[dict[str, Any]] = field(default_factory=list)

    def resolve(self, rel: str) -> Path | None:
        """把相对路径解析成 root 内的绝对路径（越界返回 None）。"""
        if not rel:
            return None
        target = (self.root / rel).resolve()
        try:
            target.relative_to(self.root.resolve())
        except ValueError:
            return None
        return target

    def public(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "display_name": self.display_name,
            "ui_mode": self.ui_mode,
            "panel": self.panel,
            "theme": self.theme,
            "standalone_url": self.standalone_url,
        }


def _default_root() -> Path | None:
    explicit = os.environ.get("SHEPHERD_VERTICAL", "").strip()
    if explicit:
        return Path(explicit).expanduser()
    home = os.environ.get("SHEPHERD_HOME", "").strip()
    if home:
        candidate = Path(home).expanduser() / "vertical"
        return candidate if candidate.is_dir() else None
    return None


def load(path: str | Path | None = None) -> Vertical | None:
    """加载垂类声明；没有 / 读不懂 / 版本不对 ⇒ 返回 None（降级为无垂类）。"""
    root = Path(path).expanduser() if path else _default_root()
    if root is None or not (root / "vertical.yaml").is_file():
        return None

    try:
        cfg = yaml.safe_load((root / "vertical.yaml").read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return None
    if not isinstance(cfg, dict):
        return None
    if int(cfg.get("api_version", 0) or 0) != API_VERSION:
        return None

    ui = cfg.get("ui") or {}
    standalone = ui.get("standalone") or {}
    domain = cfg.get("domain") or {}

    name = str(cfg.get("name") or root.name).strip()
    if not name.replace("-", "").replace("_", "").isalnum():
        return None

    vert = Vertical(
        name=name,
        display_name=str(cfg.get("display_name") or name),
        root=root.resolve(),
        ui_mode=str(ui.get("mode") or "shell"),
        panel=str(ui.get("panel") or ""),
        theme=str(ui.get("theme") or ""),
        standalone_url=str(standalone.get("url") or ""),
        skills_dir=str(domain.get("skills") or ""),
        context_file=str(domain.get("context") or ""),
        roles=list(cfg.get("roles") or []),
    )

    # 声明了但文件不存在 ⇒ 当作没声明，别把 404 甩给用户
    if vert.panel:
        target = vert.resolve(vert.panel)
        if target is None or not target.is_file():
            vert.panel = ""
    if vert.theme:
        target = vert.resolve(vert.theme)
        if target is None or not target.is_file():
            vert.theme = ""
    if vert.ui_mode not in ("shell", "standalone"):
        vert.ui_mode = "shell"
    return vert
