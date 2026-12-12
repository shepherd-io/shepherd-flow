# 项目角色与项目知识库元数据 · Project roles & KB metadata

> 对应代码：`src/shepherd/flow/project_store.py`、`src/shepherd/flow/db.py::ensure_schema()`、
> `src/shepherd/migrations/039_project_roles.sql`
> 对应验收：`tests/test_project_roles.py`、`tests/test_flow_schema_selfheal.py`
> 阶段：项目归属 + 知识库推进序列的 C1（只做数据层，不接工具、不做权限、不建目录）

## 一、要解决的问题

项目要做三件事，而 `projects` 表（id / name / display_name / project_key / operating_mode / workspace_mode）
一件都表达不了：

1. **一个项目可以挂多只智能体**，同一只智能体也可以服务多个项目 ⇒ 多对多；
2. **接消息、生成回答、整理知识库是三件不同的事**，可以由不同智能体承担
   （也可以是同一只）；
3. **项目要指向一个独立的知识库仓库**（路径 + remote + vault 名），
   而不是把知识塞进会话历史。

`projects` 上不能加 `owner_instance` 之类的单值列：设计已明确「项目不归任何实例所有」，
`repo_path` 是项目自身属性。所以角色与知识库各自独立成表。

## 二、数据模型（flow.db，纯增量）

```text
project_agent_roles(project_id, agent_profile, role, priority)
    PRIMARY KEY (project_id, agent_profile, role)
    FOREIGN KEY (project_id) → projects(id) ON DELETE CASCADE
    INDEX idx_par_project_role (project_id, role, priority DESC, agent_profile)

project_kb(project_id PRIMARY KEY, repo_path, git_remote, vault_name, status, created_at)
    FOREIGN KEY (project_id) → projects(id) ON DELETE CASCADE
```

三条不变式**落在结构上**，不靠调用方自觉：

1. **同一 (项目, 智能体, 角色) 只有一行** ⇒ 重复指派是更新 `priority`，不会长出重复行；
2. **一个项目至多一个知识库** ⇒ 单值主键保证（多库是另一个实体，不是给这张表加维度）；
3. **项目删除即角色/知识库元数据一并消失** ⇒ 外键 `ON DELETE CASCADE`
   （元数据跟着归属走；知识库目录本身不归数据库管）。

## 三、角色语义

| 角色 | 职责 | 为空时 |
|---|---|---|
| `conversation` | 在项目群里接消息、做增量拉取、决定是否进入回答 | 解析结果 `None` |
| `answer` | 真正生成回答 | **回落 `conversation`** |
| `curator` | 整理知识库 | 解析结果 `None`（提交只进不出，停在 `proposed`） |

- **优先级**：`priority` 数值越大越优先；同值按 `agent_profile` 字典序
  ⇒ 同一份数据在任何机器上都解析出同一只智能体，不依赖插入顺序。
- **只回落一层**：`answer` 可以借 `conversation` 顶上；但 `conversation` 也不存在时
  直接 `None` —— 不做 `conversation → curator` 这类跨语义猜测。
- **`curator` 不猜默认值**：设计里「框架内置默认 `curator.agent: null`」是有意的
  （无整理者时知识只进不出，人工可见积压），代码不能用一个默认名字把它盖掉。

## 四、读写口径（`flow/project_store.py`）

| 函数 | 语义 |
|---|---|
| `set_role(project_id, agent_profile, role, priority=0)` | 幂等 upsert；项目不存在 ⇒ `ProjectStoreError`（**不静默建项目**） |
| `remove_role(...)` | 真删掉了行才返回 `True` |
| `list_roles(project_id, role=None)` | `priority` 降序、`agent_profile` 升序；没登记 ⇒ 空列表 |
| `resolve_role(project_id, role='answer')` | 返回 `agent_profile` 或 `None`（未指派 / 项目不存在都是 `None`） |
| `set_kb(project_id, repo_path=..., git_remote=..., vault_name=..., status='active')` | 幂等 upsert；`created_at` 只在首次写入时落 |
| `get_kb(project_id)` | 没登记 ⇒ `None`（不是空对象） |

写入侧校验（`ProjectStoreError`，继承 `ValueError`）：

- `role` 大小写敏感，只接受三个字面值（写错一个字符不静默变成永远解析不到的行）；
- `agent_profile` 非空；
- `priority` 必须是整数（`bool` 不算）；
- 知识库 `repo_path` 为空（尚未落盘）或**绝对**路径 —— 相对路径随 cwd 变化、不可审计；
- 知识库 `status` 非空，**当前不做枚举校验**（C7 scaffold 落地前状态集合还会变，
  提前钉死会让新状态写不进去）。

## 五、为什么不给 CHECK

`role` / `status` 都在应用层校验，DDL 不给 `CHECK`：与 `projects.operating_mode` 同款理由 ——
SQLite 的 `ALTER TABLE ADD COLUMN` 不重跑表级约束，老库与旁路写入拿到的是两套口径；
值域只落在一处（写入 + 读侧兜底），两库才能给出同一个答案。

## 六、与其他卡的关系

- **C2**（群 → 项目绑定，runtime.db）负责「消息从哪儿来属于哪个项目」；
  本卡负责「这个项目里谁干什么」。两者都不做权限判定。
- **C7/C8/C9**（scaffold / 检索 / inbox+curator）消费 `project_kb` 与
  `resolve_role(..., 'curator')`；本卡只留元数据与解析，不碰文件系统。
- **配置优先级**（项目 `project.yaml` → 实例 `profile.yaml` → 内置默认）不在本层实现：
  本层是**落库后的结果**，不是配置解析器。

## 七、DDL 双写纪律（本卡最容易出的事故）

`flow.db` **不跑 MigrationRunner** —— 表由 `ensure_schema()` 幂等自愈；
`migrations/039_project_roles.sql` 是同一份 DDL 的可审阅契约与 repair 基线。

历史事故：023/025/026 的 DDL 只写进迁移文件 ⇒ 迁移里有表、生产库没有，而测试全绿。
因此本卡要求：

1. 两张表登记进 `RUNTIME_REQUIRED_TABLES`（医生 / `api --check` 的缺表判据读它）；
2. `tests/test_flow_schema_selfheal.py` 把迁移文件单独跑在空库上，与
   `ensure_schema()` 的 `sqlite_master` DDL **逐字比对**（去注释与空白后精确相等），
   再比一遍 `PRAGMA table_info`（类型 / NOT NULL / 默认值 / PK 位置）。
   改一处不改另一处，测试直接红。

## 八、验证

```bash
pytest tests/test_project_roles.py tests/test_flow_schema_selfheal.py -q
```

- 新库：两表存在、列序正确、零行；
- 老库：`missing_runtime_schema()` 报得出缺表 ⇒ `ensure_schema()` 补回，存量行不动，连跑三次幂等；
- 角色 CRUD / `answer` 回落 / `curator` 空 ⇒ `None`；
- 迁移与 `ensure_schema` DDL 一致。

生产库上的等价验证（**只读源 + 副本**）：复制 `flow.db` 到临时目录 → 在副本上跑两次
`ensure_schema()` ⇒ 两张表就位、`projects` / `issues` 行数不变、`missing_runtime_schema`
两次都为空、源文件 sha256 不变。
