# Profile 元数据唯一真源与派生索引（0.8.0 · #102）

> **一句话**：一个 profile 的身份与展示元数据只有一个真源 —— `profiles/<id>/profile.yaml`；`memory.db` 的 `profile_registry` 是**唯一**派生索引（可整表重建，读它只是读快照）；另两份同名表（`$SHEPHERD_HOME/registry.db`、`$SHEPHERD_HOME/data/registry.db`）退役，全部读者收敛到同一条路。
>
> **面向读者**：改 `profile` CLI、展示名（分身署名 / 网关就绪播报 / systemd 单元描述）、`db_query` 白名单、能力矩阵、升级与迁移步骤的贡献者。
>
> **前置阅读**：[配置与实例管理](configuration.md) §2.1（读面）与 §7.1（创建）、[感知层](perception.md) §六（能力矩阵）、[会话与记忆](session-and-memory.md) §4.9（`memory.db` 首启与载体基线）、ADR《配置读面以文件与扫描为准》（2026-12-02）。

> 状态：**0.8.0 已落地（M1–M5）** —— 落地 `profile_files.py`、`profile_index.py`、`profile_cli/`（`registry rebuild` / `validate` / `profile`）、`flow/avatar.py` 与 `identity.py`（`display_name` 一条实现）、`perception/capability_matrix.py`（声明源回配置）、`config_loader.py` / `config_schema.py` / `config_validator.py`（`capabilities.capability_domains` 登记）、`tools/db_query.py`（移除 `registry`）；实施拆解见 §十一。

---

## 零、结论（TL;DR）

1. **唯一真源** = `$SHEPHERD_HOME/profiles/<id>/profile.yaml` 存在（`id` = 目录名）。声明字段：`profile.name` / `icon` / `description` / `inherits`、`model.default` / `provider`、`deployment.gateway_mode`、`capabilities.capability_domains`、顶层 `role`。**不新增 YAML 键**；只把**已经写在 YAML 里却从未登记**的 `capabilities.capability_domains` 补进 schema（§5.4）。
2. **唯一派生索引** = `memory.db` 的 `profile_registry`（迁移 006 建表、013 补 `capability_domains`；列形状不动，**不加迁移**）。它的定义是纯函数 `derive(profiles/*/profile.yaml)` 的投影：可整表重建、可判陈旧、只是快照。**唯一写手**是 `shepherd profile registry rebuild --apply`（新命令，取代 `registry sync`）。
3. **两份错误副本退役**：`$SHEPHERD_HOME/registry.db`（`src/shepherd/registry.py::Registry` 的落点）与 `$SHEPHERD_HOME/data/registry.db`（v0.3.1 之前 `db_query` 的落点，现在 0 字节、无表、无人读）。`Registry` 类删除，两份文件归档后删除。
4. **读者分层**：**事实读**（展示名 / 身份 / 配置 / 校验 / 陈旧判定）一律读 YAML；**SQL 投影读**（`db_query`）读索引，并且知道它只是快照。
5. **`display_name` 收敛为一条实现**（`profile_files.display_name()`：`profile.name` → 回退 id，永不抛错，**不触碰任何数据库**）。热路径 `flow/avatar.py::display_name` 从「每次开一个 sqlite 连接查 `memory.db`」改为读 YAML（`mtime` 缓存）。
6. **`db_query` 白名单**：`registry` 入口移除（不留别名）；`profile_registry` 在 `db="memory"` 下可查；命中 `db="registry"` 给明确迁移报错。
7. **能力矩阵的声明源改回配置**：`capability_matrix` 从 `profile.yaml` 的 `capabilities.capability_domains` 读（经 `load_config_value` 入口，消费者扫描器才看得见）；删除 `_write_entries` 的 auto-register（不再有第二个索引写手）。
8. **`status` 无真源 ⇒ 退场**：`draft / active / suspended / archived` 四态零消费者、零写路径；索引行 `status` 恒为派生常量 `active`；`profile list --status` 删除；状态机一并删除。
9. **不丢数据**：`rebuild --apply` 先写归档快照（两份旧表的全部行 + 将被清理的 `capability_matrix` 行），再单事务落盘；迁移顺序 = 归档 → 重建 → 删旧文件（显式步骤）。
10. **零新迁移、零新配置项、零 HTTP 契约改动**（`capabilities.capability_domains` 是既有键补登记，给它补默认值 `[]` 与 schema 元数据，不是新配置项）。

---

## 一、问题（#102）

### 1.1 实测（2026-12-28，一个真实部署的 `$SHEPHERD_HOME`）

| 位置 | 文件状态 | `profile_registry` 行数 | 谁读它 / 谁写它 |
|---|---|---|---|
| `$SHEPHERD_HOME/registry.db` | 20 KB，WAL | **1** 行（`chuyang`，`draft`，无 `profile.yaml`） | 写：`profile create`（`Registry.insert`）· 读：`profile list/show/validate`、`registry sync --dry-run`、`db_query db="registry"` |
| `$SHEPHERD_HOME/data/registry.db` | **0 字节**、无表 | — | 无（v0.3.1 起的遗留文件） |
| `$SHEPHERD_HOME/data/memory.db` → `profile_registry` | 1.4 MB | **11** 行（3 行有对应磁盘配置、8 行是磁盘上不存在的旧 id；`capability_domains` 非空 9 行） | 读：`flow/avatar.py::display_name`、`perception/capability_matrix.py`；写：`capability_matrix._write_entries`（auto-register） |

磁盘侧：`profiles/` 下 20 个目录 = **7** 个有 `profile.yaml`（身份）+ **12** 个只有 `device_id`（设备目录，不是身份）+ 1 个两者皆无（只有缓存子目录，忽略）。

同一批事实的四种读数（均为实测输出）：

