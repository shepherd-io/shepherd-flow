# 项目家 · Project home（`projects/<id>/project.yaml`）

> 对应代码：`src/shepherd/flow/projects.py`（`get_project_home` /
> `get_project_manifest_path` / `project_manifest` / `ensure_project_home` /
> `sync_project_home`）、`src/shepherd/paths.py`（`get_projects_dir`）、
> `src/shepherd/flow/commands.py`（`create_issue` / `set_project_display_name`
> 的提交后触发）
> 对应验收：`tests/test_project_home.py`（20 条）、`tests/conftest.py`
> （`_isolate_projects_dir`）
> 相关文档：[项目知识库脚手架](project-kb-scaffold.md)、[配置与实例](configuration.md)、
> [术语表](glossary.md)
> 上位决策：[ADR](../ADR.md)「项目清单是生成物，落盘在首次使用」

## 一、要解决的问题

项目在库里已经有完整的实体（`projects` 行：`id` / `name` / `display_name` /
`workspace_mode` / `created_at`），但**磁盘上没有它自己的位置**。由此带来三个问题：

- 外面的工具（编辑器、脚本、CI、人）想「按项目」找东西，只能去翻数据库；
- 项目级约定（`AGENTS.md`）和项目知识库（`knowledge/`）已经按
  `$SHEPHERD_HOME/projects/<id>/` 布局，而**中间那一层**（项目自己的目录）却没人
  负责创建；
- 一旦有人在磁盘上手工造目录，就会出现「库里有项目、盘上有目录、两边字段不一致」
  的第二个真源。

所以给项目一个**元数据目录**：`projects/<id>/`，里面只放一份生成物
`project.yaml`。它回答「这个目录属于哪个项目、它现在叫什么、有没有工程」，
**不承载任何业务写入**。

## 二、目录布局

```text
$SHEPHERD_HOME/
├── profiles/<agent>/                 # 智能体（另一个域）
└── projects/<project_id>/
    ├── project.yaml                  # 项目清单（本模块生成，父仓库跟踪）
    ├── AGENTS.md                     # 项目级团队规范（可选，管理员手写；见 agents-md.md）
    └── knowledge/                    # 项目知识库（独立 git 仓库，由 knowledge/scaffold.py 单独建）
```

三条布局规矩：

1. 只建 `projects/<id>/` **本身**。`knowledge/` 归
   [`rollout.scaffold_knowledge`](project-kb-scaffold.md) 管（它要初始化独立 git
   仓库、改父仓库 `.gitignore`、写库绑定 —— 有副作用所以要人确认），本模块
   **不碰**，也不读 `knowledge.enabled` 灰度开关。
2. **不建任何 workspace 子目录**：项目是业务范围，workspace 是「在哪儿干活」。
   `workspace_mode='none'` 的管理型项目同样只有这一个元数据目录。
3. 目录根由 `paths.get_projects_dir()` 解析（改 `SHEPHERD_HOME` 整组跟着走；
   `SHEPHERD_PROJECTS_DIR` 可**只**把项目树挪到别处 —— 与 `SHEPHERD_PROFILES_DIR`
   同款），调用方与测试都**不得**自己拼路径。

## 三、`project.yaml` 字段

字段**固定**、由 DB 事实生成（`projects.py::project_manifest`）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `schema` | int | 清单格式版本，当前恒为 `1`。**不是**迁移锚点：没有任何「按版本升级清单」的路径 |
| `id` | str | 项目 id（`project-<hex8>`），也是目录名 |
| `name` | str | **不可变引用键**（`story(action='create', project="...")` 按它引用） |
| `display_name` | str | **显示名**，可空串（= 没设，显示侧回落 `name`）。这里**不做回落**，空串就是空串 |
| `workspace_mode` | str | `integrated`（有工程路径）\| `none`（管理型项目，无工程） |
| `created_at` | str | 项目创建时间（DB 事实，原样，不做时区换算） |

文件抬头有一行注释，明写「由 flow.db 生成，真源是数据库；改这里不会回流」。
YAML 用 `safe_dump(allow_unicode=True, sort_keys=False)` 渲染 —— **同样的事实渲染
出来的字节逐字相同**，这是「内容一致就不重写」能成立的前提。

## 四、惰性：什么时候才落盘

`create_project` **一个字节都不写**（用户 2026-12-12 明确裁定惰性）：
建项目常常只是「先把业务范围登记下来」，不是「现在就要用它」。

清单只在**首次使用**时落盘，触发点只有两处：

| 触发点 | 语义 | 落盘时机 |
|---|---|---|
| `flow/projects.py::add_path()` | 项目第一次绑定工程路径 | DB `COMMIT` 之后（不在事务里） |
| `flow/commands.py::create_issue()` | 项目第一次建 issue | 事务 `COMMIT` 之后（不在事务里） |

配一条**读路径零副作用**的硬规矩：

- `project_list` / `get_project` / `list_paths` / `project show` / API 的
  `GET /v1/projects` 等**只读**路径，**绝不**创建任何目录或文件；
- `set_project_display_name()`：项目家**已存在**时同步清单里的 `display_name`；
  **不存在则不创建**（改名不给从未用过的项目落盘），保持惰性；
