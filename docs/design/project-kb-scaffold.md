# 项目知识库脚手架 · Project knowledge-base scaffold

> 对应代码：`src/shepherd/knowledge/scaffold.py`、`src/shepherd/paths.py`（`get_projects_dir`）
> 对应验收：`tests/test_kb_scaffold.py`
> 上游数据层：`flow/project_store.py`（`project_kb` 单值绑定，见
> [project-roles-and-kb.md](project-roles-and-kb.md)）
> 阶段：项目归属 + 知识库推进序列的 C7（只建库，不检索、不整理）

## 一、要解决的问题

项目知识不能塞进会话历史：会话是过程记录，知识库是**可 diff、可引用、可备份**的真源。
所以每个项目需要一个**独立**的知识库——独立目录、独立 git 仓库、独立 Obsidian vault。

建库不是纯计算：它会在磁盘上造目录、初始化 git 仓库、改写父仓库的 `.gitignore`、
往 `flow.db` 写一行绑定。**有副作用的操作不能自动执行**，必须由人确认。

## 二、布局（一个项目一处）

```text
$SHEPHERD_HOME/
├── profiles/<agent>/              # 智能体
├── projects/<project_id>/
│   ├── project.yaml               # 项目实体元数据（父仓库跟踪；本卡不创建）
│   └── knowledge/                 # 项目知识库（独立 git 仓库 + 独立 vault）
│       ├── PROJECT.md             # 文本 MOC（硬上限 2000 token）
│       ├── facts.yaml             # 机器可读事实：仓库 / 服务 / 端口 / 库位置
│       ├── views/                 # Obsidian Bases 视图（整理者维护）
│       ├── decisions/             # 决策记录（append-only）
│       ├── pitfalls/              # 踩坑与规避
│       ├── issues/                # issue 关闭时的结论
│       ├── glossary.md            # 术语与别名
│       ├── templates/             # 笔记模板（带 properties）
│       └── inbox/                 # 智能体提交的候选知识（只进不出）
└── data/                          # 运行时库
```

规则：

- `knowledge/` 是**独立** git 仓库；父仓库（`$SHEPHERD_HOME`）的 `.gitignore` 必须忽略它。
- vault 指向 `projects/<id>/knowledge/`，**不是** `projects/<id>/`（`project.yaml` 不属于 vault）。
- 知识库既不属智能体也不属实例：项目删了，库还在（`project_kb` 行随外键消失，目录不归库管）。

## 三、创建流程（`scaffold_project_kb`）

1. **校验** `project_id` 是单个路径段；目标路径不得落在代码仓库内（代码历史不吞项目数据）。
2. **确认门**：`confirmed=True` 才继续；否则抛 `KbConfirmationRequired`，**零副作用**。
3. **项目必须已存在**（按 id 精确匹配，不静默建项目）——在建目录之前失败，不留空壳。
4. **绑定冲突检查**：`project_kb.repo_path` 已指向别处 ⇒ 报错，不静默改绑。
5. **建目录 + 写脚手架**：`mkdir`（逐级记录）+ `O_CREAT|O_EXCL` 写文件（**永不覆盖**）。
6. **父仓库忽略**：`$SHEPHERD_HOME/.gitignore` 幂等追加 `projects/*/knowledge/`
   （父目录不是 git 仓库时静默跳过——建库本身不依赖它）。
7. **`git init -q -b main`**：`.git` 已在则跳过。
8. **首次 commit**：只 `git add` 本次创建的文件（不 `add -A`：不替用户提交别人的改动）；
   没有新内容就不产生 commit。
9. **写 `project_kb` 绑定**：`repo_path` = 绝对路径、`status='active'`；
   `git_remote` / `vault_name` 未显式给出时**沿用已有绑定**（不把已有 remote 清空）；
   vault 名默认项目 id。**只登记不推** remote。

只有全部成功才返回结果；任何一步抛异常都走回滚。

## 四、三条不变量

| 不变量 | 落点 | 验证 |
|---|---|---|
| 不自动创建 | `confirmed` 显式入参，未确认先抛 | `test_unconfirmed_has_zero_side_effects` |
| 幂等（不覆盖） | `O_EXCL` 写文件；`.git` 存在即跳过 init；无新文件不 commit | `test_scaffold_second_call_changes_nothing_and_preserves_edits` |
| 失败回滚 | 记录本次创建的目录 / 文件 / `.gitignore` 改动，异常时全部撤回 | `test_failure_rolls_back_*` |

回滚**只撤本次创建的东西**：调用前就存在的文件、目录、父仓库 `.gitignore` 原有内容
一个不动；`.gitignore` 只在「内容仍是我们追加的那一份」时恢复，避免覆盖并发改动。
（`project_kb` 绑定在最后一步写入，失败时尚未落库，无需补偿。）

## 五、为什么父仓库要忽略它

`knowledge/` 是独立仓库：父仓库跟踪它会把两套历史缠在一起，且父仓库备份会顺手复制
一份可能带过期状态的知识库。代价是**父仓库备份会跳过它**——知识库必须单独备份或推
remote，否则只存在于本机。

## 六、未建库时的回执

设计口径：**只提示，不创建**。`missing_kb_notice(project_id)` 返回一句可直接回给用户的
文案（`knowledge.missing_notice`，en/zh 双基准）；已建好（`project_kb` 有绑定且
`repo_path` 指向一个真 git 仓库）⇒ `None`。

调用方拿到非 `None` 后把话术回给用户，用户确认（例如回复「创建」）后再调
`scaffold_project_kb(..., confirmed=True)`。

**落在哪**（#26 收尾补齐的接线）：`project_create` 的**成功返回体**字段
`knowledge_notice` —— 字段恒在，值是上面那句话或 `null`：

- 新项目还没建库（含 `workspace_mode="none"` 的管理型项目）⇒ 一句提示，
  智能体据此问人「要不要建知识库」；
- 已建库 ⇒ `null`；**半成品**（绑定在、目录或 `.git` 没了）仍算未建好 ⇒ 仍提示；
- 提示查询本身失败 ⇒ `null`（**只提示**，不能把「项目已建成功」改写成失败）。

🔴 这条接线**只返回文字**：不 `mkdir`、不 `git init`、不写 `project_kb`。
「项目目录下凭空多出 `knowledge/`」是 `tests/test_project_entry.py::TestKnowledgeNotice`
的失败信号，不是功能。

## 七、边界

- **不做检索 / 加载**：`PROJECT.md` 硬上限、`facts.yaml` 解析、ripgrep 命中在 C8
  （`knowledge/search.py`）。
- **不做 inbox 提交与整理**：C9（`knowledge/inbox.py` / `curator.py`）；本卡只在
  `inbox/README.md` 里写清写入规则。
- **不建项目**：项目归属是 C1（`flow/project_store.py`）与 C2（群 → 项目绑定）的事。
- **不推 remote**：`git_remote` 只登记；推送需要凭据与人的决定。

## 八、验证

```bash
pytest tests/test_kb_scaffold.py -q
python -m shepherd.locales check
```

- 新建：`<projects>/<id>/knowledge/` 就位、独立仓库、一个 commit、`git status` 干净；
- 幂等：第二次调用 `created_files == ()`、无新 commit、手工修改保留；
- 父仓库：`.gitignore` 只有一行 `projects/*/knowledge/`，`git status` 看不到 knowledge；
- 回滚：模拟写文件 / 写绑定失败 ⇒ 目录连 `.git` 一起消失、绑定不存在、`.gitignore` 复原；
- 确认门：未确认调用不产生任何目录 / 行。