- `profile registry sync --dry-run`：`将插入 7 条`（7 个真 profile **全部** unmanaged）+ `orphans 1 条（chuyang）`，**0 条 update**（现命令没有 update 能力）。
- `profile validate --all` 卫生段：`orphans 1 个` / `unmanaged 7 个`；同时声明了 `capabilities.capability_domains` 的 **6** 个 profile 全部被报 `UNKNOWN_KEY — schema 未登记该键；本仓代码里没有它的读取点 —— 写了不生效`（⇒ 声明全部写了不生效）。
- `display_name(<id>)` 对 7 个 profile 求值：**4 个回落成 id**；1 个显示索引里的旧值（`default`，而 YAML 的 `profile.name` 是 `Default Profile`）；2 个恰好与 YAML 一致。索引里 11 行的 `updated_at` 全停在同一天。
- `capability_matrix`：34 行，**23 行（67.6%）的 `profile_id` 在磁盘上不存在**；行级差异：索引里 3 行「还在」的 profile，**0 行**与 YAML 逐字段相等（`name` / `description` / `model` / `gateway_mode` 至少一列不一致）。

### 1.2 复现链路（分身显示名回退成 id）

1. 分身署名 / 出站身份标签 → `gateway/outbound_identity.py::build_identity` → `flow/avatar.py::display_name(agent)`（`flow/avatar_handoff.py` 同）。
2. `display_name` 打开 `memory.db` 查 `profile_registry.name` → 查不到回落 `agent`。
3. `memory.db` 的那张表自最后一次写入（一个月前的同一天）后再没更新过：新建 / 改名的 profile 从来没进去过 ⇒ 展示层显示 id。
4. 而 `profile create` 写的是**另一份**文件（`registry.db`）—— 写的和读的永不交汇。

### 1.3 根因（互相咬合的四条）

1. **同一张表名、三份物理副本**：`registry.db::profile_registry`（`Registry` 建/写）、`data/registry.db`（0 字节遗留）、`memory.db::profile_registry`（006/013 建，运行时读）。「哪份算数」没有单一口径。
2. **写读错位**：`registry.db` 的唯一写入者是 `profile create`；唯一的活读者 `display_name` 读 `memory.db`。写得越多、读的那份越旧 —— 这不是「偶尔不同步」，是结构性不交汇。
3. **派生索引被当真源用**：`capability_matrix` 从索引的 `capability_domains` 列读「声明」，而 `profile.yaml` 的同一份声明**零读取点**（validate 直接判 UNKNOWN_KEY）；`db_query` 把 `registry` 当独立库暴露；`Registry` 类带 `_ensure_schema()` 副作用（**构造即落盘**），只读命令只好另写一套 SQL（`profile_cli/registry_sync.py::read_registry_records`），两套列清单开始漂移。
4. **三份文档各说一套「住哪儿」**（§1.5），且代码是三套都活着。

### 1.4 与 #102 描述的数字差异（勘误；判据不依赖具体条数）

- `$SHEPHERD_HOME/registry.db` 实测 **1** 行（不是 4）：判据是「登记有、配置无」的 orphan，条数随实例变化。
- `memory.db::profile_registry` 实测 **11** 行（不是 0）：它**有**陈旧数据。问题不是「空」，而是「旧 + 与文件对不上」。
- `db_query` 读的是 `$SHEPHERD_HOME/registry.db`，**不是** `data/registry.db` —— `src/shepherd/tools/db_query.py::_db_path` 对 `registry` 特判（v0.3.1 起，见 [releases/v0.3.1.md](../releases/v0.3.1.md) 的 `#174` 条）。`data/registry.db` 是 0 字节、无表的遗留文件，没有任何代码读它。
- 一份过期注释：`scripts/install.sh` 的 doctor 段写「`shepherd profile validate` 会先构造 `Registry` ⇒ 落 `registry.db`」—— `profile_cli/validate.py` 早就不构造 `Registry`，只走 `read_registry_records`（`mode=ro`）。**注释要改**（§九）。

### 1.5 三份文档的三种口径

1. [配置与实例管理](configuration.md) §2.1：身份真源 = `profile.yaml`；registry 是派生索引，位置在 `$SHEPHERD_HOME/registry.db`；写面未接线，`registry sync --dry-run` 是唯一可用形态。
2. [感知层](perception.md) §六：能力矩阵的「显式声明来自**实例配置**」（读者会以为读 `profile.yaml` 的 `capabilities.capability_domains`）；实现读的是 `memory.db::profile_registry.capability_domains` ⇒ 6 份 YAML 声明全部不生效。
3. [会话与记忆](session-and-memory.md) §4.9：`memory.db` 的载体基线（001–015）里含 `006_profile_registry.sql` 与 `013` 的 `capability_domains` —— 读起来像 `memory.db` 才是这张表的主人。

三份各说一套住址。本设计给一个答案，并把三份改到同一个答案上（§九）。

---

## 二、口径与不变量

- **I1 一事实一来源**：profile 的身份 / 展示 / 能力声明只在 `profile.yaml`。任何「从 DB 读 profile 事实」的路径都是**派生**。
- **I2 派生索引可整表重建**：`rebuild` 之后，索引 == `derive(files)` 的逐字段投影；不依赖旧行（不「合并」、不「保留」）。
- **I3 读事实不读快照**：展示与判定类读必须读 YAML；索引只提供 SQL 查询面。
- **I4 唯一写手**：索引只有 `rebuild` 一个写手。`profile create` / `profile set` 不写它；`capability_matrix` 不写它；运行期没有「顺手同步」。
- **I5 陈旧不改事实**：索引落后（缺行 / 旧值）不影响任何读面结论；只影响 SQL 投影的新鲜度，并在卫生段可见。
- **I6 不丢数据**：重建前归档；归档失败不落盘；不「顺手」删旧文件（显式步骤）。
- **I7 缺文件兜底**：没有 `profile.yaml` ⇒ 不是身份（显示名回落 id、不抛错、**不创建任何文件**）；YAML 读不了 ⇒ 该 id 计入 `unreadable`，`rebuild` fail-closed 不落盘。
- **I8 不造第二套写权限**：索引不是真源 ⇒ 没有 `set registry …` 之类命令；改 `profile.name` 只能 `profile set` 或直接编辑 YAML。
- **I9 索引不加列、不加表、不加迁移**（`memory.db` 载体基线停在 015；006/013 已有全部列）。

---

## 三、真源里有什么：字段 → 键 → 缺省语义