- `sync_project_home()` 就是这条「已存在才刷新」语义的入口。

为什么把文件 IO 放在事务**之后**：`BEGIN IMMEDIATE` 事务里做磁盘写会拉长持锁
时间，而且文件失败必须能回滚才安全 —— 干脆两件事分开：**库的事按库的语义
（要么全成要么全不成），盘的事按盘的语义（失败只记 warning，下次重试）**。

## 五、DB 是唯一真源

- YAML 是**生成物**：不反向读回数据库、不做迁移、不做 watcher / 热加载。
- 每次 `ensure_project_home()` 都**重新按 DB 事实渲染**，与磁盘上的现有内容逐字比较：
  - 一致 ⇒ **不写**（不刷 mtime、不产生写 IO）；
  - 不一致（被手改、被旧版本写过、字段变过）⇒ **原子重写**（`tmp` + `os.replace`）。
- 所以「手改清单一律无效，下次访问就被打回去」是**设计**，不是意外：
  两个真源是不可接受的，唯一真源只能是数据库。

## 六、失败语义

落盘的每一步（建目录、写临时文件、`os.replace`）失败都**只** `logger.warning`：

- **不改数据库**：项目 / 路径 / issue 都已经在事务里提交生效；
- **不让业务失败**：`add_path`、`create_issue`、改名都照常返回成功；
- **下次访问自动重试**：`ensure_project_home` 幂等，什么坏状态都能自愈
  （唯一的例外是权限一直不对 —— 那就一直 warning，业务照跑）。

并发安全：临时文件名带 `pid` + 随机后缀，两个进程同时 ensure 各写各的临时文件，
唯一对外可见的目标文件永远是**一次完整的** `os.replace` —— 不会出现半截 YAML；
清理临时文件（失败路径）也尽力而为，不掩盖真实错误。

非法 `project_id`（空串、`.`、`..`、含 `/` 或 `\`）⇒ `get_project_home()` /
`ensure_project_home()` 直接返回空串并 warning，**不拼路径**：拼出一个
`projects/../` 之外的目录比不落盘危险得多。同理，「项目不存在」也返回空串。

## 七、与 `knowledge/` 的边界

| 能力 | 谁负责 | 何时 |
|---|---|---|
| `projects/<id>/` 目录 | 本模块（`ensure_project_home`） | 首次使用（加路径 / 建 issue） |
| `projects/<id>/project.yaml` | 本模块（生成物） | 同上，且内容变化时重写 |
| `projects/<id>/AGENTS.md` | 管理员手写（`paths.get_project_agents_path` 只给路径）；加载与仓库 / 嵌套层发现见 [团队规范 AGENTS.md](agents-md.md) | 与项目清单无关，永不自动创建 |
| `projects/<id>/knowledge/` | [`knowledge/scaffold.py`](project-kb-scaffold.md) | 人工确认后建库（独立 git 仓库 + vault + 库内绑定） |

**`project.yaml` 不是规范来源**：`AGENTS.md` 加载器不读它（它是 DB 事实的生成物）——
0.7.x 设计里「项目级 `AGENTS.md` 等项目清单一起接线」的 gating 已在
[团队规范 AGENTS.md](agents-md.md) 里作废；清单落盘与 `AGENTS.md` 注入是两件事。

一句话：**本模块只负责「项目在盘上有个身份」，不负责「项目在盘上有什么内容」**。

## 八、验证方式

```bash
PYTHONPATH=$PWD/src .venv/bin/python -m pytest tests/test_project_home.py -q
```

`tests/test_project_home.py` 按本文件的每一节各给一条可失败判据：
建项目零副作用 / 读路径零副作用 / 首次加路径落盘 / 首次建 issue 落盘（含
`workspace_mode='none'`）/ 幂等 / 改名同步已存在的清单 / 改名不落新盘 /
手改被覆盖 / `knowledge/` 与工程子目录都不被顺手创建 / `SHEPHERD_HOME` 跟随 /
非法 id 不逃逸 / `os.replace` 抛错时业务仍成功。

测试隔离：`tests/conftest.py::_isolate_projects_dir`（autouse）把
`SHEPHERD_PROJECTS_DIR` 钉到 `tmp_path`（会话级还有一条 `setdefault` 兜底）。
用环境变量而不是 monkeypatch，是因为 CLI 端到端用例用 `subprocess` 起
`python -m shepherd.cli`，子进程只继承环境变量 —— 实测用模块补丁时真的在真实
`~/.shepherd/projects/` 里落了两个测试项目。不隔离的话，跑一遍测试就会在**真实实例
目录**里造出一批 `project-xxxxxxxx/` —— 与 `flow.db` 隔离同一理由。

## 九、已知限制

- 清单**不记录**路径列表：路径真源是 `project_paths` 表，抄一份到 YAML 就等于
  制造第二个真源（且删路径时必然漏更新）。
- 不做 `project.yaml` → DB 的反向同步，也不做文件监听：改清单不会改变任何行为。
- 项目被删除（`delete_project`）时**不删目录**：删盘是不可逆动作，交给管理员
  （或后续单独的归档策略），本模块不做静默清理。
