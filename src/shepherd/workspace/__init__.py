"""工作区落点与临时区生命周期 · Workspace landing zones & scratch lifecycle.

一层一个职责（与 ``knowledge/`` 的项目知识库分层**平行**，互不覆盖）：

  * ``layout``    —— 三类落点（``knowledge`` / ``scratch`` / ``handoff``）的路径解析、
                    owner 目录（``task-<id>`` / ``story-<id>`` / ``agent-<p>``）
  * ``lifecycle`` —— 处置状态机（promote / discard / defer）、sha256、TTL 清扫、
                    只追加的处置账本（``<root>/.events/lifecycle.jsonl``）
  * ``gate``      —— 完成闸门：临时区没处置干净 ⇒ 拒绝静默完成
  * ``tool``      —— 面向智能体的单工具七动作（``workspace``）

设计依据 · Design: ``docs/design/workspace-scratch-lifecycle.md``
上游 · Upstream: ``paths.get_workspace_path()``（工作区根的唯一出口）
平行 · Parallel: ``knowledge/scaffold.py``（项目知识库的目录布局与 git 结构）
"""

from __future__ import annotations

from . import gate, layout, lifecycle

__all__ = ["gate", "layout", "lifecycle"]