| 字段 | 键（`profiles/<id>/profile.yaml`） | 缺省语义 | 谁读 |
|---|---|---|---|
| 身份 `id` | **目录名**（唯一）；`profile.id` 只是镜像，运行时以目录名为准（`config_loader` 合并时覆写） | — | 所有 |
| 显示名 | `profile.name` | 缺省 ⇒ 展示回落 **id**（不继承上级 profile 的名字） | `profile_files.display_name` / `declared_name` |
| 图标 | `profile.icon` | 缺省 ⇒ 各展示点既有默认（`profile list` 打 `·`；`readiness.resolve_icon` 有默认） | 展示层 |
| 描述 | `profile.description` | `''` | `profile show` / 索引投影 |
| 继承 | `profile.inherits` | `''` | 索引投影 / `show` |
| 模型 | `model.default`（`model.provider` 同行） | `''` | 索引投影 / `show` / 运行时（另一条路：`config_loader`） |
| 网关模式 | `deployment.gateway_mode` | `''` | 索引投影 / `show` |
| 能力声明 | `capabilities.capability_domains`（`list[str]`） | 缺省 = **无声明**（不是「全部能力」） | `capability_matrix`（§5.4） |
| 角色 | 顶层 `role` | 缺省 = 非管理员 | `security/roles.py`（不经索引） |
| 状态 | **无键**（判据 = `profile.yaml` 存在 ⇒ 在用） | §4.5 | — |

**不读、不改、不投影**的遗留键：`profile.version`（无消费者）、`profile.display_name`（旧别名；`identity.py::profile_display_name` 的这条回退读**删除**，只认 `profile.name`）。

---

## 四、唯一派生索引

### 4.1 为什么留它，为什么落在 `memory.db::profile_registry`

必须留的理由：

- `db_query` 的 SQL 查询面要能回答「有哪些 agent、各自声明了什么」（也是这条线的原始诉求）。
- `capability_matrix` 表（013）的 `profile_id` 声明了 `REFERENCES profile_registry(id)` —— 没有这张表，矩阵缓存写不进去。
- `profile validate` 的卫生段要能拿「索引 vs 文件」比差异。

落在 `memory.db` 而不是 `registry.db` 的理由：

- 只有它有迁移账本（`schema_version`）与现成的表：`006` 已建 12 列、`013` 又补了 `capability_domains`；`registry.db` 没有账本，改列只能 ad-hoc `CREATE TABLE IF NOT EXISTS`（老库列永远不齐）。
- 两个活读者（`avatar.display_name`、`capability_matrix`）本来就在这一侧；保留它不需要搬运行时读点。
- `registry.db` 里的东西是**可归档的 1 行 orphan**，删掉不丢数据。

### 4.2 `derive()` 契约（纯函数 · 无 IO 副作用）

```
derive(profiles_dir) -> DeriveResult(
    rows:       list[IndexRow]          # 按 id 升序
    identities: list[str]               # 有 profile.yaml 的目录名（含 unreadable 的）
    unreadable: list[(id, error)]       # 有 profile.yaml 但读不了（YAML 坏 / 顶层非对象 / OSError）
)
```

- 扫 `profiles/*/` 只看目录：有 `profile.yaml` ⇒ **身份**；只有 `device_id` ⇒ **设备目录**（不是身份）；两者皆无 ⇒ **忽略**（不是身份，也不进 orphans）。
- 每个身份产出一行 `IndexRow`（列映射见 §4.3），**不做**：读 `defaults.yaml` / `shared.yaml`（**不合并** —— 合并视图归 `profile get` 与运行时；索引回答的是「这一份文件声明了什么」）、不猜缺省、不补默认名、不读 `profile.id`、不算 hash、不写任何东西。
- `unreadable` 非空 ⇒ `rebuild` fail-closed（§4.4）；`profile list/show` 照旧能显示「配置读不了」。

### 4.3 列映射（`profile_registry` 13 列，形状不变）

| 列 | 来源 | 缺省 / 异常 |
|---|---|---|
| `id` | 目录名 | — |
| `name` | `profile.name` | `''` |
| `icon` | `profile.icon` | `''` |
| `description` | `profile.description` | `''` |
| `status` | 派生常量 `'active'` | —（§4.5） |
| `inherits` | `profile.inherits` | `''` |
| `model` | `model.default` | `''` |
| `gateway_mode` | `deployment.gateway_mode` | `''` |
| `capability_domains` | `capabilities.capability_domains` → `json.dumps(list[str])` | 缺省 / 空 ⇒ `NULL`；非 `list` 或含非字符串 ⇒ `NULL` + `validate` warning（§5.4） |
| `created_at` | `''`（**不伪造**创建时间：索引行没有「profile 建于何时」这个事实） | — |
| `updated_at` | 该行被写入索引的时刻（本地时间 `YYYY-MM-DD HH:MM:SS`，与 SQLite `datetime('now','localtime')` 同口径） | — |
| `config_hash` / `soul_hash` | `NULL`（无消费者，不计算） | — |

> `updated_at` 的语义就此钉死为「这一行由哪次 rebuild 写入」，**不是** profile 的修改时间 —— 否则它又会变成一份会被误读的事实。

### 4.4 重建契约：`shepherd profile registry rebuild`

| 形态 | 行为 |
|---|---|
| `--dry-run`（**缺省**） | 只读、零写入：打印 `insert=N update=N delete=N capability_purge=N` 与逐条 id；`unreadable` 非空照样列出并 **exit 2** |
| `--apply` | 单事务落盘（下） |

`--apply` 的步骤（顺序即契约）：

1. 重新 `derive()`。`unreadable` 非空 ⇒ **不落盘**、exit 2（「要么等于文件，要么保持原样」）。
2. 写归档快照（§7.2）。写不了 ⇒ 不落盘、exit 2。
3. `DELETE FROM capability_matrix WHERE profile_id NOT IN (新集合)` —— **先删子表**：013 的 FK 是默认 `NO ACTION`，先删父行会被 FK 拦。
4. `DELETE FROM profile_registry WHERE id NOT IN (新集合)`。
5. 逐行 upsert：**内容列（`name` / `icon` / `description` / `status` / `inherits` / `model` / `gateway_mode` / `capability_domains`）逐列相等的行跳过**（连 `updated_at` 都不刷新）；不等或缺失才写。
6. `COMMIT`；打印 `inserted / updated / deleted / capability_purged` 与归档路径。

