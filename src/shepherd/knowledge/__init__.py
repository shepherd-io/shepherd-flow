"""项目知识库 · Project knowledge base.

一层一个职责（与 ``flow.project_store`` 的数据层分开）：

  * ``scaffold`` —— 建目录 / ``git init`` / 写脚手架 / 写 ``project_kb`` 绑定（C7 本卡）
  * ``search``   —— ripgrep 检索与 ``PROJECT.md`` / ``facts.yaml`` 加载（C8）
  * ``inbox`` / ``curator`` —— 候选知识提交与整理（C9）

设计依据 · Design: ``docs/design/project-kb-scaffold.md``
"""