- **幂等**：紧接着再跑 `--apply` ⇒ `inserted=0 updated=0 deleted=0 capability_purged=0`。
- **事务**：`BEGIN IMMEDIATE` + 连接 `PRAGMA foreign_keys=ON`；`memory.db` WAL、`busy_timeout`（缺省 5 s）；事务里只做小 SQL（归档与 `derive` 在事务外先做），拿不到写锁 ⇒ 报「`memory.db` 正被另一个写者占用」exit 2。
- **不建库、不建表**（没有表 ⇒ 报「`memory.db` 未初始化（先跑首次启动 / 迁移）」exit 2，不兼职迁移）；不碰 `memories` / `context_signals` 等其它表。
- **退出码**：`0` 成功 / `2` 用法错或读文件失败（`unreadable`、归档失败、无表、锁冲突）。
- **不删旧文件**，但发现 `$SHEPHERD_HOME/registry.db` 或 `data/registry.db` 时打印退役提示（§7.4）。

### 4.5 `status` / 时间戳 / 已死字段

- `draft / active / suspended / archived` 是 `Registry` 的状态机（`_VALID_TRANSITIONS` / `set_status` / `delete`）里的一套字段：**零调用点**（`src/` 内没有任何地方调 `set_status`），`profile list --status` 只能过滤一个没人维护的列，`profile validate` 的卫生段根本不看它。⇒ **删字段语义、删 `--status`、删状态机**。索引行 `status` 恒为派生常量 `'active'`（「有 `profile.yaml` = 在用」）。
- **不**把 `status` 写进 YAML：没有消费者、没有状态机落点，加一个键等于把死状态机机械化。真要做「停用 / 归档一个 profile」，那是**生命周期**（停 unit / 移走 `profile.yaml` / 迁数据）而不是身份字段，必须另立设计（真源键 + 消费者 + 迁移测试三条齐备）。
- `created_at` 留空、`updated_at` 是索引写入时刻（§4.3）；`config_hash` / `soul_hash` 不写。

### 4.6 陈旧判据（不新增列）

`staleness(files, index)` 就是在卫生段里已有的 `orphans`（索引有、文件无）+ `unmanaged`（文件有、索引无）**加第三类 `drifted`**（id 两边都有、内容列不全等）。逐列比较 `derive()` 与索引行即可 —— 不需要 `built_at` 列或元数据表。

- 呈现：卫生段三项 + 指路 `profile registry rebuild --dry-run`；**仍不参与退出码**（既有裁定：登记落后不是「这份配置错」）。
- `profile show` 现在打给 stderr 的 `PROFILE_METADATA_STALE` 保留（`registry.model` ≠ YAML 时），文案指路改 `rebuild`。

---

## 五、读者统一路径

**一句话规则**：展示 / 身份 / 配置读 `profile.yaml`；SQL 查询读索引；谁都不读「另一份 DB 的副本」。

### 5.1 共享访问层 `src/shepherd/profile_files.py`

- 由 `src/shepherd/profile_cli/filesystem.py` **上移**而来：运行时与 CLI 共用同一实现（**不保留旧模块**；6 个 `profile_cli/*` 导入点 + 1 个测试改 import）。
- 既有 API 原样保留：`resolve_home` / `profiles_root` / `config_path` / `profile_exists` / `scan_dirs` / `identity_dirs` / `load_yaml` / `ProfileIdentity.from_config`。
- 新增两个名字解析（**一条实现**）：
  - `declared_name(profile_id) -> str`：`profile.name` 的**声明值**；没声明 / 读不到 ⇒ `''`（要区分「没名字」的调用方用它：systemd `Description=`、`profile show`）。
  - `display_name(profile_id) -> str`：`declared_name(...) or profile_id`（展示用，永不抛错，永不返回空）。
  - 两者都按 `(path, mtime_ns, size)` 进程内缓存 `profile.yaml` 的解析结果（YAML 坏 ⇒ 当未声明 + debug 日志）；**不触碰任何数据库**。
- 路径唯一出口仍是 `paths.get_shepherd_home()` / `get_profiles_dir()`。

### 5.2 `display_name` 一条实现（调用点清单）

| 调用点 | 现在 | 之后 |
|---|---|---|
| `flow/avatar.py::display_name` | `memory.db::profile_registry.name` → 回退 id | `profile_files.display_name` |
| `flow/avatar.py::AvatarRecord.host` | 经 `display_name` | 同上（间接，不改代码） |
| `gateway/outbound_identity.py::build_identity` | 经 `avatar.display_name` | 同上（不改代码） |
| `flow/avatar_handoff.py` | 经 `avatar.display_name` | 同上（不改代码） |
| `identity.py::profile_display_name` | 自己读合并配置的 `profile.name`（还会回退旧别名 `profile.display_name`） | 改调 `profile_files.display_name`；**去掉旧别名** |
| `identity.py::display_name` | `agent.json.display_name` → `profile_display_name` | **不变**：注册快照优先（那是牧笛侧已登记的名字，属远端登记副本，不是本地注册表；口径写进 docstring） |
| `deploy/service_unit.py::read_profile_display_name` | 自己读 YAML | 改调 `profile_files.declared_name`（`None` 契约保持：读不到返回 `None`，调用方回落 id） |
| `gateway/run_feishu.py` 的 `_agent_profile`（就绪播报的 name/icon） | 读 YAML | 不变（已是真源读） |
| `profile_cli/filesystem.py::ProfileIdentity` | 读 YAML | 同一个 `ProfileIdentity.from_config`（文件上移后就是同一函数） |

兜底与副作用（进测试断言）：

- 无 `profile.yaml` ⇒ `declared_name` 为 `''`、`display_name` 为 id；**不创建任何文件**、不碰 DB。
- 旧实现 `display_name` 用 `sqlite3.connect(memory_db_path)`（默认读写模式）：**库不存在时会顺手建出一个 0 字节 `memory.db`**（实测：查表失败但文件已存在、0 字节）。新实现不再有这种副作用。
- `memory.db` 缺失 / 损坏时，新旧行为对比：旧 ⇒ 回落 id；新 ⇒ 照常返回 YAML 名。

### 5.3 索引读者（SQL 投影）

- `profile_cli/registry_sync.py` → 改名 `profile_cli/registry.py`：`read_registry_records` 改为读 `memory.db`（`file:…?mode=ro`；库 / 表不存在 ⇒ `{}`；库坏 ⇒ `None`；**不建库、不补表、不写行**）。
- `profile list` / `show` / `validate` 的卫生段与元数据注解随之读 `memory.db` 索引（语义不变：派生注解 + stale 提示）。
- `tools/db_query.py`：**移除 `registry` 入口** —— `DB_PURPOSES` / `DB_WHITELIST` / `_db_path` 的 `registry` 特判 / `db_name_for_path` / `db_map_block` / 工具描述里的库名枚举全改；`memory` 的描述补「含 `profile_registry`（派生索引）」。命中 `db="registry"` 时给专属报文（不是「库名非法」）：

  > `registry` 入口已移除：profile 索引并入 `memory.db` 的表 `profile_registry`（派生投影，真源是 `profiles/<id>/profile.yaml`）—— 请用 `db="memory"`。

- `tools/read_file.py` 的框架库路径映射（走 `db_name_for_path`）随之只认 `memory.db`。
- 这是**给模型的工具面变化**（白名单库名少一个）⇒ 记 CHANGELOG / release note；无 HTTP 契约变化。

### 5.4 能力矩阵：声明源改回配置

- `perception/capability_matrix.py::_build_from_declarations`：用 `identity_dirs()` 枚举（`profile_files`），对每个 id 调
  `load_config_value("capabilities.capability_domains", agent=id)`。
  **必须是这个入口**（`config_consumers` 只认 `load_config_value` / `load_feature_flag` / 链式 `.get`），否则 `validate` 仍判它「没有读取点 —— 写了不生效」。
- `config_loader.DEFAULT_CONFIG` 增 `capabilities.capability_domains: []`（默认空数组 = 无声明）；`config_schema.CONFIG_SCHEMA` 增同名条目（`list[str]`、生效时机 `live`、`writable_by = agent`、note 指回[感知层](perception.md) §六）；`config_validator` 加形态校验：非 `list` / 含非字符串 ⇒ **warning**（不阻断；投影记 `NULL`）。
- `_write_entries`：
  - **删除 auto-register 分支**（那段 `INSERT INTO profile_registry (id, name, model, status) VALUES (?, ?, 'deepseek-v4-flash', 'active')` 必须消失 —— 它给索引写了假名、假模型、假状态）。
  - 写 `capability_matrix` 前先取索引里现存的 id 集合；不在集合里的 profile **跳过**该 profile 的缓存行 + 单条汇总 `WARN`（`profile_index_missing`），**不重试、不写索引**。`build()` 的返回值（domain → profile_ids）**不变**（内存里仍是从真源算出的答案）。
- 说明：perception 层当前**未接线**（`src/` 内零构造点，只有测试）；本决定只统一声明源与写入约束，**不接线、不扩容**。

### 5.5 `profile` CLI 命令面

| 命令 | 变化 |
|---|---|
| `profile create` | 只写 `profiles/<id>/profile.yaml`（+目录）；**不再写 `registry.db`**；`DuplicateError` 那条「文件写了但登记失败」的半失败分支随之消失；成功输出补一行 `下一步：shepherd profile registry rebuild`（SQL 投影可见用） |
| `profile set` | 不变（只写 L3 原始文件；**不同步索引** —— 既有 ADR 口径） |
| `profile registry` | `sync` **删除**（不留别名）；新子命令 `rebuild [--dry-run\|--apply]`（§4.4） |
| `profile list` | 删 `--status`；三区照旧（identities / device dirs / registry orphans） |
| `profile show` | 不变（`PROFILE_METADATA_STALE` 文案指路改 `rebuild`） |
| `profile validate` | 卫生段三项（`orphans` / `unmanaged` / `drifted`）；指路 `rebuild --dry-run`；`capabilities.capability_domains` 不再是 UNKNOWN_KEY |

### 5.6 `src/shepherd/registry.py` 退役

- 删除整个模块（`Registry` / `ProfileRecord` / `DuplicateError` / `StatusTransitionError`）；派生索引逻辑搬到新模块 `src/shepherd/profile_index.py`（`derive` / `read_index` / `rebuild_index` / `IndexRow` / `StaleReport`）。
- 唯一的生产调用点是 `profile_cli/profile.py::_cmd_create`（已按 §5.5 去掉）；其余引用全在测试（§十）。
- **不保留兼容别名**：`shepherd.registry` 这个名字随文件一起消失。

---

## 六、写者与写路径（一张表看完）

| 写者 | 写什么 | 之后 |
|---|---|---|
| `profile create` | `profile.yaml` + `registry.db` 一行 | **只写 `profile.yaml`** |
| `profile set` | `profile.yaml`（文本级最小 diff） | 不变 |
| `profile registry rebuild --apply` | `memory.db::profile_registry`（upsert + 删孤儿）、`capability_matrix` 孤儿行、归档 JSON | **唯一写索引的地方** |
| `capability_matrix._write_entries` | `capability_matrix` + auto-register 写 `profile_registry` | 只写 `capability_matrix`（且跳过索引里没有的 id） |
| `migration_runner.merge_registry_if_exists` | 把旧 `registry.db` 并进 `memory.db` | **删除**（`Registry` 退役后没有存在理由；只剩两个测试引用） |
| 人直接编辑 `profile.yaml` | 真源 | 不变（下次 `rebuild` 回归一致） |

---

## 七、旧数据迁移与移除（不丢数据）

### 7.1 清点（2026-12-28 实测，一个真实部署）

- `registry.db`：1 行（`chuyang`，无配置）。
- `memory.db::profile_registry`：11 行 = 3 行有配置（**0 行**逐字段相等）+ 8 行无配置（`capability_domains` 非空 7 行）。
- `capability_matrix`：34 行，23 行指向无配置 id。
- `data/registry.db`：0 字节，无表。

### 7.2 归档快照

- 路径：`$SHEPHERD_HOME/data/backups/profile-registry-<UTC 时间戳 YYYYMMDDTHHMMSSZ>.json`（目录不存在则创建；同名已存在 ⇒ 失败、不覆盖）。
- 权限：目录 `0700`、文件 `0600`（含 profile 描述，可能含部署细节；不进仓库）。
- 内容（`schema: 1`）：`generated_at`、`shepherd_home`、`pending`（本次计划 `insert/update/delete/drifted` 的 id）、`sources.memory_db_profile_registry`（**全部**行原样）、`sources.legacy_registry_db`（`present` + 全部行；读不到 ⇒ `present: false` 如实写）、`capability_matrix`（`total` + 将被清理的行原样）。
- 写失败 ⇒ `rebuild --apply` 不落盘、exit 2。
- 不自动清理旧快照（运维自定）；输出里给路径。

### 7.3 一次性迁移步骤（升级时执行）

1. 备份两份库（WAL 下用 `.backup`，不是 `cp`）：
   `sqlite3 "$SHEPHERD_HOME/data/memory.db" ".backup '$SHEPHERD_HOME/data/backups/memory-pre-profile-index-<ts>.db'"`
2. 升代码（新代码不再读 `registry.db`）。
3. `shepherd profile registry rebuild --dry-run` → 核对计划（本机实测：`insert=4 update=3 delete=8 capability_purge=23`，`unreadable=0`）。
4. `shepherd profile registry rebuild --apply` → 归档 + 落盘 + 计数。
5. 核对：`select count(*) from profile_registry` == 有 `profile.yaml` 的目录数（本机 7）；`select count(*) from capability_matrix where profile_id not in (…)` == 0；`profile validate --all` 卫生段三项全 0；显示名回归 YAML 名；`profile get <id> capabilities.capability_domains --json` 的 `dead=false`。
6. 删旧文件（**显式步骤**，工具不代劳；归档已完成）：
   `rm -f "$SHEPHERD_HOME/registry.db" "$SHEPHERD_HOME/registry.db-wal" "$SHEPHERD_HOME/registry.db-shm" "$SHEPHERD_HOME/data/registry.db"`
7. 回滚：把第 1 步的备份 `cp` 回 `memory.db`（索引是派生表，最坏情形是「索引回到旧值」）；代码回退到上一版即可（**无 schema 迁移** ⇒ 降级安全；旧代码若发现 `registry.db` 不在会新建一个空库，表现为全部 `unmanaged`，不崩）。

### 7.4 旧文件的退役判据 / 提示

`rebuild --apply` 发现旧文件时输出（不删、不改）：

```
! 已退役的旧文件仍在（无代码读取）：
  $SHEPHERD_HOME/registry.db（1 行）→ 归档快照：…/profile-registry-<ts>.json
  确认后删除：rm -f $SHEPHERD_HOME/registry.db $SHEPHERD_HOME/registry.db-wal \
                     $SHEPHERD_HOME/registry.db-shm $SHEPHERD_HOME/data/registry.db
```

判据：`registry.db` 不再被任何代码写入 ⇒ 它上面的行只会更旧；它也不在索引重建的输入里（输入只有 `profiles/*/profile.yaml`）。

### 7.5 谁能跑

- `rebuild --apply` 写 `memory.db`：本地运维命令，需要部署用户对 `memory.db` 的写权限；不新增权限档、不开 HTTP 端点、不需要 `platform-admin`（与 `profile set` 同级，作用域是全实例的派生索引）。

---

## 八、向后兼容与缺文件兜底

| 场景 | 行为 |
|---|---|
| 目录无 `profile.yaml`、只有 `device_id` | 不是身份：不投影、`display_name` 回落 id（该 id 本就没有真名）、`list` 的 device dirs 照旧 |
| 目录两者皆无 | 忽略（不进 identities / device dirs / orphans 任何一区） |
| `profile.yaml` 坏 / 顶层不是对象 | `scan_dirs` 带 `error`；`declared_name` 为 `''`、`display_name` 回落 id；`rebuild` **fail-closed**；`validate` 报 error |
| `profile.id` ≠ 目录名 | **以目录名为准**（`config_loader` 合并时已覆写 `profile.id`）；`validate` 新增 warning `PROFILE_ID_MISMATCH` |
| `memory.db` / 表不存在（全新安装没跑迁移） | `read_index` ⇒ `{}`（不建库）；`display_name` 不碰 DB；`rebuild --apply` 报「记忆库未初始化」exit 2（**不建表**：建表是 006 的事） |
| `capability_domains` 列不是合法 JSON | 读侧当空 + WARN（不崩）；`validate` 报 warning |
| 旧 `registry.db` 还在 | 无代码读它；`rebuild --apply` 打退役提示（§7.4） |
| 降级到上一版 | 无 schema 迁移 ⇒ 安全；旧代码读不到 `registry.db`（已删）时建空库 ⇒ 全 `unmanaged`，不崩 |
| 升级前在旧版下 `create` 过的 profile | 它有 `profile.yaml` ⇒ `rebuild` 自然把它投影进来（不依赖旧登记） |

---

## 九、文档统一

| 文档 | 改动 |
|---|---|
| 本篇 `docs/design/profile-registry.md` | 新增 |
| [configuration.md](configuration.md) §2.1 | 「`list` / `show` 以文件系统为准」段改写：删除「`registry sync --dry-run` … 写面仍未接线」，改为「唯一派生索引 = `memory.db::profile_registry`；唯一写手 `rebuild`；读面不读索引；卫生段三项」+ 链接本篇；校验面里「`--status` 之类……不提供」改为「`--status` 已删除」；§十 验证命令 `registry sync --dry-run` → `registry rebuild --dry-run` |
| [perception.md](perception.md) §六 | 声明源写明为 `profile.yaml` 的 `capabilities.capability_domains`（经 `load_config_value`），并链接本篇 §5.4 |
| [session-and-memory.md](session-and-memory.md) §4.9 | 一句注明：`006` / `013` 建出的 `profile_registry` 是**派生索引**（真源 `profiles/<id>/profile.yaml`），`memory.db` 不因承载它而成为 profile 主数据 |
| [docs/README.md](../README.md) | 目录第 41 条 + 「文档 ↔ 代码映射」新增一行 |
| [ADR.md](../ADR.md) 索引 / [ADR-A108](../adr/ADR-A108-profile-yaml-single-source.md) | 新增 2026-12-28 条目（本设计，`ADR-A108`） |
| `scripts/install.sh` 的过期注释 | 实现卡（M5）更正：`profile validate` 已不构造 `Registry` |
| [configuration-facts.md](configuration-facts.md) | **生成物**：M4 已落地 schema 条目并重跑 `scripts/gen-config-table.py`（`--check` 零 diff） |
| [migration-baseline.md](migration-baseline.md) | 不改（无新迁移） |

---

## 十、可测试窗口

新增：

- `tests/test_profile_index.py`：`derive` 纯函数（三类目录、缺省、坏 YAML 进 `unreadable`）；`--dry-run` 不写任何字节（含不建库）；`--apply` 的 `insert/update/delete/capability_purge` 计数；**幂等**（再跑 0 变化且 `updated_at` 不变）；`unreadable` ⇒ 不落盘 exit 2；归档失败 ⇒ 不落盘；FK 顺序（先清 `capability_matrix` 再删父行）；归档 JSON 内容（含旧表全行）；`status` 常量；无表 ⇒ exit 2 且不建表。
- `tests/test_profile_files.py`（或并入上一文件）：`ProfileIdentity.from_config`；`declared_name` / `display_name`（有名字 / 缺省回落 id / YAML 坏回落 id / **`memory.db` 不存在时不得创建任何文件**）；`mtime` 缓存失效（改 YAML 后取到新值）。

要改的既有用例（夹具从「写 `profile_registry`」换成「写 `profiles/<id>/profile.yaml`」，断言不动）：

- `tests/test_avatar_identity.py`、`tests/test_avatar_handoff.py`、`tests/test_outbound_identity.py`、`tests/test_tool_outbound_delivery.py`。
- `tests/test_db_query.py`：`registry` 不在白名单（报错指向 `memory`）；`db="memory"` 能查 `profile_registry`；`_db_path` / `db_name_for_path` / 白名单枚举更新。
- `tests/test_profile_validate.py` / `tests/test_profile_get.py`：卫生段三项；`rebuild --dry-run` 计划；`--status` 不再存在（argparse 未知参数 ⇒ exit 2）。
- `tests/test_capability_matrix.py`：声明来自 YAML；**auto-register 已删除**（`build()` 不改 `profile_registry`）；索引缺行 ⇒ 跳过缓存行 + WARN，但 `build()` 返回值仍含该 profile。
- `tests/test_migration.py` 里 `merge_registry_if_exists` 的两个用例随方法一起删除。
- `tests/test_identity_client.py` 里 `profile_names` 相关断言（去 `profile.display_name` 旧别名）。
- `tests/test_memory_db_first_start.py`：`profile_registry` 仍在 006 建表清单里（**不改**，只是确认没被误删）。

同名陷阱：`tests/test_registry.py` 测的是**工具注册表**（`tools/registry.py`），与本设计的 profile registry 无关，不要顺手改。

守卫 / 生成物（实现卡跑）：`tests/test_config_consumers.py`、`scripts/gen-config-table.py --check`、`tests/test_profile_paths_single_source.py`（路径出口未变）、`python -m compileall -q src` + `import shepherd`。

---

## 十一、实施拆解（M1–M5）

- **M1 · 真源访问层上移**：`profile_cli/filesystem.py` → `src/shepherd/profile_files.py`（新增 `declared_name` / `display_name` + `mtime` 缓存）；6 个 `profile_cli/*` 导入点 + 1 测试改 import；`avatar.display_name` / `identity.profile_display_name` / `deploy/service_unit.read_profile_display_name` 改调同一实现；`identity.profile_display_name` 去掉旧别名读。
  **验收**：§十 第 1–2 组 + `pytest tests/test_avatar_identity.py tests/test_avatar_handoff.py tests/test_outbound_identity.py tests/test_tool_outbound_delivery.py tests/test_identity_client.py -q`。
- **M2 · 派生索引模块 + 重建命令**：新增 `src/shepherd/profile_index.py`（`derive` / `read_index` / `rebuild_index`）；`profile_cli/registry.py`（`rebuild --dry-run|--apply` 取代 `sync`）；删除 `src/shepherd/registry.py` 与 `migration_runner.merge_registry_if_exists`；`profile create` 去掉 `Registry` 写入、`profile list` 删 `--status`、validate 卫生段加 `drifted`。
  **验收**：`tests/test_profile_index.py`（新）+ 改过的 `test_profile_validate.py` / `test_profile_get.py` / `test_migration.py`。
- **M3 · 工具面收口**：`db_query` 移除 `registry`（白名单 / `_db_path` 特判 / `db_name_for_path` / `db_map_block` / 描述）；`read_file` 映射随之；专属报错文案。
  **验收**：`tests/test_db_query.py`；`db_query db="memory" sql="select id,name from profile_registry"` 七行（实例核对）。
- **M4 · 能力矩阵声明源**：`DEFAULT_CONFIG` + `CONFIG_SCHEMA` 补 `capabilities.capability_domains`；`config_validator` 形态校验；`_build_from_declarations` 改 `load_config_value(..., agent=id)`；删 `_write_entries` 的 auto-register + 缺行跳过 WARN；重跑 `scripts/gen-config-table.py`。
  **验收**：`tests/test_capability_matrix.py`、`tests/test_config_consumers.py`、`gen-config-table.py --check` 零 diff。
- **M5 · 迁移与收尾**：`scripts/install.sh` 过期注释；`profile create` 下一步提示；`rebuild --apply` 退役提示；§九 的实现侧文档定稿；CHANGELOG / release note 写「`db_query` 少一个库名」。
  **验收**：§十二 全绿 + 在一个隔离实例上跑通「`--dry-run` → `--apply` → 核对 → 删旧文件」。
- 依赖：M2 依赖 M1（`derive` 用 `identity_dirs`）；M3 / M4 依赖 M2（索引读口）；M5 最后。每个 M 一个 PR（单 commit）；**本卡（D0）只有这一个 docs PR**。

---

## 十二、验收标准

1. **展示名**：7 个有配置的 profile 全部显示 YAML 的 `profile.name`（现状实测：4 个回落 id、1 个显示旧值）。
2. **重建计划**：`registry rebuild --dry-run` 在现状实例上给 `insert=4 update=3 delete=8 capability_purge=23`、`unreadable=0`（其它实例看集合差，不看数字）。
3. **重建结果**：`--apply` 后 `profile_registry` 行数 == 有 `profile.yaml` 的目录数；再跑 `--dry-run` 报 0 变化；`validate --all` 卫生段 `orphans=0 unmanaged=0 drifted=0`。
4. **声明可读**：`capabilities.capability_domains` 的 `UNKNOWN_KEY` 消失；`profile get <id> capabilities.capability_domains --json` 的 `dead=false`、`refs` 指向 `perception/capability_matrix.py`。
5. **工具面**：`db_query db="registry"` ⇒ 明确迁移报错（指路 `db="memory"`）；`db_query db="memory" sql="select id,name from profile_registry"` ⇒ N 行。
6. **不丢数据**：归档 JSON 里可见原 11 行（含 8 个已消失 id 与它们的 `capability_domains`）与原 1 行 orphan、原 23 行 `capability_matrix`。
7. **兜底**：删掉 `memory.db` 后 `display_name` 仍正确且不产生新文件；YAML 写坏后 `rebuild --apply` 不落盘、exit 2。
8. **文档**：`bash scripts/check-docs.sh` 通过；`bash scripts/prepush-redline-check.sh --worktree` 通过（扫描行数 > 0）。

---

## 十三、风险与缓解

- **删行误伤** → 归档先于写入（归档失败不落盘）+ 单事务 + 幂等 + `--dry-run` 是缺省。
- **并发写 `memory.db`**（网关写记忆）→ WAL + `BEGIN IMMEDIATE` + `busy_timeout`；事务内只有小 SQL（归档与 `derive` 在事务外）；拿不到锁就说清楚，不重试不降级。
- **索引仍会漂移**（`set` 不同步是刻意的）→ 定位清楚（投影非事实）+ 卫生段 `drifted` + `show` 的 STALE 指路；任何读面结论不依赖它。
- **`capability_matrix` 缓存缺行**（没 rebuild 就 build）→ WARN + 跳过；perception 未接线 ⇒ 当前无现网影响。
- **`profile_cli/filesystem.py` 上移的导入面** → 仓库内只有 6 个 `profile_cli/*` + 1 个测试导入（已列）；不保留旧模块，避免「两个实现」。
- **索引列语义变化**（`status` / `created_at` / `updated_at`）→ 消费方只有 `list/show` 的打印，无逻辑依赖；首次 `rebuild` 后生效。
- **`DEFAULT_CONFIG` 新增 `capabilities.capability_domains: []`** → 合并语义是 list 覆盖 ⇒ 不声明就是空数组（= 无声明），不影响其它键。
- **归档快照含 profile 描述** → 落 `$SHEPHERD_HOME/data/backups/`、`0600`，不进仓库。
- **`profile get` / `validate` 事实表随 schema 变化** → 生成物，M4 里重跑并按零 diff 验收。

---

## 十四、被否决的替代方案

- **(a) 把索引搬回 `registry.db`、删掉 `memory.db::profile_registry`** —— 否决：`registry.db` 没有迁移账本（改列只能 ad-hoc），没有 `capability_domains` 列，两个活读者都在 `memory.db` 侧；删 `memory.db::profile_registry` 还要重建 `capability_matrix`（013 的 FK）⇒ 等于为了搬家再多做一次迁移。
- **(b) 三份都留，靠 `sync` 保持一致** —— 否决：#102 的病根就是多份；多写手 = 永不收敛（`profile create` 写了几个月，另一份一行都没变）。
- **(c) 读面读派生索引（加缓存 / TTL）** —— 否决：把「事实」与「快照」的差别交给刷新机制 —— 这正是 #102 的成因。
- **(d) 干脆不留任何索引（`profile_registry` 也删）** —— 否决：`capability_matrix.profile_id` 的 FK 与 `db_query` 的 SQL 面都需要它；删表要重建表（迁移），反而更大；卫生段也需要比对物。
- **(e) 把 `status` 四态写进 `profile.yaml`** —— 否决：零消费者、零写路径、零状态机落点；给死字段配一个键只会更糟。
- **(f) `db_query` 保留 `registry` 别名、指向 `memory.db`** —— 否决：一个库两个名字 = 又一份口径，且 `db="registry"` 会变成可查 `memory.db` 全表的欺骗性入口；按命名口径直接删 + 明确迁移报错。
- **(g) `profile create` / `set` 之后自动 rebuild** —— 否决：写路径副作用扩散（create 已经有「文件写了但登记失败」的半失败面）；卫生段 + 提示已足够，索引落后不伤读面。
- **(h) 用 `built_at` 列 / 元数据表记新鲜度** —— 否决：`memory.db` 载体基线冻结在 015，新增表列要另开迁移；「陈旧 = `derive()` 与索引逐列比较」不需要它。
- **(i) 让 `avatar.display_name` 改读 `agent.json.display_name`** —— 否决：那是远端（牧笛）登记快照，可能过期且依赖注册；本地展示名的真源是 `profile.name`。
- **(j) 让 `display_name` 读合并配置（`load_profile_config`）** —— 否决：展示名是「这一份文件声明了什么」，合并不改变它，却引入 defaults / shared 依赖与更重的加载；`profile_files` 只读 L3。

---

## 十五、范围外（明确不做）

- HTTP 契约、新权限档、新端点：零改动。
- 不接线 perception 层（`capability_matrix` / `perceiver` / `scheduler`）；不重建 `capability_matrix` 表的 FK。
- 不改 `memory.db` 载体基线（仍 015）、不出新迁移。
- 不新增「profile 删除 / 归档」命令（今天的「删 profile」= 删目录，没有命令；不在本设计扩面）。
- 不动 `src/shepherd/profiles.py` 里的模型预设（`profiles.<name>` 是 model preset，与 profile 身份同名不同物）—— 只提示别混淆。
- 不清理无消费者的遗留键（`profile.version` 等）。
