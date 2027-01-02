# 配置与实例管理

> 配置如何分层、如何校验、如何用命名预设切换形态，以及为什么内置默认值必须能随仓库公开。
> **面向读者**：部署者、调整配置层级的贡献者。
> **前置阅读**：[架构总览](../architecture.md)

---

## 一、定位

部署者拿到框架的第一件事就是配置。配置机制要回答五个问题：

1. **默认值从哪来**——没有任何配置文件时，框架靠什么跑起来
2. **实例怎么覆盖**——同一份代码怎么服务不同实例
3. **覆盖的优先级**——多处配置冲突时谁说了算
4. **错了怎么发现**——配错了是静默降级、启动崩溃，还是明确报错
5. **实例怎么被创建与常驻**——新增一个实例，是编辑一堆文件，还是一条命令（§七）

---

## 二、五层配置

按优先级从低到高：

| 层 | 来源 | 用途 |
|---|---|---|
| **L0** | 代码内置默认 | 无任何文件也能跑 |
| **L1** | `~/.shepherd/defaults.yaml` | 可选文件覆盖（兼容旧实例，不存在则跳过） |
| **L2** | `~/.shepherd/shared.yaml` | 实例共享配置（该实例下所有智能体共用） |
| **L3** | `~/.shepherd/profiles/<id>/profile.yaml` | 单个智能体的覆盖 |
| **L4** | `SHEPHERD_OVERRIDE_*` 环境变量 | 运行时覆盖（临时调试、容器部署） |

**合并语义**：逐层深合并，高层覆盖低层；未出现的键保持下层值（而不是整块替换）。

**实例层覆盖示例（L2）**——`~/.shepherd/shared.yaml` 写 `memory.injection.*` 即可调整该实例下所有智能体的记忆注入条数（默认 3 / 3 / 5 / 8）：

```yaml
memory:
  injection:
    short_term: 3
    decay: 3
    shared_long_term: 5
    own_long_term: 12   # 本实例抬高自有长期记忆段上限
```

单实例覆盖写在 `~/.shepherd/profiles/<id>/profile.yaml` 的同名路径；键语义与校验见 [memory-write-channel.md](memory-write-channel.md) §5.1。

**为什么删掉「实例默认文件」这一层**：早期设计里有一份实例级 `defaults.yaml`，后来把它**收敛进代码**（L0）。原因是它与代码默认值构成双份真相——两者都"算默认"，改一处忘一处就会漂移，而漂移的后果是**不同机器的行为不一致**。现在默认值只有一个来源：代码。

### 2.1 配置键的事实模型

五层合并解决「值是多少」，但不回答另外四个问题：

- 这个键**现在生效**的值是多少？
- 它**来自哪一层**（L0 代码默认 / L1 defaults.yaml / L2 shared.yaml / L3 profile.yaml / L4 环境变量）？
- 改了它，**哪个进程、什么时候**生效？
- 这个键**到底有没有消费者**，改了是不是白改？

没有这四个答案，改配置只能靠「读代码 + 猜 + 重启试试」。所以配置面需要一张**事实模型**，而不是再加几个命令。

**五列，各有唯一来源**：

| 列 | 来源 | 为什么是这里 |
|---|---|---|
| 类型 / 默认值 | `DEFAULT_CONFIG` | 已有唯一真源；schema **不存值**，只存元数据 |
| 消费者 | **扫描得出**（AST 找字面量 + 三个读入口） | 人工登记行号必然漂移；漂移的事实表比没有更危险 |
| 生效时机 | `CONFIG_SCHEMA` 声明 | 无法从代码推导，必须人工声明（见 §2.2） |
| 可写角色 | `CONFIG_SCHEMA` 声明 | 同上；写成三档而不是在 `set` 里堆 if-else |
| 备注 / 弃用 | `CONFIG_SCHEMA` 声明 | 别名与弃用必须有落点，否则只能写在提交信息里 |

**`CONFIG_SCHEMA`**（`src/shepherd/config_schema.py`）每个叶子键一条 `KeySpec`：

- `type` / `optional` / `enum` / `min` / `max` —— 类型与取值约束
- `reload` / `processes` —— 生效语义（§2.2 四态）
- `writable_by` —— `agent` / `human` / `none`（§2.4 权限边界）
- `deprecated` / `alias_of` —— 弃用与别名（旧名读兼容，`validate` 告警）

三条纪律：

1. **默认值只有一份**（`DEFAULT_CONFIG`）。schema 不存 `default`，也不允许出现「兼容常量」——第二个默认值就是下一次漂移的种子。
2. **`consumers` 不进 schema**。它由 `scripts/gen-config-table.py` 扫描生成，写进 `docs/design/configuration-facts.md`；CI 跑一次 `git diff --exit-code`，表与代码不同步就红。
3. **读入口只有两个**：`load_config_value()`（任意值）与 `load_feature_flag()`（布尔）。二者**对未在 `DEFAULT_CONFIG` 声明的路径直接 `raise`** —— 拼错的键名不会被默默当成某个默认值，实际生效的也就不会是「另一个数」。裸写 `config.get("a", {}).get("b")` 视为违规：它同时是「L4 覆盖静默失效」「死键」「改了要重启却没人知道」的共同来源。

**死键与未知键**：`UNKNOWN_KEY`（配置里有、schema 没有）与 `DEAD_CONFIG`（schema 有、代码没读）默认 `warning`，`--strict` 升为 `error`。**但 `set` 遇到未知键永远是 `error`** —— 写入未知键就是亲手制造死配置。豁免命名空间集中成一个常量（`profile.*` / `providers.*` / `deployment.<platform>.*` / `custom.*` / `x-*` / `mcp.servers.*` —— MCP server 名是 Profile 自定的动态空间，条目结构由 `mcp/config.py::check_mcp_config` 校验并走 `MCP_CONFIG_INVALID` 档），不散在各处 if-else。

**读面：`shepherd profile get`（只读事实查询）**

四个问题有四个字段，全部来自上面的单一真源，命令里不另存副本：

| 形态 | 输出 | 说明 |
|---|---|---|
| `profile get <id> <key>` | 一行 `key = value [层 path] 生效: X 可写: Y` | 人读；死键追加 `· 死键（无消费者）`，且 `生效` 显示 `never（声明 …）` |
| `profile get <id> <key> --json` | 固定字段 + `schema_version` | `key / present / value / type / origin{layer,path,env} / shadowed[] / reload / processes / writable_by / deprecated / deprecated_alias / dead / refs`（另有只增不改的 `dynamic` / `note` / `alias_of`：`dynamic` 标出「块级变量键读取 ⇒ 不能判死」） |
| `profile get <id> <prefix>` | 子树 | `profile get <id> model` 是最常用的形态（前缀下全部叶子，逐行同格式） |
| `profile get <id> --all` | schema 全量 + 末尾「未知键 / 死键」 | `--only-alive` 只出有消费者的键（脚本用） |

- **`dead` / `refs` 由 `config_consumers` 扫描得出**，不是 schema 里手写的标记：`refs` 是 `文件:行`，`dead` = 没有读取点且不在「块级变量键」的读取范围内。**豁免命名空间不判死**（它们按动态键查找，扫描看不见消费者）。
- **`origin` 的最后一层是生效来源**，之前的都在 `shadowed[]` 里（带 `value`）—— 「L4 覆盖了 L3 的哪个值」因此可核对，不靠推测。
- **旧键别名与运行时同口径**：`model.compress_threshold` 是只读别名，运行时只在**新键未被显式写过**时回看它（`context/window.py::compression_policy`）。读面必须复述同一件事，否则同一个屏幕上的两行会各说一个数（曾实测：新键行报 L0 的 `0.5`，紧接的派生行报别名的 `0.35`）。因此：
  - 值来自别名 ⇒ `value` 是别名的值、`origin.layer/path` 是**别名那一层与那行**、行尾标 `← 旧键别名（已弃用）`；`--json` 另给 `deprecated_alias`（无别名 ⇒ `null`）；新键自己被压掉的层留在 `shadowed[]`。
  - 新键被显式写过 ⇒ 别名被压掉，别名那条来源进 `shadowed[]`（多一个 `key` 字段标明是**哪个键**的条目）；反过来 `get <别名>` 除 `· 已弃用 → <新键>` 外再标 `· 未生效（新键已声明）`。
- **schema 认得、配置里没写的键不是「键不存在」**：可选键（`OPTIONAL_KEY_WHITELIST`）与弃用旧键都没有内置默认值，按「不存在」报会把同名键同时列进「最近似」，自相矛盾。这类键退出码 `0`，回一句「`<key>` 未声明；新真源 `<新键>` = X [层 path]」（可选键则注明「可选键，缺省时消费方自行容错」）。
- **`get` 不读 registry**：身份存在性判据是 `profiles/<id>/profile.yaml` 存在。退出码 `0` 命中 / `1` 键不存在 / `2` 配置读不了或校验失败 / `3` profile 不存在。
- 值来自五层合并（含 L4），所以 `SHEPHERD_OVERRIDE_*` 的效果与「哪个文件被压掉」在同一条输出里可见。

**`list` / `show` 以文件系统为准**：`list` 分三区 —— `profiles`（有 `profile.yaml`）/ `device dirs`（只有 `device_id`，**不是身份**）/ `registry orphans`（索引里有、文件没有）；`show` 以 YAML 为身份字段来源，索引只作派生元数据注解，`registry.model` 与 YAML 不一致时向 stderr 打 `PROFILE_METADATA_STALE`（**一条事实，不造第二份真相**）。**唯一派生索引**是 `memory.db` 的 `profile_registry`（`memory.db::profile_registry`），**唯一写手**是 `profile registry rebuild --apply`（缺省 `--dry-run` 只打印 `insert / update / delete / capability_purge` 计划，不写）；`profile create` / `set` 只写 L3 原始文件，**不同步索引**。`$SHEPHERD_HOME/registry.db` 与 `$SHEPHERD_HOME/data/registry.db` 两份同名副本已退役（归档后删除）；口径与迁移见 [profile registry](profile-registry.md)。

**校验面：`shepherd profile validate [id] [--all] [--strict]`**

三条判据，缺一条就会出现「校了等于没校」：

1. **枚举源 = 文件**。`profiles/<id>/profile.yaml` 存在 ⇒ 这是身份 ⇒ 逐个校验；`--all` 与省略 id 同义（`--all` 保留为显式写法）。**registry 不是枚举源**：它是派生索引，与文件长期不同步 —— 以登记为枚举源时，`--all` 只会看到那条有登记无配置的 orphan，真 profile 一个都校不到（曾实测：`--all` 只输出 `✗ chuyang: FILE_MISSING` 一行，7 个真 profile 全部漏检）。`--status` 已删除：登记状态没有真源（有 `profile.yaml` 即在用，见 [profile registry](profile-registry.md) §4.5），当不了枚举依据。
2. **两段输出、互不牵连**。上面是配置校验结论（一 profile 一行 `✓` / `⚠`（仅 warning）/ `✗`，问题逐条缩进）；下面是独立的 **registry 卫生** 段：`orphans`（索引有、配置无） / `unmanaged`（配置有、索引无） / `drifted`（两边都有但内容列不全等）。
3. **退出码只看配置面**：全部真 profile 通过 ⇒ `0`；任一真 profile 有 `error` ⇒ `2`；**只有 orphans / unmanaged / drifted ⇒ `0` + warning + 指路 `profile registry rebuild --dry-run`**。理由是登记落后不是「这份配置错」—— 把它并进结论会让真实实例上 `--all` 恒红，人就会开始忽略红灯，那才是真正失去检查能力。`--strict` 亦然：它只收紧**配置面**（warning 按失败计，同 `-Werror` 约定），不给卫生段另发明一个失败档 —— 一门 `--strict` 两处两种含义，等于没有含义。

实现落在 `profile_cli/validate.py`（`profile.py` 只做子命令注册与分发）：`validate_profile()` 逐份收集（**不首错即停** —— 一份坏配置不该让其余 profile 失去被校的机会），`registry_hygiene()` 只读比对（`mode=ro`，不建库、不补表、不写行）。

**环境变量引用可见**：`model.api_key_env` 非空、但该变量在当前环境未设置或值为空 ⇒ `API_KEY_ENV_UNSET` warning（普通模式不阻断，文案点名缺的是哪个环境变量；`--strict` 下按配置面 warning 升级为失败）。`environ` 与端点判据共用同一注入入口，用例不依赖 shell 环境。

**事实表的生成**：`python3 scripts/gen-config-table.py` 写 `docs/design/configuration-facts.md`（[表](configuration-facts.md)）；`--check` 在 CI 里比对，表与代码不同步即红。表是构建产物，不手改。

### 2.2 改动生效语义

「改配置要不要重启」不能用一句「请重启」搪塞 —— 同一个 profile 至少有三个进程（网关、Web、执行体），同一个键在不同进程里可能是不同时机读的。缺失这张矩阵的后果是：`set` 打印的重启提示**永远不准**，而人只能靠试。

**四态**（三态不够，必须能表达「改了没用」）：

| 态 | 含义 | 判据 |
|---|---|---|
| `startup` | 进程启动读一次，必须重启 | 模块导入期读进变量 |
| `live` | 每次调用现读 | 经 `load_config_value` / `load_feature_flag`（loader 无缓存 ⇒ 写文件即生效） |
| `process` | 只对某个进程生效 | `processes: [gateway]` 之类的显式声明 |
| `never` | 死键，改了不生效 | `DEAD_CONFIG` 基线成员 |

`live` **由读取形态保证**，不靠人手声明：走两个读入口的键天然是 `live`。因此结论是「新增读取一律走入口」——它同时买到 schema 登记、类型校验与正确的生效语义。

**进程矩阵**（事实表的第二张，由 schema 生成）：

| 键 | gateway | web | body |
|---|---|---|---|
| `model.context_length` | startup | startup | startup |
| `context.compression.*` | startup | startup | startup |
| `gateway.feishu.tool_display.mode` | live | — | — |
| `flow.avatar.*` | live | — | live |

**`restart` 与就绪判定**：单元名由 `deploy/service_unit.py` 的单真源派生，不在 CLI 里另拼。三条硬规则：

1. **权限走四档矩阵**（与 `set` **共用** `profile_cli/operator.py` 的同一套判据，见 §2.4）：
   `human`（终端、无 `SHEPHERD_PROFILE`）与 `admin`（`role: platform-admin` 且 cgroup
   单元证明通过）可以重启任何 profile；`admin` 跨 profile 需 `--allow-other --reason`
   并写 `audit.db`（**不再要求 TTY**）；`agent`（其余已声明身份）重启自己或别人**一律
   拒绝** —— 自重启会把「正在回答的这一条消息」掐断，而调用方拿不到任何结论。
   **没有 `--allow-self`**：自重启闸已被角色闸取代（human / admin 自重启本就放行，
   agent 有这个开关也不许），留一个永远不起作用的开关只会误导。
2. **就绪不是 `active`** —— `systemctl is-active` 只说明进程活着。就绪判据是「单元 active **且** 该 profile 的就绪文件时间戳晚于重启时刻」，超时打印日志尾部。
3. **一号多 profile 时拒绝盲重启** —— 判据按**探测结果**：同一个单元若真的会被多个身份解析到（多个 profile 的候选都落到它上面），必须显式指定单元名。两个 profile 只是候选表里都含某个历史名、但各自有自己的单元 ⇒ 不算共享（issue #104）。

**单元名是「候选表 + 探测」，不是「一个规范名」**（2026-12 事故后修正）：派生函数
`resolve_unit_candidates()` 返回有序候选（`shepherd-listener` / `shepherd-<p>-gateway` /
`shepherd-<p>`），`restart` 按序去 `systemctl --user list-unit-files` **探测**，命中即用；
候选全不命中才报「单元不存在」，并把探测过的名字列进报错。为什么不能拿规范名去猜：
线上六个网关单元是历史命名 `shepherd-<p>-gateway.service`，只认规范名会让除管理员外
全部误报「单元不存在」。**也不做「命名规则兜底」**——要么 systemd 的单元表里有这个名字，
要么如实说没有。

**多个 `platform-admin` 不再共享同一个规范名**（issue #104）：`shepherd-listener.service`
是实例级常量，只在**只有一个**平台管理员时作为它的规范名（既有部署不变形）。有多个
`platform-admin` 时每个 profile 的规范名退回 `shepherd-<p>.service`，`shepherd-listener.service`
降为**历史兼容候选**排在最后（已在 listener 上运行的那位靠探测仍解析到自己；`D2` 对
它报 `legacy` 而不是 `mismatch`）。`restart` 的共享守卫按**探测结果**判定：只有真的
会被多个 profile 解析到同一个单元才要求显式 `--unit`。

**验收口径（写面 / 部署面改动的硬要求）**：改了 `deploy/service_unit.py`、
`profile_cli/restart.py`、`scripts/install.sh` 的服务相关段落，验收**必须**在
**至少一个非 admin profile** 上跑通 `shepherd profile restart <id>` —— 只验
`muyangren` 会漏掉命名分叉（`platform-admin` 走 `shepherd-listener.service`，与普通
身份的派生路径根本不同；2026-12 的两次「生成器对、线上产物错」都是这么漏过去的）。
不方便真重启时，退而求其次的取证是 `service_unit audit` + `restart` 的**探测**结果
（只读，不重启），但要在结论里写清「未真重启」。

`audit` 的四种状态各有含义：`ok`（名字与解释器都对）/ `drift`（名字或解释器漂移）/ `missing`（**有就绪标记**但单元找不到 —— 曾启动过，被删或改名）/ `not_deployed`（无单元也无就绪标记 —— 模板 profile 或还没上线，不算缺口）。`missing` 与 `not_deployed` 必须分开：合并成一个状态，要么让模板 profile 永远挂红灯，要么让真正的单元丢失永远看不见。

**实现位置**（本节判据的唯一落点）：

- `profile_cli/restart.py` —— 单元名走 `resolve_unit_candidates()` + `list-unit-files` 探测；就绪 = `is-active` **且** `gateway.ready.json` 的 `updated_at > 重启时刻` **且** `ready: true`。第三条判据是必要的补强：网关在 **pending 阶段**也会重写标记（`updated_at` 一样变新），只比时间戳会把「启动中」判成「已就绪」。
- 退出码：`0` 就绪 / `2` 配置错（profile 不存在、候选单元全 `not-found`、权限拒绝 —— **不重试**）/ `4` 起不来（已发重启但超时未就绪，附 journal 末 20 行）。

**不做 SIGHUP 热重载**：多进程 × 多层，收益低、面太大；`live` 已经覆盖真正需要热改的那批键。

### 2.3 模型窗口与上下文预算

**窗口不是「默认值」，是「模型属性」。** 把某个模型族的窗口写成全局默认，等于用一只智能体的窗口套所有智能体 —— 换模型就错，而且错得没有声音。所以：

- `model.context_length` 默认 **`None`**（未声明 = 交给解析器）；
- 解析顺序：**显式声明 → `model_catalog.context_window` → 内置族表（最长键匹配）→ `256_000` + 一次性告警**；
- 最小窗口 `64_000`（低于 ⇒ error）；声明值高于已知窗口 ⇒ `CONTEXT_EXCEEDS_WINDOW` error（请求必被拒或静默截断，晚失败比早失败贵）；
- 未知模型不**阻断**：`validate` 报一条 warning（`CONTEXT_WINDOW_UNKNOWN`），运行时按 `model+provider` 只告警**一次**；`context_length_verified: true` 把该提示降为 info 并注明「人工声明」——压得掉告警，但必须留痕。

`model_catalog.ModelEntry` 因此带三个字段：`context_window` / `source` / `verified_at`。数据维护沿用既有惯例：条目上方写**出处与核验日期**，加载期只校结构、不做硬校验（硬报错会卡住「来补名单的人」，名单只会更补不全）。

**压缩的五个键**统一在 `context.compression.*`（其中 `target_ratio` 已退役，见下）：

| 键 | 默认 | 语义 |
|---|---|---|
| `enabled` | `true` | 关闭 = 完全不压缩（上下文溢出风险由部署侧承担） |
| `threshold` | `0.70` | 声明阈值；**有效阈值**见下 |
| `target_ratio` | `0.20` | **已退役（无任何效果，ignored）**：已从读取链拆除（#616），保留条目只为存量配置不变未知键；请删除本键 |
| `protect_last_n` | `20` | 至少保留的近期人类消息 + AI 文本结论条数（工具消息不计入；按整轮对齐；另受尾部 token 预算封顶：窗口 2.5%，10K..25K） |
| `preserve_reasoning_history` | `false` | 显式 opt-in：true ⇒ reasoning-replay 模型族跳过破坏性历史压缩（见下） |

`target_ratio` 的退役口径：`validate` 对显式声明它的配置报 `DEPRECATED_KEY`（info，不阻断）；它不再参与 `COMPRESSION_CONFLICT`，也不进入 `CompressionPolicy` / `RunContextBudget` / `ContextCompressor`（配置 `0.1` 与 `0.4` 的运行结果完全一致）。目标压缩行为实际由 head / 摘要 / `protect_last_n` / `tail_token_budget` 决定。

**有效阈值 ≠ 声明阈值**（这一条必须显式建模，否则又是一个双份真相）：

- 窗口 `≤ 512K`（`512_000`，按厂商十进制口径，**含边界**）时，有效阈值取 `max(threshold, 0.70)` —— **只能上调**。半窗空闲就压缩是纯浪费：一次压缩 = 一次摘要调用 + 缓存前缀失效。512K 按厂商标称的十进制口径 `512,000` 计（同 128K=128,000 / 200K=200,000）：`512,000` 有保底、`512,001` 起没有；`524,288`（512 KiB）属大窗口（#617）。
- 触发点 = `(context_length − max_tokens) × 有效阈值`：输出预算是从同一个窗口里扣的，不先扣就会在「声明了大输出预算」的实例上算早。
- 下限 `64_000`；下限绑定时封顶 `85%`，否则小窗口的触发点会等于整个窗口，永远压不了。

**三个数都要能查**：`threshold`（声明）/ `effective_threshold`（生效）/ `threshold_tokens`（绝对触发点）。只显示 `0.5` 而实际 0.70，就是在制造下一个「看起来对、其实不对」的配置。`profile get <id> context.compression` 与 `install.sh doctor`（`C9 模型窗口` / `C10 压缩触发点`）都从 `context/window.py` 取同一份结论，不在别处重算。

**意图冲突不猜**：`enabled: false` 与 `threshold` / `protect_last_n` **并存**（只算配置文件里真写了的键）⇒ `validate` 报 `COMPRESSION_CONFLICT`（warning），运行时**保守地保持压缩开** —— 改了不生效比改了生效更安全，等人拍。已退役的 `target_ratio` 不算调参键（不参与本判据）。

**reasoning replay 保护是显式 opt-in，压缩默认不变（#151e / #167）**：需要回放 reasoning 项的模型族（DeepSeek V4.1：`deepseek-flash` / `deepseek-v4.1*`；GPT-6.x：`gpt-6*`）在压缩时会由 `_keep_head_tail_turns` 摘掉中段并 splice 摘要 —— 这会丢 reasoning 项、破坏 DeepSeek prefix cache（issue §5）。**但压缩是默认标配，不能因为模型族就悄悄关掉**（0.2.3 / #167 修正 #165 的错误默认）：判据唯一真源在 `providers/provider_dialect.py::requires_reasoning_history_preserved(model)`（复用 `detect_model_family`，不新增正则），`compression_policy` 只在用户显式选择时跳过：

- **默认（`preserve_reasoning_history` 缺省或 `false`）** ⇒ 完全沿用 v0.2.2 逻辑：reasoning 模型族同样默认 `enabled=true`，没有 `reasoning_replay` 强制关闭（`conservative` 规则也照 v0.2.2：仅当显式 `enabled: false` 与调参键并存时保守保持开）。
- **显式 opt-in `context.compression.preserve_reasoning_history: true`** 且模型属 reasoning-replay 族、且未显式声明 `context.compression.enabled: true`、且当前原本会启用（含「显式 false + 调参键 ⇒ 保守保持开」）⇒ 关闭压缩，`reasoning_history_preserved=True` / `disabled_reason="reasoning_replay"`，`describe()` / `to_json()` / `profile get` 派生事实都带原因；网关/CLI 日志一次性（按模型去重）说明原因。`declared_paths=None` 也不影响该 opt-in 生效（flag 已明确）。
- 同时**显式** `context.compression.enabled: false` ⇒ 照旧关；这是用户自己关的，`disabled_reason` 保持 `None`（不冒充 `reasoning_replay`）。
- 用户**显式写入** `context.compression.enabled: true` ⇒ 优先于该 flag，保持 `enabled=True`（明确承担 reasoning 项丢失 / cache 失效的风险）。
- 非 reasoning 模型族设该 flag ⇒ 不适用，保持默认压缩开；`validate` 不报错。
- 调用点：`gateway/run_feishu.py`、`cli.py`、`plugins/platforms/web/runner.py`、`profile_cli/derived.py` 均传 `declared_paths=declared_config_paths(origins)`；`core/loop.py::resolve_run_context_budget` 只用窗口/输出预算（不读 `enabled`），不传 `declared_paths`。
- 与调用前预算闸（#148b）的关系：默认开启 in-loop 压缩（GitHub #333）—— 每次 `llm.chat()` 前先用同一份估算检查，超过 `threshold_tokens` 且策略允许时先压缩历史（摘要进 system 提示，messages 保留头尾整轮），再进溢出闸；只有压缩关闭、失败 / 无收益或压缩后仍超窗时，才在调用前**结构化拒绝**（`exit_reason=context_overflow` 的说明与诊断数字），而不是把超窗请求发给厂商换回 400。

**旧键降级**：`model.compress_threshold` 是只读别名（`writable_by = none`，`set` 拒绝、谁都不许写），读取只在新键**未被显式声明**时回看它；`validate` 报 `DEPRECATED_KEY` 并给出替换命令，`scripts/migrate-config-v2.py --dry-run | --apply` 按 profile 做同值搬迁（文本级最小 diff、写前备份、冲突跳过，**不动任何现有 `context_length`**）。读面（`profile get`）**必须复述同一条优先级**：只写旧键时，新键那一行报旧键的值与来源层（`deprecated_alias` 指出是谁），不报新键自己的 L0 默认值 —— 详见 §2.1 的「旧键别名与运行时同口径」。

示例（`max_tokens = 4096`，`threshold` 取缺省 `0.70`；1,000,000 那行按声明 `0.50` 演示大窗口不改写）：

| 窗口 | 有效阈值 | 触发点 |
|---|---|---|
| 1,000,000（声明 0.50） | 0.50 | 497,952 |
| 524,288 | 0.50 | 260,096 |
| 512,000（512K，含边界） | 0.70 | 355,532 |
| 256,000 | 0.70 | 176,332 |
| 131,072 | 0.70 | 88,883 |
| 65,536 | 0.70 | 52,224（85% 封顶） |

### 2.4 权限边界：护栏不是鉴权

`writable_by` 三档写在 schema 里，`set` 只做查表，不写 if-else 黑名单：

- `agent` —— 普通调参（轮次、超时、压缩阈值、显示模式、刻印参数）；
- `human` —— 能力与成本边界（模型、窗口、输出预算、工具面、安全档、部署）；
- `none` —— 所有凭据（只许写 `*_env` **引用**）、单元路径、平台端点。

**这条边界是护栏，不是鉴权。** 同一 OS 用户下，CLI 拦不住有意越权；`role` 声明与
cgroup 证明都是**同一台机器上的自证**，不是凭据学鉴权（能改写自身 cgroup 视角的进程
一样骗得过它）。它的价值是「误触被挡住、越权留痕」，并且把「谁能自改配置」从「所有羊」
收窄到「管理员与人类」。真正的安全边界在单元的环境文件权限、审批引擎与工具执行层。
把护栏写成安全模型，就是谎报安全。

**操作者身份 = profile 声称 + cgroup 证明**（2026-12 修订）

只看 `$SHEPHERD_PROFILE` 等于没有闸：任何进程 `export SHEPHERD_PROFILE=<管理员>` 就能
冒充管理员。所以 `platform-admin` 必须**同时**满足：

1. 该 profile 的 `profile.yaml` **显式**声明 `role: platform-admin`；
2. `$SHEPHERD_PROFILE` 声称的身份与 `/proc/self/cgroup` 证明的实际单元一致 ——
   取 cgroup 路径末段的单元名，它必须 ∈ `resolve_unit_candidates()` 的候选表
   （规范名与历史 `-gateway` 形态都认，见 §2.2）。

任一步失败 ⇒ **fail-closed**：按 `agent` 对待，并打印**具体原因**（读不到 cgroup /
单元不符 / role 读不到），不静默降级。容器或非 systemd 环境天然读不到 cgroup ⇒
同样 fail-closed，但报文要说清「本环境无法证明身份」—— 那是「证不出来」，不是
「身份一定错」。

**四档矩阵**（`set` 与 `restart` **完全一致**，判据只有一份：`profile_cli/operator.py`）：

| 档位 | 判据 | 改自己 / 重启自己 | 改别人 / 重启别人 |
|---|---|---|---|
| `human` | 无 `SHEPHERD_PROFILE` 且有 TTY | 放行 | 放行 |
| `admin` | `role: platform-admin` **且**单元证明通过 | 放行（外部守卫兜底） | 需 `--allow-other --reason`（**不要 TTY**）+ `audit.db` |
| `agent` | 其余已声明身份（含 `skill-admin`） | **拒绝**，提示交给管理员 | **拒绝** |
| `anonymous` | 无 TTY 且无身份 | 拒绝 | 拒绝 |

- **agent 也不能改自己**：自改 / 自重启会把「正在回答的这一回合」挟断，而且把「谁改的」
  从管理员变成被改者，留痕价值下降。报文点名一个**真实存在**的 `platform-admin`
  （`请让管理员 <id> 执行，或人类在终端操作`），没有声明管理员时如实说「平台管理员」。
- `skill-admin` **不**给跨 profile 权力 —— 它不是实例管理员。将来若要给，走**显式白名单**，
  不按 role 前缀匹配。
- 凭据类键对**任何**身份都不放开（schema 的 `none` 档）：`*_token` 只能以 `*_env`
  引用形式出现。
- **读面同样受这条边界约束**（2026-12 · 明文清零）：`profile get` / `get --json` 输出
  **值即密钥**的键（`deployment.flute.flute_token` / `deployment.feishu.app_secret` /
  `*.api_key` / `*.password` …，判据 :func:`shepherd.config_schema.is_secret_value_key`）
  时，值一律显示 `***（已脱敏；来源 <层>）`；`--json` 给 `"redacted": true` 且
  `value: null`，并且**同一份值在 `origin` / `shadowed[]` / 子树 JSON 里也一并抹掉**
  （泄漏点不止顶层：这三个地方各带一份值）。
  - **`*_env` 引用键不脱敏**：它的值是**变量名**（`DEEPSEEK_API_KEY` / `FLUTE_TOKEN`），
    不是密钥本身；抹掉它只会让排障时看不出「这台机器到底去哪个变量取 key」—— 那恰恰是
    `get` 最该回答的问题之一。所以判据要分两层：`is_credential_key()`（凭据面，含引用，
    `set` 与 `doctor C11` 用）与 `is_secret_value_key()`（值即密钥，读面脱敏用）。
  - 判据**只看键名、不看值** —— 靠「值看起来像密钥」来脱敏等于把判决权交给攻击者
    （短令牌、纯字母令牌就漏了）。
  - **键名匹配是词段级，不是子串**：路径先按 `.` 分段，段内按「整段相等 / 以 `_<词>` 结尾」
    比对，`*_env` 段剥后缀后再比。否则 `model.max_tokens`（预算数字）会被子串 `token`
    命中 ⇒ 读面把 8192 抹成 `***`、`doctor C11` 对干净实例误报明文凭据；反过来
    `flute_token` / `app_secret` / `apiKey` 这类真凭据名一个都不许漏。
- **审计**：管理员每次跨 profile 写入 / 重启都写 `self_guard_events`，行内记
  `operator` / `role` / `unit` / `target` / `keys` / `reason` / `ts`（`unit` 列为 2026-12
  新增，老库自动补列）。手改 YAML 绕过 CLI 不会被记 —— 所以「能用 CLI 就别手改」。
- **退出码**：`0` 成功 / `2` 配置或权限拒绝 / `3` 身份无法确定（含目标 profile 不存在）。

**实现位置**（`profile_cli/set.py` + `profile_cli/restart.py` + `profile_cli/operator.py`
+ `profile_cli/yaml_edit.py`）：

- **身份解析**：`operator.resolve_operator()` 是唯一解析点（`tty` / `cgroup` / `environ`
  可注入，便于测试），`operator.judge()` 是唯一矩阵判定点。两个命令都只消费结论，
  不允许各写一套。
- **目标身份**：`--profile` 缺省取 `$SHEPHERD_PROFILE`，两者都没有 ⇒ 拒绝。
- **未知键分三类报文**（不能一律说「未知键」）：凭据模式命中（键名按**词段**命中 `token` / `secret` / `api_key` 等，即整段相等或以 `_<词>` 结尾 —— `model.max_tokens` 这类预算数字不算；值形态像明文凭据）⇒ 提示改写成 `<key>_env` 并把值放进 `profile.env`（600）；豁免命名空间命中 ⇒ 「动态 / 平台所有，不支持 set，请直接编辑 profile.yaml」；其余 ⇒ 「未知键」+ 最近似候选。**凭据判据优先于豁免判据**（`deployment.flute.flute_token` 应被说成凭据，而不是「命名空间不支持」）。
- **最小 diff**：`yaml_edit.py` 用 `yaml.compose()` 的 `start_mark`/`end_mark` 做文本区间替换，注释与键序逐字不变；键不存在 ⇒ 按父块缩进插入；父块不存在 ⇒ 文件末尾追加新块。anchor / alias / 多文档 / 多行标量 / 重复键 / 覆盖对象 ⇒ **拒绝**（不猜）。写完全文回读比对，结构不符即不落盘。
- **写前校验**：`_deep_merge` 到合并视图跑 `validate_config`，**error ⇒ 不写**（含备份）；warning 打印放行。落盘走「`flock(profile.yaml.lock)` → 同目录 tmp → `fsync` → `os.replace`」，备份 `profile.yaml.bak.<ts>` 保留最近 10 份。
- **不同步 registry**：登记是派生索引。改 `model.default` 后 `registry.model` 会过期，`profile show` 标 `PROFILE_METADATA_STALE` —— 这是唯一真源应有的样子。

### 2.5 L4 环境变量覆盖的语法与失败语义

L4 是**部署期的显式意图声明**（临时调试、容器编排），因此它对错名字**不宽容**：静默丢弃正是「配了看起来生效、实际没生效」那类事故的根因。

**两种写法**：

- 新写法：`__` 分隔路径段 —— `SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH` → `model.context_length`；
- 旧写法：`path.replace(".", "_").upper()` 生成的**精确别名** —— `SHEPHERD_OVERRIDE_MODEL_CONTEXT_LENGTH` 仍可用。旧写法**不做 split**：正是「按 `_` 切分」把 `MODEL_CONTEXT_LENGTH` 切成 `model.context.length` 后静默丢弃。

**失败语义**（一律 `error`，即启动失败）：

- `ENV_OVERRIDE_UNMATCHED` —— 名字在 `CONFIG_SCHEMA` 里找不到对应路径；同时打印最近似的 3 个候选名。
- `AMBIGUOUS_ENV_ALIAS` —— 两个路径映射到同一旧名（如 `a.b_c` 与 `a_b.c`）：这些键**只接受** `__` 写法。表层面的碰撞由 `validate` 无条件报出，不必等「恰好设了那个变量的人」才撞上。
- `ENV_OVERRIDE_TYPE_INVALID` —— coerce 之后类型不符（`enabled=yes` 不许存成字符串 `"yes"`；list 键无法用环境变量表达）。
- `ENV_OVERRIDE_PATH_INVALID` —— 父级不是对象 / 末段当前是 dict、list。**「末段不存在就新建」已删除**：它让拼错的变量名变成一条永远没人读的死键；唯一例外是 schema 标了 `optional` 的键（内置默认里本来没有）。

空值（`FOO=`）视为**未设置**。取值域（`enum` / `min` / `max`）不在 L4 判定 —— 那是 `set` 与 `validate` 的职责；L4 只回答「名字与类型对不对」，避免把合法但偏门的存量取值误杀。

**覆盖范围 = `CONFIG_SCHEMA` 声明的键**：豁免命名空间里没有登记的那些路径（`profile.*`、`deployment.<platform>.*`、`custom.*`、`x-*`）不参与 L4 —— 它们由 Profile / 平台自管，改它们请改文件，而不是把环境变量当成第二套配置面。内置 provider 条目已登记，因此 `SHEPHERD_OVERRIDE_PROVIDERS__DEEPSEEK__BASE_URL` 可用。

**来源记录**：`load_profile_config_with_origin()` 返回 `(merged, origins)`，`origins[dotted] = [(layer, label, value), ...]`，**低层在前**（最后一组即生效来源，之前的都是被覆盖的）。`load_profile_config()` 是它的薄封装，签名与行为不变。`_apply_env_overrides()` 与 `_set_nested_scalar()` 是同一套判据的实现入口。

**上线前置条件**：硬失败要求先全机排查存量 `SHEPHERD_OVERRIDE_*`（各 profile 的单元 `Environment=` / `EnvironmentFile` / `profile.env` / `shared.env`）—— 一条拼错的旧变量会让网关起不来。实现落地时本机排查结果为 0 处使用。

---

## 三、路径解析

路径**集中在一个模块里解析**，调用方禁止自己拼路径：

| 环境变量 | 含义 |
|---|---|
| `SHEPHERD_FLOW_HOME` | 框架根目录（默认由代码位置推导，即仓库根） |
| `SHEPHERD_HOME` | 运行时数据目录（默认 `~/.shepherd`） |
| `SHEPHERD_DB_PATH` | 记忆库路径 |
| `SHEPHERD_RUNTIME_DB_PATH` | 运行时库路径 |
| `SHEPHERD_FLOW_DB_PATH` | 流程库路径 |
| `SHEPHERD_WORKSPACE` | 默认工作区根（**空值 = 未设置**，按 `workspace.mode` 推导：`team`=团队根 / `solo`=`$SHEPHERD_HOME/workspaces/<profile>`，见 §3.1） |
| `SHEPHERD_PROJECTS_DIR` | 项目家根（默认 `$SHEPHERD_HOME/projects`；**只挪项目树、不搬 profile**） |
| `SHEPHERD_TERMINAL_TIMEOUT` | `terminal` 前台时间预算（默认 **180s**，对齐 Hermes） |
| `SHEPHERD_TERMINAL_MAX_TIMEOUT` | `terminal` 前台上限（默认 **600s**；超上限**直接拒绝**，请改后台跑） |
| `SHEPHERD_PROC_MAX_CONCURRENT` | 并发后台进程数上限（默认 **8**；防泄漏，超限拒绝并列出在跑的句柄） |
| `SHEPHERD_PROC_OUTPUT_LIMIT` | 单个后台任务**返回给调用方**的输出上限（默认 **32768** 字节；超出**截断保尾**） |
| `SHEPHERD_PROC_HANDLE_TTL` | 后台任务句柄存活 TTL（默认 **86400s**；只回收**已结束**的句柄，**不跨进程重启**） |
| `SHEPHERD_PROC_WAIT_MAX` | `process(action="wait")` 单次等待上限（默认 **600s**；与前台上限同量级） |
| `SHEPHERD_PROC_HIT_COOLDOWN` | 关键字命中通知的冷却（默认 **15s**；同一「任务 × 关键字」窗口内只报一次） |
| `SHEPHERD_PROC_HIT_DEGRADE_AFTER` | 命中累计到几次**降级为仅在结束时通知**（默认 **3**；通告只发一次） |
| `SHEPHERD_PROC_WATCH_MAX` | 单任务可登记的关键字条数上限（默认 **5**；超限**拒绝**并给出上限） |
| `SHEPHERD_TOOL_GROUP_EDIT_INTERVAL` | 工具进度消息的编辑间隔（默认 **3.0s**） |
| `SHEPHERD_TOOL_GROUP_FLUSH_LINES` | 工具进度"攒够几行立刻刷"（默认 **5 行**） |

工具边界（时间预算 / 输出上限 / 后台进程边界）的登记与规则见
[工具系统](tool-system.md) §5.1、§5.2；数字的**唯一真相**在 `src/shepherd/tools/tool_limits.py`。

三个库的默认值都从 `SHEPHERD_HOME` 推导（`$SHEPHERD_HOME/data/` 下的
记忆库 / 运行时库 / 流程库）。改一处 `SHEPHERD_HOME`，这三个库就应当**整组跟着搬**。

内核工具钩子同理：注册表 `$SHEPHERD_HOME/hooks/registry.yaml` 与可执行脚本
`$SHEPHERD_HOME/hooks/bin/` 都由 `paths.get_hooks_dir()` 解析，随 `SHEPHERD_HOME`
整组搬迁；Profile 侧只写 `hooks.enabled` + hook id + matcher，不写命令。详见
[运行时事件钩子](agent-hooks.md)。

**团队规范 `AGENTS.md` 的三个固定路径**同样全部由本模块出口解析（改 `SHEPHERD_HOME`
就整组跟着走，不在调用方拼路径）：

- `paths.get_instance_agents_path()` → `$SHEPHERD_HOME/AGENTS.md` —— 实例级，本实例所有智能体都遵守
- `paths.get_profile_agents_path(<profile_id>)` → `$SHEPHERD_HOME/profiles/<id>/AGENTS.md` —— 该智能体专属
- `paths.get_project_agents_path(<project_id>)` → `$SHEPHERD_HOME/projects/<id>/AGENTS.md` —— 该项目专属

三个函数都**只是路径**：解析函数不建目录、不建文件。另外两个发现域（**仓库根**与**嵌套目录**）
**不经本模块**：它们的根来自 `flow.projects.list_paths(<project_id>)`（`project_paths` 表，
primary 在前），在运行时现扫（深度 ≤3 层、跳过隐藏 / 噪音目录）—— 工程路径的真源是
flow.db，不是实例数据目录。加载顺序、优先级、更新语义与大小上限见
[团队规范 AGENTS.md](agents-md.md)。

**项目家（`projects/<id>/`）** 的元数据清单同样只经本模块出土：

- `flow.projects.get_project_home(<project_id>)` → `$SHEPHERD_HOME/projects/<id>`（只给路径，不建）
- `flow.projects.get_project_manifest_path(<project_id>)` → `$SHEPHERD_HOME/projects/<id>/project.yaml`

`project.yaml` 是 **DB 事实的生成物**：只在「首次使用」（第一次挂工程路径或第一次建
issue）时落盘，内容不一致才原子重写；落盘失败只记 warning、不回滚业务。它不反向
回流数据库，也不负责建 `knowledge/`。详见 [项目家](project-home.md)。

> ⚠️ **半迁移是静默的**：只要有**一个**库仍自己拼 `~/.shepherd/...`，改 `SHEPHERD_HOME`
> 之后进程照跑、数据却分了家 —— 没有任何一处会报错，只是"数据看起来不见了"。
> 所以新增任何落盘路径都必须经过本模块的出口，**不得在调用方拼路径**。

**`profile` 命令面曾经是第二个源**（已修）：`profile_cli/filesystem.py`（现 `src/shepherd/profile_files.py`）自己写死
`os.path.expanduser("~/.shepherd")`，而每个子命令的 `--base-dir` 缺省又是**字面量**
`"~/.shepherd"` —— 后者更隐蔽：它让命令行**永远**传一个非空 `base_dir`，把「缺省 =
`$SHEPHERD_HOME`」的分支整个旁路掉。于是同一进程里 `paths.get_shepherd_home()` 说
`$SHEPHERD_HOME`、`profile_cli` 说 `$HOME/.shepherd`：容器 / 测试隔离 / 继承不同
`HOME` 的子进程里，`get` 报的是**另一个实例**的数（`set` 更贵 —— 它写另一个实例的
`profile.yaml`）。

现在的口径：**`--base-dir` 缺省 `None`**（解析权归
`filesystem.resolve_home()`，缺省出口 = `paths.get_shepherd_home()`），
`profiles_root()` 缺省出口 = `paths.get_profiles_dir()`（`SHEPHERD_PROFILES_DIR` 也一并
跟着走）。显式 `--base-dir` 仍然优先 —— 测试与工具靠它隔离。
判据见 `tests/test_profile_paths_single_source.py`：两处根逐字相等 + 命令行缺省必须
是 `None` + 「不同 `HOME` + `SHEPHERD_HOME=<真实例>」时 `get` 读到真实例。

**测试会话必须把家目录摘走**（与上面同源）：框架里仍有模块把默认值写成
`expanduser("~/.shepherd/…")`（不走本出口），而且 `run_feishu` 在 **import 期**就构造
`ApprovalEngine()` 并连接该库 ⇒ 只钉 `SHEPHERD_*` 环境变量**挡不住**。
因此 `tests/conftest.py` 在 **import 期**（任何测试模块被导入之前）做三件事：

1. `HOME` → 临时目录（让所有 `~` 展开的默认值落到临时）
2. `SHEPHERD_HOME` → **反向钉住真身**（profiles / skills 仍要读真实配置，改掉会全线导入失败）
3. 四个 DB 出口（memory / runtime / flow / audit）→ 临时目录

**判据**：跑完全量测试，**开发者家目录的 `.shepherd` 一个字节都不该变** ——
包括不该多出 `-wal` / `-shm` 边车。换个 HOME 跑（CI、别的 coding 工具、另一个 profile）
结果必须一致，否则就是又有一处路径没走出口。

两条原则：

1. **默认值 = 现有部署路径**——不设环境变量时行为完全不变（零迁移成本）。
   ⚠️ 唯一例外是工作区**布局模式**（`workspace.mode`，默认 `team`）：显式配了
   `SHEPHERD_WORKSPACE` 的部署不受影响，未配的落到团队根 —— 见 §3.1
2. **路径只能从这里解析**——调用方不允许拼接硬编码路径

**为什么要集中**：路径是最容易散落各处、又最难排查的配置。集中在单一模块后，"这台机器上数据在哪"永远只有一个答案，也为容器化/多实例部署留下一致的入口。

### 3.1 工作区布局：单团队 vs 单人（`workspace.mode`）

工作区**根**由三档解析（`paths.get_workspace_path()`，顺序不可颠倒）：

1. `SHEPHERD_WORKSPACE` **非空** ⇒ 原样返回（部署 / 测试覆盖；空串 / 纯空白 = 未设置）
2. `workspace.mode=team`（默认）⇒ `$SHEPHERD_HOME/workspaces/team`
3. `workspace.mode=solo` ⇒ `$SHEPHERD_HOME/workspaces/<profile>`
   （profile 解析：传入 > `SHEPHERD_PROFILE` > `default`，与历史行为一致）

| 模式 | 语义 | 工作区根 |
|---|---|---|
| `team`（默认） | 单团队：团队内所有智能体共用同一个工作区 | `$SHEPHERD_HOME/workspaces/team` |
| `solo` | 单人安装：每个 Profile 各自一处 | `$SHEPHERD_HOME/workspaces/<profile>` |

- **团队知识库**在 `…/workspaces/team/knowledge`；`paths.get_team_workspace_path()`
  与模式解耦 —— `solo` 下同样能拿到团队根（知识库布局不随工作区模式变）。
- **单团队 = 固定一个团队**：不做自定义团队名、`team_id`、多团队注册表。
- **解析不落盘**：`paths.get_workspace_path()` 不建目录 ⇒ 团队模式不会凭空产生
  `workspaces/<profile>` 这种按实例分家的持久目录（工具侧锚点走同一个出口）。
- **配置口径**：`workspace.mode` 是**实例级**键（`shared.yaml` / `defaults.yaml` 覆盖，
  `writable_by: human`，`reload: startup` —— 网关在 import 期解析一次，改了要重启网关）；
  默认值只在 `config_loader.DEFAULT_CONFIG`（单一真源）。
- **非法值报错不静默回退**：拼错的模式若被默默当成 `team`，实际生效的是**另一套目录布局**。
- **项目不动**：项目工作区与项目知识库（`projects/<id>/knowledge`，独立 git/vault）逻辑不变，
  与团队根、Profile 都无关；项目自身的 `workspace_mode`（`integrated` / `none`）是**另一个轴**
  （见 `docs/design/glossary.md`「项目与工作区」）。
- **兼容性**：显式配了 `SHEPHERD_WORKSPACE` 的既有部署行为**逐字不变**；未配且未设模式的
  部署一律落到团队根 —— 这是本次唯一的**行为变化**。要保留旧的按 profile 布局，
  单人安装显式写 `workspace.mode: solo`（或直接给 `SHEPHERD_WORKSPACE`）。
- 判据：`tests/test_paths_resolution.py`（默认 team / 显式 solo / env 覆盖 / 空串回落 /
  profile fallback / 非法值报错 / 不建目录）+ `tests/test_workspace_fallback.py`
  （空值语义在两种模式下的工具锚点）。

#### 工作区内的三类落点（`knowledge` / `scratch` / `handoff`）

根之下按**生命周期**分区，落点由调用方显式声明（不猜文件名）：

| 落点 | 内容 | 生命周期 |
|---|---|---|
| `knowledge/inbox/` | 持久文档（设计 / 决策 / 复盘）：智能体只写收件箱 | 永不自动清理 |
| `scratch/<owner>/` | 日志 / 下载 / 生成图片 / 一次性脚本 / 临时导出 | `workspace.scratch_ttl_hours`（默认 24h）⇒ 隔离区 |
| `handoff/<owner>/` | 交给下一个智能体 / 阶段的中间产物 | `workspace.handoff_ttl_days`（默认 7d）⇒ 隔离区 |

四个实例级键（默认值只在 `config_loader.DEFAULT_CONFIG`）：

| 键 | 默认 | 语义 |
|---|---|---|
| `workspace.scratch_ttl_hours` | `24` | scratch 过期小时数 |
| `workspace.handoff_ttl_days` | `7` | handoff 过期天数 |
| `workspace.quarantine_ttl_days` | `7` | 隔离区存活天数（进隔离后满这个天数才删） |
| `workspace.scratch_gate` | `true` | 完成闸门：scratch 未处置干净则拒绝完成（`story_flow complete` / 看板完成） |

- **过期不直删**：先移到 `scratch/quarantine/<YYYYMMDD>/<owner>/` 并输出清单，隔离再过期才删；
  `knowledge/` 永不自动清理。
- **移动语义**：`knowledge promote` 是移动（源文件消失）；同内容重复只留知识库一份。
- **闸门只装在智能体侧**：接口层完成（`POST …/transitions/resolve`）不读工作区 —— 远程调用方
  没有 scratch。工作区一侧用 `shepherd workspace scratch check` 单独看。
- 设计全文：[workspace-scratch-lifecycle.md](workspace-scratch-lifecycle.md)
- 判据：`tests/test_workspace_lifecycle.py`（落点 / 移动 / TTL / 重复 / 账本）+
  `tests/test_workspace_gate_wiring.py`（完成闸门接入点 + CLI 退出码）
  （空值语义在两种模式下的工具锚点）。

---

## 四、配置校验

校验器**手写规则、零外部依赖**，覆盖十类问题：必填字段、格式、一致性、条件必填、
模型窗口与压缩语义、模型端点、安全警告、环境变量覆盖、未知键、死键。

**三个关键设计**：

- **全量收集，一次性展示**——不是遇到第一个错误就退出。配置错误常常是成簇出现的，一次报全才能一次改完
- **分级**——`error` 阻止启动，`warning` 提示但不阻断（例如安全相关的可疑配置）
- **键的有效性单独两档**——上面八类都在判「写坏了没有」，未知键判「这个键存不存在」
  （配置里有、schema 没有），死键判**反方向**（schema 有、代码没读）。两档互补不重叠

每条错误带三项信息：字段路径、错误码、人类可读描述——便于脚本化处理与人眼定位。

### 未知键扫描

「`validate` 通过」只能证明没写坏，不能证明键有效：`model.context_lenght: 524288`
拼错一个字母，以前会一路绿灯 —— 它**既不生效也不报错**，是最贵的失败形态
（以为调了参，其实调的是一个没人读的名字）。

判据全部**复用既有真源**，不另造一套：

- 「schema 认得吗」⇒ `CONFIG_SCHEMA`（键元数据表，唯一真源）
- 「属不属于豁免命名空间」⇒ `is_exempt`（`profile.*` / `providers.*` /
  `deployment.<platform>.*` / `custom.*` / `x-*` / `mcp.servers.*` 由 Profile 与平台自管，schema
  没有它们不是错）
- 「代码里有人读它吗」⇒ `config_consumers.scan_consumers()`（与 `profile get` 的
  `refs` 同一份扫描结果，不重复造扫描器）
- 「像哪个已知键」⇒ `difflib` 近似匹配：先比同父兄弟（阈值 0.80），再退到同深度
  全表（阈值 0.86，跨父节点还像必须更像才算，否则 `mode` 会被建议成 `model`）

扫描范围是**整份合并视图的叶子 ∪ `declared_keys`**。为什么不是只看 `declared_keys`：
`origins` 记叶子时故意跳过值为 `null` 的覆盖层条目（yaml 里的 `null` 不生效、合并时
保留基值），于是 `context_lenght: null` 这种「写了但没生效」的拼错键在 `origins` 里
根本没有记录 —— 只信它就会漏掉最典型的空值键盘。合并视图里它仍在（基值没有这个键 ⇒
原样保留）。随后之所以敢用合并视图，是因为 `DEFAULT_CONFIG` 的每个叶子都必须有 spec
（`tests/test_config_schema.py` 守着），所以 schema 不认识的叶子只可能来自文件。

三条判定（级别与文案都随「谁认不认它」走）：

1. **疑似拼写错误** ⇒ `SUSPECTED_TYPO_KEY`，文案给出建议键名
2. **有精确读取点的未知键** ⇒ `UNKNOWN_KEY`，文案改成「它是有效键（改了会生效），
   只是没登记进 schema；请补登记，别当拼写错误删掉」—— 给一个被代码读着的键改名才是出事
3. **其余未知键** ⇒ `UNKNOWN_KEY`；所属块被变量键整体读取时只提示「静态扫描看不见」，
   不据此判死

**为什么先只开 warning**：存量实例里还有 schema 未登记的键（`mode`、
`model.providers.<id>.base_url`、守卫阈值块
`runtime.tool_loop_guardrails.*` 等）。一上来就 error，`profile validate` 会一片红，
`profile set` 的写前校验还会因此拒绝写入存量配置。因此上线顺序是**先 warning 档、
baseline 清完再升 error 档**：升级只需把 `config_validator.TYPO_SEVERITY` 改成
`"error"`，判据与文案都不用动。

### 死键扫描

未知键管「配置里有、schema 没有」，死键管**反方向**：schema 认这个键，本仓代码里却
一个读取点都没有。少这一档，一份 `capabilities.toolsets: [file, terminal]` 会一路绿灯，
而运行时根本不看这个键（工具面由 `capabilities.allowed_tools` 决定）—— 人以为调窄了
工具范围，什么也没变，也没有任何信号。它和拼错键是**同一种失败**：以为调了参，
其实调的是一个没人读的名字。

**判据只有一处实现**：`config_consumers.is_dead()`（有读取点 / 块被变量键整体读取 /
豁免命名空间 ⇒ 都不判死）。`profile get` 的 `dead` 字段、`profile get --all` 的
「死键」段、以及本档 `DEAD_CONFIG` 全调这一个函数 —— 一处判据、多处上屏，结论不可能
互相打脸。三条纪律：

1. **不在 schema 里手写 `dead: true`**：那是同一个事实的第二份来源，且必然先于代码
   腐坏（ADR 已否决这一形态）。`reload="never"` 也不当判据 —— 它是作者**声明**，
   读取点才是**事实**；两者打架时按事实报。
2. **只看「人写了」的键**（`declared_keys`，即任意非 L0 层的声明）：`DEFAULT_CONFIG`
   里那批死键没有消费者、合并视图里人人都有 —— 照合并视图报，每份 Profile 都会多出
   十来条与它无关的警告，红灯一多就没人看了（与「registry 卫生不计入退出码」同一条
   理由）。真正值得喊的是「**你**写了这个键，它不生效」。`declared_keys is None`
   （例如 `set` 的写前校验只给一份 candidate）⇒ 分不清「人写了」与「L0 默认」⇒ 不判。
3. **级别 `warning`**：存量 Profile 的 `profile.yaml` 由早期 `create` 把默认树整份
   dump 而成，因此几乎每份都带着若干零消费者键（一次 `validate --all` 实测 72 条）。
   它们是**可执行的清理项**（删掉即可），不是「这份配置写坏了」；需要当失败卡住时走
   `--strict`（warning 按失败计，见 §2.1 退出码约定）。

判据与文案的回归闸门：`tests/test_config_dead_keys.py`（四个确认死键各一条 /
`context.compression.*` 不误报 / 与 `is_dead` 逐键一致 / 无 `declared_keys` 不判 /
未知键与死键两档不重叠）。

---

## 五、命名预设（Profile）

预设是一组**命名的配置包**，把常见组合固定下来：

- 模型 + 供应商
- 可选的运行时覆盖：最大轮次、启用哪些工具、启用哪些技能

供应商可以**按名引用**（配置里有供应商段时），也可以**直接给基址与接口风格**（向后兼容）。

**为什么要有预设**：同一个框架按不同用途部署时（不同模型、不同工具面、不同轮次预算），差异是成组的而不是单点的。预设让"切换形态"变成换一个名字，而不是改一堆散落的键。

---

## 六、开源约束：内置默认必须可公开

L0 的默认配置**随仓库分发**，因此有一条硬约束：

> 默认配置里不得出现任何特定部署的信息。

具体三条：

1. **路径用语义变量**（`SHEPHERD_HOME` / `SHEPHERD_WORKSPACE`），不硬编码主机绝对路径
2. **不出现实例名**（任何具体实例/智能体的名字）
3. **工作区路径不设内置默认**——必须由共享配置或实例配置显式提供，或经环境变量解析

**为什么第 3 条格外重要**：给工作区设一个"看起来合理"的默认路径，等于把一个特定部署的假设写进了框架。默认值一旦带地址，所有部署都会继承那个假设。

---

## 七、实例供给：创建与启动的标准化

配置是"合并出来的"，但**实例怎么被创建出来、怎么作为服务常驻**，长期停留在手工层：复制服务定义、手填凭据、逐个改路径。手工层的代价不是麻烦，而是**漂移**——同一份机制在不同机器上长出不同形态，且漂移只在出事时才被发现。

供给要回答三个问题：

1. **实例从哪来**（创建）——一条命令产出实例所需的全部材料
2. **实例怎么常驻**（启动）——服务定义由代码生成，不由人维护文件
3. **错了怎么知道**（校验）——缺失与漂移必须**显式暴露**，不得静默降级

### 7.1 创建：一条命令产出全套材料

| 材料 | 说明 |
|---|---|
| 实例配置 | `profile.yaml`（§五） |
| 凭据引用 | 实例级环境文件，只写**键名**；值由部署侧注入，不进仓库 |
| 人格与技能 | 人格文件模板（注入实例名）+ 技能目录 |
| 平台登记 | 接入外部协作服务时按需在**运行期**登记（见 7.3） |
| 服务定义 | 由生成器产出并安装（见 7.2） |

**判据：新增实例不得要求人编辑任何框架文件。** 需要调整的不是实例，而是生成器的参数。

**模型 provider 与 API Key 引用可选**：`shepherd profile create` 支持 `--provider <name>`（写入 `model.provider`，名字必须存在于合并后的 `providers` 注册表，否则明确报错且不落盘）与 `--api-key-env <ENV_NAME>`（写入 `model.api_key_env`；缺省按所选 provider 注册表的 `api_key_env` 推导：`deepseek → SHEPHERD_API_KEY`、`doubao → DOUBAO_API_KEY`）。两个参数都不传时保持既有默认（`deepseek` / `SHEPHERD_API_KEY`）。

**管理员实例（`--admin` 一条命令建成）**：管理员（`platform-admin`）与普通实例不同——它承担 Agent 注册、身份管理、框架级配置。安装器在建身份时写 `profile.yaml` **顶层** `role: platform-admin`：

- **只补不覆盖**：已声明任何角色（含 `skill-admin`）一个字不动——防一次误跑的 `--admin` 把技能管理员悄悄降级成平台管理员
- **不带 `--admin` 时永不触碰 `role`**（普通安装不会改任何身份的角色）
- `--admin` 与 `--skip-profile` 互斥（不建身份就无处声明角色）⇒ 用法错误，退出码 2
- 单元名随之派生（见 7.2）——管理员**一眼可辨**

**默认身份（`--admin` 自带；不立第三态）**：框架自带一个**默认管理员智能体身份** —— profile id `muyangren`、可读名 `牧羊人`（单一真源在 `src/shepherd/security/roles.py` 的 `DEFAULT_PROFILE_ID`；名字本身**不赋权**，`role:` 仍须由 `--admin` 显式声明）。安装器的身份默认值据此收敛：

- `--admin` 且未给 `--profile` / `--name` ⇒ `muyangren` / `牧羊人`（框架默认身份）
- 不带 `--admin` 又未给 `--profile` ⇒ **用法错误、退出码 2** —— 框架默认身份属管理员，普通实例的身份是**这台部署特有**的，必须显式声明；安装器**不为非管理员实例内置任何默认身份**（旧默认值 `default` 与框架默认身份不一致，属凭空多出的第三态，已消除）
- 显式给出的 `--profile` / `--name` **一律尊重**，上述默认值绝不覆盖它们
- 一致性不靠人肉同步：bash 侧默认值与 `DEFAULT_PROFILE_ID` 由行为断言钉死（`tests/test_install_identity.py`）—— 将来 Python 改默认值，用例跟着炸

**人格骨架（只给显式声明的普通身份）**：安装器只为操作者显式声明的普通 profile 生成规范大写 `SOUL.md` 占位骨架（文本按安装语言中英切换）；**框架默认管理员（`muyangren` / 牧羊人）不生成** —— 它的人格由框架自己给，安装器不替它留占位。已有 `SOUL.md` 或历史小写 `soul.md` 一律不删不改（幂等，尊重人工内容；历史小写在场时不再另生成大写文件，以免 kernel「大写优先」把人工内容顶掉）。`--dry-run` 口径不变：只印计划、不落任何文件。

**零参数范式（装完有引导）**：交付形态是「**什么参数都不带**」——取一个安装文件就跑：

```bash
curl -fsSL <分发点>/install.sh | bash      # 零参数
```

什么都不带、且**有终端** ⇒ 进**三问向导**，每题都有默认值、回车即用；向导只负责把参数问出来，
产出直接喂给**同一条九阶段流程**（等价于显式 `--admin --model … --dir …`）—— 两套入口不分叉。
三问**分两处问**（同一份产出，不是两条流程）：

- **问「安装目录」在九阶段之前** —— 它是 `repository` 阶段的输入（`INSTALL_DIR` 要在取代码前
  落定），不能跟着后移；
- **问「身份」「模型」在 `config` 之后、`profile` 之前** —— 那一刻框架才装好：候选模型要向
  **装好的解释器**（落点 venv）问才读得到，实例配置也才存在。位置晚于前五段，因此**不影响
  环境安装**；两处的用法错误最迟在**建身份之前**响亮失败 ⇒ 不产生半个 profile。

五条实现约定：

- **交互读 fd 3，绝不读 stdin**：默认 `exec 3</dev/tty`；`curl … | bash` 时 **stdin 就是脚本本身**。
  探针是**真去打开 `/dev/tty`**（判设备节点存在不够：容器里有节点但 `open` 报 `ENXIO`）。
  调用方已显式打开 fd 3（`3< answers.txt`）则只读它 —— 这就是把整条向导做成**可测试的缝**，
  测试不需要 pty；两处提问**共用**这条缝，读取顺序 = 安装目录 → 身份 → 模型。
- **无终端 ⇒ 非交互降级**：跳过向导、**不失败、不挂起**；零参数 ⇒ 按 D2 退出码 2，
  有身份但缺 `--model` ⇒ 同样**退出码 2**（下面「模型前置检查」）。两条都在**任何落盘之前**
  就地收口 —— 不先白跑完取代码 / 建 venv / 装依赖才报用法错。
- **不收集凭据值**：向导只问身份 / 模型 / 目录；API key 与平台凭据的值仍由人在目标机上注入
  （脚本只写键名）。要「连 key 一起问」属改红线口径，单独立题。
- **模型一问是两级选项菜单**：先问**提供商**（候选 = 名单里的分组），再问**该提供商下的
  模型**。每一级都收三种答法 —— **编号选** / **直接打字**（自由答案）/ **`0) 手动输入`**
  （切成自由文本输入，`0)` **永远是菜单里的一行**：名单不穷尽，新模型与私有部署都走它）；
  回车 = 该级默认项。默认项来自框架侧（`model.default` 落在候选里 > 名单该组的
  `recommended` > 无 —— 无则只给手输），并**标出来源**（框架目录推荐 / 你自己的偏好）。
  🔴 展示用的标记**不污染取值**：落进配置的始终是**纯模型名**。
- **名单只从框架侧问**：内容来自框架侧预设名单（`src/shepherd/providers/model_catalog.py`，
  按提供商分组的公开模型目录 + 实例配置声明的 `models` / `fallback` / `default`）——
  **bash 里不写死任何模型名**，也不引 `jq` / `dialog` / `fzf` 之类的解析器或 TUI（走框架的
  行协议逐行取字段）。🔴 **「调不到」≠「没有」**：框架侧读不到（解释器缺依赖 / 配置读不出 /
  协议版本不认识）⇒ 提示**带原因**后退回纯手输；框架明确说**没有**候选 ⇒ 是**另一句**说明。
  两种都不静默降级、不造假默认 —— 与业务线那条「不可测 ≠ 假 0」同源。

**名单的维护方式（名单必然腐坏 —— 所以给出补法）**：菜单内容来自框架侧**单一真源**
`src/shepherd/providers/model_catalog.py` 的内置目录（按提供商分组），实例配置只做**追加**。
**仓库文档与 `scripts/install.sh` 都不抄第二份模型名**（抄一份 = 立刻开始漂移；安装器只走框架的
行协议逐行取字段），所以「有哪些模型」这个问题在本仓只有一个答案：

- **加一条模型** = 在该提供商分组的 `models` 里加一个 `ModelEntry`（`id` 落进配置、`label` 给人看、
  `note` 一句话定位档位 / 方言 / 限制）；**加一个提供商** = 加一个 `ProviderEntry`（`id` / `label` / `hint`）。
- **只放有公开端点的公开供应商**：私有中转、只能手输的端点（如各家控制台生成的接入点 ID）**不进名单**
  —— 菜单里「手动输入」那一行永远是它们的出口，名单不穷尽不是缺陷。
- **出处与核验日期写在条目上方的注释里**（形如 `出处：…（核验：YYYY-MM-DD）`）：这是**义务，但不做
  加载期硬校验** —— 硬报错会把「来补名单的人」卡住，名单只会更补不全。加载期只校**结构**不变量：
  id 非空且不重复、每个提供商**至多一条** `recommended`（「默认是谁」不唯一 ⇒ 菜单不可复现 ⇒ 加载即报错）。
- **名单可以不全，但只补核过的**：拿不准的名字宁缺勿滥 —— 腐坏名单看起来像「官方推荐」，会被放心地
  选错，比空着更危险（同一层「不可测 ≠ 假 0」的病）。模型下线 / 改名 ⇒ **只改这一个文件**。
- 改完跑 `pytest tests/test_model_catalog.py`（结构不变量 + 默认项优先级 + 行协议）；
  新增条目仍受开源仓红线约束：**不许**出现内部实例名、内网端点、本机绝对路径。

**默认落点（`--dir`）**：`$HOME/.shepherd/shepherd-flow` —— 对齐「代码库放 `.shepherd` 下」的
目标形态（仓库位于 `SHEPHERD_HOME` 内不影响任何阶段：数据 / 日志 / profile 均按显式路径读写）。
显式给的 `--dir` 一律尊重。

**模型端点：base URL + 接口风格（两键手册）**：同一个模型可以跑在**不同端点**上（官方 /
第三方转发 / 自建推理服务），端点属**实例配置**，与 API Key 同构 —— 写进 `profile.env`
（systemd `EnvironmentFile=` 加载），安装器只留**键名**（生效空行，不写值），值由部署侧注入：

```sh
# 自定义模型端点（留空 = 用 provider 内置官方端点；填前缀，如 http://127.0.0.1:8000/v1）
SHEPHERD_BASE_URL=
# 接口风格：anthropic | openai_chat | openai_responses（留空 = 按端点自动判断）
SHEPHERD_API_STYLE=
```

> **agent 侧速查**：内置技能 `model-config-guide`（`src/shepherd/skills/model-config-guide/SKILL.md`）
> 汇总 model / provider 常用键与端点方言判据，并指回本文；详细规则仍以本文为准。

空值 = 未设置（`resolve_base_url` 空串跳过、`config_validator.from_env = bool(value) and …`），
所以生效空行与「没写」等价，用户不必先摘 `#` 就能填。**重装时**安装器还会比对一次期望键
集合、把缺失的键追加到文件末尾的标记块里（只追加、不改任何已有行；幂等）——
见 `src/shepherd/deploy/env_skeleton.py`。

- **`SHEPHERD_BASE_URL`** —— 端点**前缀**（客户端自己拼 `/v1/messages` 或
  `/chat/completions`）。生效优先级：
  `SHEPHERD_BASE_URL` > `model.base_url`（profile.yaml）> `providers.<provider>.base_url`
  > 空（**硬失败**：不猜、不静默用一个「看起来像默认」的端点）
- **`SHEPHERD_API_STYLE`** —— 只收 `anthropic` / `openai_chat` / `openai_responses`。生效优先级：
  `SHEPHERD_API_STYLE` / `model.api_style`（显式，永远优先）> 端点推断
  （路径含 `/anthropic`，或主机是 `api.anthropic.com`）> `providers.<provider>.type` >
  `anthropic`（历史默认）。**其它取值 ⇒ 配置期失败并列出合法值**，不静默退回
  —— 静默退回的后果是请求打到错误路径（404 / 解析失败），比启动失败难查得多。
  `openai_responses` **不由端点推断**，必须显式选择：请求打到 `{base_url}/responses`
  （`base_url` 前缀约定同 `openai_chat`，自带 `/v1` ⇒ `/v1/responses`）；
  与 Chat 的差异、限制见 [provider-endpoint.md](provider-endpoint.md) §十一。
  另：GPT-6.x + 官方 `api.openai.com` + `openai_chat` ⇒ 配置期 `DialectError`
  （要求 `openai_responses`；第三方 relay 不受影响）
- **端点格式（加载期与 doctor 共用同一个校验函数）**：只收 `http` / `https`、必须有主机名、
  禁止 URL 内嵌凭据（`user:pass@host`）/ query（`?`）/ fragment（`#`）、去掉尾部 `/`；
  以 `/chat/completions`、`/v1/chat/completions`、`/v1/messages`、`/responses`、
  `/v1/responses` **结尾 ⇒ 报错**并点明「这里填**前缀**，不是完整端点」
- **明文 http 的边界**：`http` + 非环回且非私网地址 ⇒ **告警**（API Key 会明文过网），
  **不阻断**（内网部署是合法形态，阻断只会逼人关掉检查）；内网 / 环回不提示
- **安全**：日志与 doctor 只显示 `host:port`，不打印完整路径（路径可能暴露内网拓扑）

**常见端点 → 方言对照表**（推断只用在「人没明说」的时候；表里任何一行都能用
`SHEPHERD_API_STYLE` 覆盖）：

| 端点前缀 | 推断出的方言 | 说明 |
|---|---|---|
| `https://api.deepseek.com/anthropic` | `anthropic` | 官方 DeepSeek 的 Messages 通道（内置默认） |
| `https://api.deepseek.com` | `openai_chat` | 官方 OpenAI 兼容通道 |
| `https://api.anthropic.com` | `anthropic` | 官方 Messages（路径只有 `/v1`，靠主机名判定） |
| `https://ark.cn-beijing.volces.com/api/v3` | `openai_chat` | 火山方舟（内置 `doubao`） |
| `http://127.0.0.1:8000/v1` | `openai_chat` | 自建 vLLM / SGLang / LMDeploy（OpenAI 兼容） |
| `http://10.0.0.5:8080/anthropic` | `anthropic` | 自建 Anthropic 兼容网关（路径含 `/anthropic`） |
| 任意第三方转发（路径不含 `/anthropic`） | `openai_chat` | 中转多为 OpenAI 兼容；实为 Messages ⇒ 显式设 `SHEPHERD_API_STYLE=anthropic` |

**两种方言的前缀对照（同一个 `base_url`，拼出来的请求路径不同）**：`base_url` 是**前缀**，
版本段由谁补取决于方言 —— 这是「照 Anthropic 的经验填 OpenAI 端点」最容易踩的一格：

- `anthropic` —— **代码补版本段**：`base` 不以 `/v1` 结尾 ⇒ 拼 `/v1/messages`；以 `/v1`
  结尾 ⇒ 只拼 `/messages`（否则 `/v1/v1/messages`，必然 404）。于是
  `https://api.deepseek.com/anthropic`（官方）与 `http://127.0.0.1:8000/v1`（自建）都成立。
- `openai_chat` —— **前缀必须自带版本段**：代码只拼 `/chat/completions`，**不再补 `/v1`**。
  `http://127.0.0.1:8000/v1` ⇒ `/v1/chat/completions`（对）；
  漏掉版本段（`http://127.0.0.1:8000`）⇒ 拼出 `/chat/completions`，
  多数自建 OpenAI 兼容服务在这一路径上直接 404。
  即：**填 `openai_chat` 时把 `/v1`（或 `/api/v3` 这类等价版本段）写进 `base_url`。**
- `openai_responses` —— 同样**前缀自带版本段**，代码只拼 `/responses`：
  `https://api.openai.com/v1` ⇒ `https://api.openai.com/v1/responses`。
  不推断，必须显式设 `api_style: openai_responses` / `SHEPHERD_API_STYLE=openai_responses`。

**什么时机会告警**（`profile validate` 与运行时共用同一份判据
`src/shepherd/providers/endpoint_checks.py`；判的是**生效端点** = `SHEPHERD_BASE_URL` >
`model.base_url` > `providers.<p>.base_url`，所以写进 `profile.env` 的那条**同样**会判）：

- 明文 `http` 且指向公网地址 ⇒ **warning**（API Key 会明文过网），**不阻断**
- `openai_chat` 的端点路径最后一段不是版本段 ⇒ **warning**，文案里直接给出**实际会请求的
  URL**（`<base>/chat/completions`）—— 对错一眼可辨；`v1` / `v1beta1` / `/openai/v1` 都算有
- Azure 形态（`*.openai.azure.com`，或带 `?api-version=`）⇒ **error**，**不支持**：内核按
  `base+路径`拼接且用 `Bearer`，Azure 需要 `api-version` 拼接 + `api-key` 头，属独立方言；
  请前置一层 OpenAI 兼容网关

两条 warning 只提示、**不升级为 error**（内网明文与「版本段由对端容错」都是合法形态，
升级会让存量部署起不来）。不经 `profile validate` 的入口（执行体 / 网关）由运行时
（`LLM.from_merged_config`）把同一条打进日志，同进程同端点只打一次。

验证：`pytest tests/test_model_endpoint.py -q`（两种方言的路径拼接都在用例里钉死）、
`pytest tests/test_endpoint_checks.py -q`（三条形态判据：env 明文 / 缺版本段 / Azure）。

`doctor` 的 `G 出站可达性` 按**生效端点**探测（与运行时**同一个解析函数**，不靠约定）：
`http` 默认 80 / `https` 默认 443 / **显式端口优先**，`http` 不做 TLS 握手，输出标注
「官方端点 / 自定义端点 `host:port`」；`profile.env` / `shared.env` 里写的值会被读到
（进程环境优先 —— 与 systemd 的 `Environment=` / `EnvironmentFile=` 同序）。

验证：`pytest tests/test_model_endpoint.py -q`（验收 1–8 的单元面）、
`pytest tests/test_install_doctor.py -q`（G 段按端点探）、
`pytest tests/test_install_identity.py -q`（`profile.env` 占位与权限）。

**飞书域名：`FEISHU_BASE_URL`（一键手册）**：飞书开放平台的**域名**也可能不是官方
`open.feishu.cn` —— **Lark 国际版**是 `open.larksuite.com`，自建网关/反代又各自不同。
域名属**实例配置**，与 API Key、模型端点**同构**：写进 `profile.env`（systemd
`EnvironmentFile=` 加载），安装器只留**键名**（生效空行，不写值），值由部署侧注入：

```sh
# 飞书域名（留空 = 官方 open.feishu.cn；Lark 国际版填 https://open.larksuite.com/open-apis）
FEISHU_BASE_URL=
```

- **`FEISHU_BASE_URL`** —— 飞书开放平台 API 的**前缀**（客户端自己拼
  `/auth/v3/tenant_access_token/internal`、`/im/v1/messages`）。生效优先级：
  `FEISHU_BASE_URL` > 官方域名（`src/shepherd/feishu.py` 的 `FEISHU_BASE`，留空时）。
  **默认值逐字不变**：不设变量 ⇒ 仍打 `https://open.feishu.cn/open-apis`
- **单一真源**：官方域名只在 `src/shepherd/feishu.py` 声明一次（`FEISHU_BASE`），
  适配器、关停通知、doctor 一律**引用**它 —— 以前适配器里另有一份同值常量，
  改一处漏一处的形态（`git grep -c 'open.feishu.cn' -- src` 必须为 1）
- **格式校验与模型端点共用同一个函数**（`providers.provider_dialect.normalize_base_url`）：
  只收 `http` / `https`、必须有主机名、禁 URL 内嵌凭据（`user:pass@host`）/ query（`?`）/
  fragment（`#`）、去掉尾部 `/`
- **非法取值 ⇒ 启动期硬失败**（`FeishuConfigError`，在网关构造适配器时抛出），
  错误文案点明原因与改法。**不**静默退回官方域名：Lark 国际版实例退回 `open.feishu.cn`
  的现象是「鉴权失败」（应用在这个平台上不存在），与真原因隔着一层，极难查
- **`doctor` 的 `G 出站可达性`** 按**生效域名**探测（与运行时同一个解析函数，读
  `process env > profile.env > shared.env`）：`https` 默认 443 / `http` 默认 80、
  显式端口优先、`http` 不做 TLS 握手，输出标注「官方域名 / 自定义域名 `host:port`」
  （只给 `host:port`，路径不上屏）；取值非法 ⇒ `[FAIL]` 并给修正命令
- **一处已知边界**：`lark_oapi` 的 **WebSocket 长连接**域名（`Client(domain=…)`）不由
  本键控制 —— 走 Lark 国际版时事件通道另需按 SDK 的 `LARK_DOMAIN` 接线（后续卡事项）

验证：`pytest tests/test_feishu_base_url.py -q`（默认/覆盖/非法取值 + 单一真源）、
`pytest tests/test_install_doctor.py -q`（G 段按域名探）、
`pytest tests/test_install_identity.py -q`（`profile.env` 占位与权限）。

**enable 前置预检：三项真判据（不再是「只看 shared.env 有没有值」）**：`enable` 之前跑
`python -m shepherd.deploy.enable_preflight`（退出码 `0` = 可启用 / `3` = 缺前置但不致命；
bash 只调它，不自己判）：

1. **模型 key**：`shared.env` **或** `profiles/<id>/profile.env` 任一有值即可 ——
   systemd 对 unit 里的两个 `EnvironmentFile=` 都加载（后者覆盖前者）。
   只认 `shared.env` 的旧判据会把「key 写在 `profile.env`」误判成没 key，明明能起却不启用。
2. **飞书凭据**：走运行期同一个 resolver（见下「凭据解析 · 单一真源」）；非飞书实例
   （profile 未声明 `deployment.feishu`）跳过。
3. **框架解释器**：`venv/bin/python -c "import shepherd"` 真跑一次（不是「文件存在」）。

任一项不满足 ⇒ 单元**照落盘**但**不 enable**，并打印**缺哪项 + 补法**；安装退出码仍为 `0`
（缺值是部署侧的事，不是安装失败）。显式 `--no-enable` 仍保留为覆盖开关（人在明知后果时可用）。

**env 骨架齐全性 · 每次安装都查**（`src/shepherd/deploy/env_skeleton.py`）：期望键集合从**代码**
推，不在 bash 里另抄一份 —— `shared.env` = provider 注册表 `api_key_env` 全集 ∪ 该 profile 的
`model.api_key_env` ∪ `SHEPHERD_WORKSPACE`；`profile.env` = 飞书凭据两键（仅飞书实例）+ 三项端点键
（`FEISHU_BASE_URL` / `SHEPHERD_BASE_URL` / `SHEPHERD_API_STYLE`）。**新装**骨架写完就跑一次
（骨架自足 ⇒ 补 0 项）；**重装**时缺失的键**追加**到文件末尾的标记块里 —— 只追加、不改任何已有行
（值 / 注释 / 顺序都不动），连跑两次幂等，权限与属主保持 `600`。必填为空只报告 + 打印补法
（那是 enable 预检的事），这一阶段**永不**让安装失败。
⚠️ 模型 key **不**进 `profile.env`：它是后加载的那份，`KEY=` 空赋值会把 `shared.env` 的真 key 置空。

⚠️ `SHEPHERD_WORKSPACE` 是唯一的 **comment-only** 键：骨架只写 `# SHEPHERD_WORKSPACE=` 注释占位，
**不写生效空行**。原因是空串会被读取端当成有效路径（`Path("") == "."`），把工作区锚点静默落到
进程 CWD（即 unit 的 `WorkingDirectory=`，框架 checkout）。读取端同时把「空串 / 纯空白」按未设置
处理，两层都修才算闭合。其余可选键仍写生效空行 —— 它们的消费者本来就把空值当未设置。

**凭据解析 · 单一真源**（`src/shepherd/feishu_credentials.py`）：网关（`run_feishu.py`）、
启动播报（`scripts/startup_notify.py`）、审计脚本（`scripts/feishu-message-audit.py`）、
`doctor` 的 `C4` 与 enable 预检**全部**走 `resolve_feishu_credentials()`，顺序为

`profile.yaml` 的 `deployment.feishu.app_id_env` / `app_secret_env`（缺省 `FEISHU_APP_ID` /
`FEISHU_APP_SECRET`）指向的**环境变量** → `<SHEPHERD_HOME>/feishu-creds-<profile>.json` →
`<SHEPHERD_HOME>/feishu-creds.json` → `CredentialError`。

同仓曾有三套口径（网关只认 JSON / 启动播报 JSON→env / 审计脚本只认 JSON），而安装器只写 env
**键名骨架**、从不生成凭据 JSON —— 于是「环境里有凭据，网关仍崩在
`FileNotFoundError: feishu-creds.json`」。解析失败属**配置类错误**：`run_feishu.py` 打印可直接
照做的人话后以 **2** 退出（无 traceback），unit 侧 `RestartPreventExitStatus=2` ⇒ 确定性错误
**不进重启风暴**（此前 `Restart=always` + `StartLimitIntervalSec=0` 曾把一次配置错误变成
每 5 秒一次、计数 462 的重启）。凭据**值**绝不出现在日志 / 异常 / doctor 输出里（只报键名与路径）。

**CLI 入口：装完敲得到 `shepherd`**（`~/.local/bin/shepherd` → `<落点>/.venv/bin/shepherd`）：
牧笛有全局 `flute`、Hermes 有 `hermes`，而框架的 CLI 只躺在落点的 venv 里 —— 装完只有敲绝对
路径才用得上，与另两处**不对称**。收尾时把它补进用户的 `~/.local/bin`（建链目录 = 解析出的
`$HOME/.local/bin`，与单元目录同款：**可重定向** —— 否则隔离环境无法验证）：

- **幂等**：`ln -sfn`（重复跑只重指，不留第二份；落点搬迁后重跑能重指）
- **绝不接管用户文件**：目标已存在且**不是本安装器的软链**（判据 = 目标形态
  `*/.venv/bin/shepherd`）⇒ **只告警、不覆盖**（用户的同名文件/链接归用户）
- **`~/.local/bin` 不在 `$PATH` ⇒ 明说**（该加什么、加到哪），**不擅自改用户的 shell rc**
- `--no-link` 跳过整段（其余九阶段照旧）；`bash <检出>/scripts/install.sh link` 是**单独建链
  入口**（重跑 / 测试用；恒退出码 0 —— 便利设施，不是安装成败项）
- `shepherd-body`（框架 SOUL 执行体入口）**不**一并建链：它的正常调用路径是 systemd 单元 +
  `deploy/systemd/shepherd-body-launch`（启动器自己解析解释器，**从不依赖 PATH**），其部署
  刻意不在本安装器内 —— 多一个未文档化的全局名只有坏处

验证：`pytest tests/test_install_link.py -q`。

**身份与落点守卫：`sudo` 一跑不许静默装到 `/root`**（`--allow-foreign-home`）：本安装器是
**用户级**（免 sudo）——`SHEPHERD_HOME` / 单元目录 / 默认检出 / CLI 建链目录全部从 `$HOME` 推，
单元进 `systemctl --user` 的用户管理器 ⇒ **以谁的身份跑就装到谁家**。两种错位会**静默**发生：
`sudo` / root（`HOME=/root`）⇒ 落到 `/root/…`，服务挂到 root 的用户管理器（登录用户侧
`systemctl --user` 看不到、通常无 linger ⇒ 注销即停）；CI / worker 把 `$HOME` 指到别处 ⇒ 落到
那个 `$HOME`。安装器在**任何落盘之前**跑一次守卫，判据以**登录 home**（passwd 口径；**不读会话
`$HOME`** —— 它正是被检验的对象）为参照：

- **root 身份（`id -u` = 0）⇒ 拒绝**（退出码 2，零落盘）：以 root 跑**必然**错位，而用户级安装器
  本就免 sudo ⇒ 继续只会静默提权。两条出路都印成**可复制**命令（以登录用户 `-H` 重跑 /
  `--allow-foreign-home`）—— 不静默提权、也不静默降权
- **`$HOME` != 登录 home ⇒ 告警后继续**：**默认语义不变**（落点仍按 `$HOME`，不自动改写 ——
  `$HOME` 可重定向是隔离验证与容器部署的前提），把后果与「以登录身份重跑」那一行一起说清
- **判不出登录 home ⇒ 不猜、不告警**（与「不造假默认」同源）
- `--allow-foreign-home` ⇒ **静默放行**（CI / 容器 / 确实要装到别处）；非交互不提问、不挂起

判据同源：`doctor` 用同一份状态函数只读报一行 `A7 身份与落点`（WARN 级，**永不 FAIL**，见 §7.6）。
与牧笛仓的同类守卫**口径对齐、实现各自独立**（不做跨仓依赖）。

验证：`pytest tests/test_install_identity.py -q`（守卫四态 + 静态护栏）。

**模型前置检查**：建身份必须知道默认模型 ⇒ 非交互且缺 `--model` 一律**退出码 2**，且发生在
**任何落盘之前**（用法错误一个目录 / 文件都不产生）。`--dry-run` 只印计划、不建身份 ⇒ 不要求
`--model`。

### 7.2 启动：服务定义由生成器产出

服务定义（systemd 单元等）**既不是仓库资产，也不是手工文件**——它由代码生成、由命令安装：

- **生成器**：按实例参数渲染服务定义（解释器、工作目录、环境变量、重启策略）
- **安装/卸载命令**：成对存在，启用即注册，卸载即清理（含残留链接）
- **漂移检测**：把「期望定义」与「已安装定义」比对，不一致即报出或刷新——手工改动不再能无声存活

**为什么不做成模板文件让人复制**：模板文件一旦被复制，差异就转移到副本里。让差异成为**参数**，副本就不可能跑偏。

**已实现（网关单元）** —— 生成器与安装入口在 `src/shepherd/deploy/service_unit.py`：

```sh
python -m shepherd.deploy.service_unit render   --profile <id> --repo <路径> --venv <路径>  # 只打印，供比对
python -m shepherd.deploy.service_unit resolve  --profile <id> [--unit-dir DIR]            # 只打印派生出的单元路径
python -m shepherd.deploy.service_unit name-check --profile <id> --actual <单元名>          # 只读：名字与角色（ok / legacy / mismatch）
python -m shepherd.deploy.service_unit audit    [--unit-dir DIR]                          # 只读：逐 profile 比对线上产物
python -m shepherd.deploy.service_unit check-notify --profile <id> [--unit-dir DIR]        # 只读：ExecStartPost 解释器漂移
python -m shepherd.deploy.service_unit install  --profile <id> --repo <路径> --venv <路径>  # 渲染 + 安装
python -m shepherd.deploy.service_unit finalize --profile <id> --repo <路径> --venv <路径>  # 收尾
```

- **单元名由角色派生（单一真源，不另设参数）**：读该实例 `profile.yaml` 顶层 `role`——
  `platform-admin` 且实例只有一个平台管理员 ⇒ `shepherd-listener.service`（管理员一眼可辨）；
  `platform-admin` 有多个 ⇒ 逐 profile 命名 `shepherd-<profile>.service`（`shepherd-listener.service`
  降为历史兼容候选，Issue #104）；其余（含未声明 / 读不到）⇒ `shepherd-<profile>.service`。
  安装器不自己拼名字，一律向 `resolve` 取
  （否则「管理员叫什么」就有第二份真相）；`install` / `finalize` 不再接受 `--unit-name`。
  读不到实例 ⇒ 按普通命名并打一行提示（**不静默猜**）
- **派生给的是候选表（`resolve_unit_candidates()`），不是一个名字**：单管理员身份
  `[shepherd-listener, shepherd-<p>-gateway, shepherd-<p>]`、多管理员身份
  `[shepherd-<p>, shepherd-<p>-gateway, shepherd-listener]`、其余身份
  `[shepherd-<p>, shepherd-<p>-gateway]`。**生成器只产出第一个**；其余是「线上可能长成的
  样子」，`restart` 靠 `list-unit-files` 探测认领（§2.2）。2026-12 的事故就是拿规范名去
  猜线上形态 ⇒ 六个历史命名的网关单元一律被报「单元不存在」；单 profile（管理员）验收
  覆盖不到这条分叉，所以 D5c 改成**逐 profile** 比对（§7.6）
- **线上到底该叫什么（收敛决定，2026-12）**：规范名保持 `shepherd-<profile>.service`
  （生成器产物，唯一会被渲染出来的名字）；历史 `-gateway` 后缀**认得但不产出** ——
  它进候选表（`restart` 探测、`D2` 判 `legacy`），`D5c` 把它如实报成**漂移**并给一条
  `install --dry-run` 预览命令。**不自动收敛**：换名意味着「停旧单元 + 落新文件 +
  `daemon-reload` + 重启」，会打断正在跑的服务，属运维窗口动作（本仓库不替你重启）
- **改名不静默**：同一实例的**另一种命名**单元若已 `enabled` ⇒ 配置类错误、退出码 2，
  报错同时列出两个单元名并提示先 `systemctl --user disable --now <旧单元>`——
  防同一飞书 App 被两个单元同时连接（双连）；存在但**未** `enabled` ⇒ 警告后继续。
  **绝不**自动停用 / 删除 / 覆盖别人的单元
- **产物漂移审计 `audit`（只读）**：逐 profile 把「生成器应产出的单元名 + 解释器」与
  「线上实际 unit 名 + `ExecStartPost` 解释器」比一遍，行协议
  `状态<TAB>profile<TAB>期望名<TAB>实际名<TAB>人话`，状态 `ok` / `drift` / `missing`。
  身份按 unit 里声明的 `SHEPHERD_PROFILE` 认（不由文件名认——文件名恰是被检查的对象）；
  同一身份下的网页端（`plugins.platforms.web.runner`）与定时脚本不算「第二个网关」，
  按 `ExecStart` 的内容分流（与 `D1` 同源）。
- `install` 幂等：与已安装定义逐字相同 ⇒ 不动；**不同则不覆盖**（用户改动走显式 `--force`）
- `finalize` 是**单一完成路径**：安装 unit + 落完成标记是同一个入口，因此一键安装
  （`scripts/install.sh`）与将来的 `update` 复用同一段收尾 —— 「刚装完」与「刚升完级」
  是同一个末态。完成标记落在 `$SHEPHERD_HOME/.shepherd-bootstrap-complete`
  （`schemaVersion` / `pinnedCommit` / `pinnedBranch` / `completedAt`），重跑同版本逐字不变
- 配置类错误（profile 不存在 / 解释器没有可编辑安装本仓库 / 环境文件缺失）**一次列全并
  立刻以退出码 2 停下**，不进退避重试环（§7.5）
- **`ExecStartPost` 的解释器 = 本实例的 venv 解释器（显式可核验项 · 2026-12-03 事故后补）**：
  生成器默认就写 venv（`--notify-python` 可覆盖），但「生成器对 ≠ 线上产物对」——
  线上六份 unit 曾是**旧产物**（`/usr/bin/python3`），而启动播报 helper 的 import 链要
  仓库依赖。`Type=simple` 下 `ExecStartPost` 非零退出会把**整个单元**判 failed 并杀掉
  主进程（实测服务掉线约 70 秒）⇒ 这不是「播报失败」，是「网关起不来」。
  **别再把应用级 helper 挂在系统解释器上**。可核验判据 = 只读命令
  `python -m shepherd.deploy.service_unit check-notify --profile <id>`：行协议是
  ①状态字（`ok` / `none` / `drift` / `missing`）②人话，drift ⇒ 退出码 2；它按
  **systemd 的合并语义**读**已装产物**（主文件 + `<unit>.d/*.conf`，空赋值清零），
  所以 drop-in 的覆盖也看得见。`doctor` 的 `D5b 播报解释器`（§7.6）直接委托它，
  bash 侧不重抄判据。
- **drop-in 是止血形态，不是终态**（`<unit>.d/99-startup-notify-venv.conf`）：
  2026-12-03 的应急是在六份线上 unit 上加 drop-in（`ExecStartPost=` 清空后重设为 venv）。
  **选定的落地形态 = 把解释器选择做成生成器侧的可核验项**（上一条 `check-notify` /
  `D5b`），而不是长期靠手写 drop-in：
  - 保留 drop-in 期间：`D5b` 判的是**生效值**（drop-in 参与合并）⇒ 覆盖对了就 OK；
  - 重新生成 unit（`service_unit install --force` + `systemctl --user daemon-reload`，
    再按运维窗口重启）之后：主文件本身就是 venv，drop-in 变成**冗余无操作**，可删；
  - 不选「现在批量重渲染」的理由：重渲染会把 unit 上**其它**手工差异一起抹平 ——
    那是运维动作而不是代码动作，得由人排窗口（本仓库不替你重启正在跑的服务）。
- **尚未实现**：卸载命令；漂移检测目前落地了 `ExecStartPost` 解释器（`D5b`）与
  **单元名 + 解释器的逐 profile 比对**（`D5c`，委托 `service_unit audit`）两项
  （§七 的其余漂移项属后续阶段）

### 7.3 平台登记：按需、运行期、可降级

实例可以接入外部协作服务（智能体间通信）。这类服务**可能并不存在于某台机器上**，因此：

1. **不是启动前提**——未启用或不可达时降级：记一行日志、跳过该通道，主通道照常工作
2. **凭据按需登记**——服务可达而实例尚无凭据时，**运行期自动登记**并落盘，下次启动不再重复
3. **登记失败即显式失败**——明确报错并停止重试，不进入重连循环

**令牌的注入面（2026-12 · 明文清零）**：`deployment.flute` 的令牌按**固定优先级**解析
（唯一实现 `plugins/platforms/flute/__init__.py::_resolve_flute_token`，网关**导入期**调用
`gateway/run_feishu.py` 的 `_flute_entry.build(...)`）：

1. `flute_token_env: <变量名>` —— 只写**引用**；值在 `profiles/<id>/profile.env`（600），
   由 unit 的 `EnvironmentFile=` 注入（生成器早就是这个形态）。**名字非法**（空 / 含 `-` /
   不以字母或 `_` 开头 / 不含 `FLUTE`）或**变量缺失 / 为空** ⇒ **启动期硬失败**，报文点名
   profile 与键（`build()` 在导入期抛错 ⇒ systemd 判 failed，不会静默降级）。
2. `flute_token`（**明文，已弃用**；schema 里 `writable_by: none` + `replaced_by`）——
   读兼容仍然生效，命中时打一次性 deprecation 警告到 journal。明文会随备份 / `git diff` /
   任何一次 `cat profile.yaml` 外泄，迁移路径 = 把值搬进 `profile.env` 后删掉本键。
3. 都没写 ⇒ 空串，走上面第 2 条（运行期自动登记）—— 与接线前逐字一致。

**为什么「配错」必须硬失败而不是静默回落**：回落会掉进第 3 条，在牧笛上**自动登记出一个
重复身份**。「配错了」与「没配」必须能被区分开 —— 这是本条与「可选组件按需降级」的分界：
**组件缺失可以降级，配置写错不行**。

`deployment.flute.flute_token` 的弃用用 `replaced_by` 而**不是** `alias_of`：两者**值语义
不同**（明文令牌 vs 变量名），照抄 `alias_of` 会让读面装配（`facts.build_fact` 的值别名
机制）把明文当成引用键的值来报。

验证：`pytest tests/test_flute_token_env.py -q`（引用命中 / 变量缺失 / 非法名 / 两键并存时
`_env` 赢且警告不带值 / 明文读兼容仍可用 / 工厂真的把解析结果交给适配器）；读面脱敏在
`pytest tests/test_profile_get.py -q`（人读 `***（已脱敏；来源 <层>）` / `--json` 的
`redacted` + `value: null` + `origin.value` 也抹 / `--all` 与子树 / 引用键明文显示）。

**通用判据：配置类错误不得按「瞬时故障」重试。** 重连只对"对端可达但暂时断开"有效；对"我少配了东西"应当立刻停下来说清楚——否则现象是"连接失败"，根因却在配置里，排查成本被无限抬高。

#### 可选组件的口径（以牧笛 · A2A 消息总线为例）

框架**不内置**牧笛：服务端在另一个仓库（`shepherd-io/shepherd-flute`），本仓只带**客户端侧**（适配器 + 技能）。因此本仓对它的全部动作是**委派 + 报告**：

1. **默认不启用** —— 新建 Profile 的平台默认只有主通道（内置默认 `deployment.platforms` 不含 `flute`）；要接牧笛得**显式**把它加进 `deployment.platforms`。理由：开箱即「未连接」是噪音，而「不可发现的缺失」才有害 —— 显式声明让两者都成立（默认安静、想用时一眼可查）。`deployment.flute.endpoint` 缺省时取**插件清单**的默认端点（运行期口径，见下）。
2. **安装 = 委派 / 复制 + 回读** —— `scripts/install.sh` 九阶段收尾**之后**问**一次多选菜单**（牧笛 / Web 壳，**默认「都不装」**），走与零参数向导**同一条输入通道**（fd 3，见 §十）：空 / 「否」= 都不装、`a` = 牧笛 + Web 壳、`1,2` / `1 2` = 集合、`?` = 重看、旧答案 `y` = 只装牧笛（兼容）；非法输入重问 3 次后按「都不装」收口且**不改**安装器退出码。`--optional <list|all|none>` / `SHEPHERD_OPTIONAL` 是同一问的直答（与 `--with-flute` / `--skip-flute` **互斥**：同时给 ⇒ `exit 2`、零落盘）。两个组件的安装语义不同：
   - **牧笛** —— 只执行**牧笛仓自己的引导件**（`curl -fsSL "$SHEPHERD_FLUTE_INSTALL_URL" | bash`）：框架不实现它的安装逻辑、也不解析它的参数（第二个真相 = 两仓将来漂移）。
   - **Web 壳** —— 走本仓的 `extensions install`（判据见 §7.4）：校验契约 → 复制进 `$SHEPHERD_HOME/extensions/web` → 记账 `extensions.json`。来源默认 `https://github.com/shepherd-io/shepherd-web.git`，可用 `SHEPHERD_EXT_SRC_WEB` 覆盖（内网镜像 / 本地目录）。顺序恒为 `flute → web`。
   - **Game 垂类不在这个菜单里**：它是独立垂类，按自己的安装文档单独接入；安装器不再提供 `--optional game`，也不做「选 Game 自动补 Web」。
   - **成功判定 = 退出码 0 且回读通过**：牧笛委派恒 0（取它自己那条失败行），扩展则看 `extensions install` 的 rc（`rc≠0` 一律算没装成）**加**回读 `extensions/<name>` + 契约文件非空；单组件失败只标该行 + 给可复制的重试命令，**不改**安装器退出码。只看目录会把「冲突被拒」也印成 ✅（假绿）。
   - **重装时的更新策略**（**一个决策贯穿全程**，见 §7.3.1）：不再由扩展阶段单独发问，而是开头问**一次**（框架 / Web 壳共用 `UPDATE_MODE`），扩展阶段只**读**。`latest` = **显式授权覆盖**：已装且上游有新提交 ⇒ `extensions install --force`，装完打印 `0.1.0 (a1b2c3d) → 0.2.0 (e4f5g6h)`（版本取自契约、commit 取自 `extensions.json`）；上游提交与已装相同 ⇒ 只报「已是最新（0.1.0 · a1b2c3d），未改动」，**不产生无谓覆盖**。`keep` = 不 clone、不调 `extensions install`，只报「⏭ Web 壳 保持 0.1.0（未更新）」，仍计为已装、不算失败。`--ext-version latest|keep` / `SHEPHERD_EXT_VERSION` 保留为**别名**（更具体，优先级更高；其它值 ⇒ `exit 2`、零落盘）。**换源**（`extensions.json` 里的 source 与本次 source 不一致）**不自动覆盖** —— 只报原因 + 带 `--force` 的命令，覆盖与否要人看一眼。
   - **生效还要一步**：壳的消费者是**独立的** `shepherd-web.service`（网关进程不起 HTTP）。安装器只对**已存在**的该单元做 `try-restart`，不存在则明说「未部署，见 `deploy/README.md` §3」—— **不生成、不改写**用户的 unit。
3. **失败隔离** —— 可选组件装不成**不得**让框架安装失败：两边的退出码与输出各自独立，并给出**一句可重试的命令**（`bash <检出>/scripts/install.sh optional --optional <id>`）。
4. **报告不升级** —— `doctor` 只如实报，**永不 FAIL**（§7.5 的分级：不影响主通道 ⇒ 不阻断）：牧笛在 `C5 牧笛` 一条上报三态（未部署 / 端点不通 / 可达）；网页端在 `D7 网页端` / `D7 网页壳` / `D7 网页垂类` 上报「服务在不在 / 启用没启用 / 指向对不对」（§7.4）。端点按**运行期同一口径**解析 —— 让插件清单的默认端点参与，免得把「有默认端点」误报成「未部署」。

#### 7.3.1 安装物的更新策略：一个决策贯穿全程

安装器碰到的每个 git 安装物都是一个 **unit**，规则一致（不按仓库各写一份）：

- **框架** —— `$INSTALL_DIR`（`shepherd-flow` 检出）
- **扩展** —— `$SHEPHERD_HOME/extensions/web|game`
- **牧笛** —— 委派给它自己的安装器（本次只**透传**决定，不改它的引导件）

**一个决策** —— 开头问**一次**（`main()` 的第一件事，任何落盘之前；仅当至少有一个已装 unit）：

```
已装：框架 edffe37 · Web 0.2.0 · Game 0.1.0
  1) 全部更新到最新
  2) 全部保持不更新
选择 [1-2，回车 = 1]:
```

- 结果写 `UPDATE_MODE=latest|keep`，并 `export SHEPHERD_UPDATE_MODE` 给后续所有阶段与子进程；
- 扩展阶段**不再单独提问**，直接读同一个变量（`--ext-version` / `SHEPHERD_EXT_VERSION` 保留为**别名**，行为不变、更具体 ⇒ 优先级更高）；
- 显式：`--update latest|keep`（总开关）/ `SHEPHERD_UPDATE_MODE`（给了就不问人）；其它值 ⇒ `exit 2`、零落盘；
- 非交互（无 fd 3 且无 `/dev/tty`）⇒ 不问，默认 `latest`；
- 首次安装（一个已装 unit 都没有）⇒ 不问，`keep`（无副作用）；
- 非法输入重问 3 次 ⇒ `keep`（**非法输入绝不触发覆盖**）+ 一行可复制命令。

**三条守卫**（每个 unit 一律，缺一不可）：

1. **是 git 检出** —— 不是（tarball / 手工拷贝）⇒ 跳过该 unit，明说原因，不失败；
2. **已跟踪文件干净** —— `git status --porcelain --untracked-files=no` 非空 ⇒ 跳过并报「有 N 处已跟踪文件改动」；**未跟踪文件不阻塞快进**（原样保留；若快进会覆盖它们，git 自己会拒绝并原样报错）；**不 stash、不 reset、不 clean**；
3. **只做快进** —— `git merge --ff-only`（先 `git fetch --prune`）；分叉（本地有自己的提交）⇒ 拒绝并给一条可复制的 `git pull --rebase`，**不 rebase、不猜**。

**框架自更新必须用独立脚本**（`scripts/self_update.sh`，纯 bash，不依赖 venv / python）：

`install.sh` 正在被执行时被 git 改写，bash 会按旧偏移读到错位字节 —— 所以更新动作在**另一个进程**里做，成功后只做一件事：`exec bash "$INSTALL_DIR/scripts/install.sh" "$@"` 用**新代码**重跑，带 `SHEPHERD_SELF_UPDATED=1` 防环（重跑不再提问，但 `UPDATE_MODE` 继续生效 ⇒ 扩展仍按它执行）。只有正在执行的脚本**在 `$INSTALL_DIR` 内**才自动重跑；来自别处（`curl | bash` 的临时文件）⇒ 只更新目录 + 提示「从新目录重跑」，不 exec、不死循环。

**更新来源优先本次显式声明**：调用方给了 `--repo-url` / `SHEPHERD_REPO_URL` 时，`self_update.sh` 用 `--source <该地址> --ref <当前分支>` 快进，**不跟既有检出的 `origin`**。老检出的 origin 可能指向当初的本地路径（它自己不前进）⇒ 只 fetch origin 会永远报「已是最新」。已是最新时把 origin 打出来；origin 是本地路径时明确提示「更新只跟随它」。

`self_update.sh` 的分因码（调用方按码做控制流，**不靠解析文案**）：`0` 已更新 · `10` 已是最新 · `11` 跳过（keep / dry-run / 非 git / 脏 / 空检出）· `12` 分叉 · `2` 真错误。

**一种输出**（三类 unit 同一格式）：

```
🔄 框架 edffe37 → 4a1b2c3（已快进）
✅ 框架 已是最新（edffe37），未改动
⏭ 框架 保持 edffe37（未更新）
⚠️ 框架 未更新：工作区有 3 处已跟踪文件改动
⛔ 框架 未更新：本地与上游已分叉（本地 2 个提交），不自动合并
🔄 0.1.0 (a1b2c3d) → 0.2.0 (e4f5g6h)      ← 扩展沿用这一行
```

**更新失败不影响安装**：除「已更新」外的任何结果都只打一行提示，安装继续用当前代码完成（安装器退出码不变）。但**选了 `latest` 却没更新**时，必须额外打一行「本次继续用当前检出代码；旧代码可能不认识新产物」，避免把「更新被跳过」误读成「已经是最新」——这一步是用户排查解压 / 版本校验失败的入口。

**边界**（明确不做）：不做 tag / 稳定版 / 指定标签（以后再说，届时只加一个选项）；不改 `extensions` 的冲突语义（**换源**仍需人工 `--force`）；不碰牧笛自己的引导件；不改 `stage_repository` 对**新建**检出的 `--commit` 锁定逻辑（只改「既有检出」分支）。

### 7.4 路径钉死：`HOME` 与数据目录必须成对声明

路径解析集中在一处（§三），但有两个默认值是**从 `HOME` 推导**的：运行时数据目录与外部服务数据库路径。

因此部署时必须**成对**声明：

- `HOME` → 实例自己的家目录（隔离：实例派生的子进程不写进运维者的家目录）
- 运行时数据目录（`SHEPHERD_HOME`）→ **显式钉死**，不依赖 `HOME` 推导

**只改 `HOME` 而不钉死数据目录的后果是静默的**：实例会去找"新家目录下的数据目录"，找不到就新建一个——进程照跑，数据却换了地方。这类失败必须在启动时被拦住（7.5）。

#### 实例布局：内核 / 扩展 / 工具 三层

实例自包含之后，还有一个更细的问题：**一个实例目录里，哪些是内核、哪些是内核的资产、哪些只是解释器**。判据是「有没有自己的进程与数据库」：

- `shepherd-flow/` — **内核快照**：会话、工具、网关、网页通道。有自己的进程与数据。升级内核 = **整体替换**这个目录。
- `extensions/<name>/` — **扩展**：壳（`shell.json` + 静态资源）与垂类（`vertical.yaml` + 面板 / 技能）。**没有自己的进程、也没有自己的库**，由内核加载，生命周期绑内核。

  唯一例外是**消费它的那个进程**：网页端由**独立的** `shepherd-web.service` 起 HTTP 服务并加载壳 / 垂类（网关进程不起 HTTP 服务、也不 import `WebAdapter`，见 §7.3）。扩展代码本身仍无生命周期（删目录即失效），但「装完什么时候生效」取决于这个单元是否在、是否 enable —— 所以它必须被 `doctor` 看见（`D7 网页端`）。
- `tools/` — **解释器与包缓存**（Python / uv / uv-cache），由安装器落盘（见 [bundled-runtime.md](bundled-runtime.md)）；不是给人手放的目录。

三条边界：

1. **扩展不放 `shepherd-flow/` 里面**。升内核会整体替换 `shepherd-flow/`，混在一起就是「升内核把壳升没了」，而且扩展与内核的版本从此无法各自回滚。
2. **扩展也不并进内核仓**（不做 monorepo）。三个仓要能独立开源、独立发版 —— `shell.json` / `vertical.yaml` 就是为此设计的**跨仓契约**，`api_version` 是其中唯一的硬约定。
3. **扩展的开关是目录，不是账本**。内核只看到 `$SHEPHERD_HOME/extensions/<name>` 这个目录在不在 —— 手工拷进去的扩展同样生效。`extensions.json` 是**账本**（名字 / 版本 / commit / sha256 / 安装时间），不是开关：账本少一条不会让已装的扩展失效，但会失去「可 `list`、可 `remove`、能追到装的是哪个 commit」的能力。

扩展进出实例走 `scripts/install.sh extensions`（判据见 §十）：`install <name> --from <dir|git-url> [--ref <commit>]` 先校验契约（`api_version` 必须与当前内核一致）再复制进 `extensions/<name>`（**不复制 `.git`**，除非 `--with-git`）并记账；同一 `source` + 同一 `commit` 且目录存在、摘要一致 ⇒ **跳过**（重跑不刷新 `installed_at`，否则幂等无从判读），要覆盖走显式 `--force`；`list` 读账本；`remove` 只删代码目录 —— `$SHEPHERD_HOME/data/` 与扩展目录内自己的 `data/` 默认**保留**并打印实际路径。

服务单元与扩展的**唯一连接点**是环境变量：生成单元时，`extensions/web` 存在且未显式给 `WEB_UI_DIR` ⇒ 写 `WEB_UI_DIR=$SHEPHERD_HOME/extensions/web`；`extensions/game` 存在且未显式给 `SHEPHERD_VERTICAL` ⇒ 写同源默认值。**显式值永远优先**（开发时想挂工作区里的那份，只改环境变量、不改代码），生成后打印实际写入的路径便于核对。

**这里的「服务单元」指网页服务（`shepherd-web.service`），不是网关单元。** 网关进程不起 HTTP 服务、也不 import `WebAdapter`，所以写进**网关单元**的 `WEB_UI_DIR` / `SHEPHERD_VERTICAL` 目前**没有消费者** —— 改了不会生效，且「网关单元里有这两个变量」更不能当成「网页端已接好」。判「浏览器端看不看得到」只能看网页服务那个单元（`doctor` 的 `D7 网页端`），这也是本卡（可选组件上线）后的接线口径。

`doctor` 的 `D6 部署路径` 按同一口径反向检查：unit 的 `ExecStart` / `WorkingDirectory`，以及上述两个扩展变量，只要有一个落在 `$SHEPHERD_HOME` 之外 ⇒ **WARN**（不是 FAIL —— 迁移期的实例确实还在跑开发检出，不挡主通道），并给出一条可直接复制的重渲染 unit / 装扩展命令。理由就是本节的三条边界：「开发检出既是源码又是生产运行时」正是要消灭的形态。

`doctor` 的 `D7 网页端` 补上另一半（**接线**，同样只 WARN）：装了 `extensions/web` 却没有 `shepherd-web.service`、网页服务未 enable、`WEB_UI_DIR` 为空或指向不存在的目录、装了 `extensions/game` 但 unit 缺 `SHEPHERD_VERTICAL` —— 每种都给一行改法，**绝不改写用户的 unit**。什么都没装 ⇒ OK「未部署（可选组件）」。同一身份下的「网关单元 + 网页端单元」**不算双连**（`D1` 按 `ExecStart` 里有没有 `plugins.platforms.web.runner` 分流：网页端只装配 `WebAdapter`，不连飞书）。

`doctor` 的 `D8 部署与仓库` 判的是**「重启不生效」那个静默坑**（同样只 WARN）：`ExecStart` 指向的目录向上找最近的 `.git` ⇒ 部署目录，再与「你改代码的那份」（`--repo` 显式，或同名仓库：本检出 / `$SHEPHERD_HOME/<名>` / `$HOME/<名>`）比 `HEAD`。两边 commit 不同 ⇒ WARN「部署拷贝落后 / 领先 N 个提交（部署 `a` ≠ 仓库 `b`）—— 重启不会生效」+ 一条可复制的 `git -C <部署> fetch <仓库> main && git -C <部署> merge --ff-only FETCH_HEAD`；部署目录不是 git ⇒ WARN「无版本信息，无法确认跑的是哪份代码」；两者路径不同 ⇒ 额外提示「独立副本，更新后需同步」。**只读**：doctor 自己**不** fetch / merge（副作用留给人 / runbook）。范围只限本实例相关单元（`D1` 解析出的网关单元 + 能对上同名仓库的单元）—— 同机的 dashboard / 定时脚本不归它管。

### 7.5 启动自检

实例启动前校验前提，按**是否影响主通道**分级：

| 类别 | 处置 |
|---|---|
| 影响主通道（实例配置必填项、主通道凭据、数据目录存在且可读） | **失败即退出**，一次性说清缺什么 |
| 不影响主通道（外部协作服务凭据等） | **降级** + 一行日志 + 尝试自动登记 |

### 7.6 `doctor`：智能体起不来时的只读自检

`bash scripts/install.sh doctor`（机器上还没有检出时：`curl -fsSL <分发点>/install.sh | bash -s -- doctor`）。
它是**安装器的子命令**（与安装流程平行）：不 import 网关、不依赖网关进程 —— 「实例起不来」时它仍能跑。

- **输出契约**：一行一检查 `[OK]/[WARN]/[FAIL] <检查项> — <结论>`，非 OK 附**一条**修复命令（**不自动修**）。退出码：无 FAIL ⇒ `0`；有 FAIL ⇒ `1`；用法/环境错误 ⇒ `2`（在任何落盘之前退出）。
- **语言**：跟安装器其余部分同一条 `--lang zh|en`（默认 `en`；`SHEPHERD_INSTALL_LANG` 等价）。**只有措辞跟语言走** —— 检查项 ID（`A1`…`H`）、`[OK]/[WARN]/[FAIL]` 行首、修复命令、判断结论与退出码与语言无关。单文件 i18n（`lang_is_en` / `say` / `sayf` / `bi`），不拆语言包。框架侧文案（`config_validator`、`carrier_schema_summary`、`service_unit name-check|check-notify`、`endpoint_checks`）目前只有中文 ⇒ 英文模式按**状态字**成句（`ok` / `legacy` / `drift` / `SECURITY_RISK` …），细节仍可跑 `shepherd profile validate <id>` 看原文；中文模式一字未改（`tests/test_install_doctor_lang.py` 钉住「英文 0 个 CJK / 中文不变 / 退出码与语言无关」）。
- **分层**（按「起不来」的因果）：A 环境 → B 检出与运行环境 → C 身份与配置 → D 服务 → E 日志特征（给出**最后一次 `WS connected` 时间**）→ F 数据面 → G 出站可达性（只握手、不调用）→ H 框架校验。
- **只读**：env 文件只报「空 / 非空」，**绝不打印值**；DB 用只读 URI + 2s 超时。库旁**无** `-wal` 时用 `immutable=1` 读 —— 普通 `mode=ro` 读一个 WAL 模式的库会**新建** `-shm`/`-wal` 副文件（实测），doctor 必须零足迹。
- **F 迁移一致怎么判**：迁移 016–020 的文件头注明「本文件是新鲜安装与测试的权威 schema；生产 `runtime.db` 由各模块 `ensure_schema()` 自愈补齐」。所以「`schema_version` < 迁移文件数」分两种含义：后续迁移要改的表**本库已有** ⇒ FAIL（真滞后，缺列/表）；载体表**不在本库** ⇒ WARN（早期单库时代的基线残留），且此时**不能**建议 `run_all()`（会 `ALTER` 一张本库没有的表而直接报错）。台账不连续、或库超前于检出 ⇒ FAIL。
- **委托既有真源**：单元名与角色一致性 ⇒ `deploy/service_unit.py name-check`（`ok` / `legacy` / `mismatch`；历史 `-gateway` 后缀算 `legacy`，不算错位）；逐 profile 的产物漂移 ⇒ `service_unit audit`；飞书长连接判据 ⇒ 与 `readiness.is_lark_connected_line` 同源；配置校验 ⇒ `config_validator.validate_config`（与 `shepherd profile validate` **同一校验器**；不调那个 CLI，因为 doctor 逐项收集、单点调校验器就已同源，不必再起一个进程枚举全部 profile）。
- **可选组件单独成项**：牧笛（A2A 消息总线）⇒ `C5 牧笛`。三态（`platforms` 未含 flute ⇒ 未部署 / 端点不通 ⇒ 未连接 / 端点可达 ⇒ OK）只取 **WARN 与 OK**，**不升级为 FAIL**（§7.3）；端点按**运行期同一口径**解析（插件清单默认值参与），把「默认端点」与「未部署」分开。
- **明文凭据单独成项**：`C11 明文凭据`（§2.4 / §7.3）—— 扫**所有** `profiles/*/profile.yaml`（泄漏面跨 profile：明文随备份 / `git diff` / 一次 `cat` 外泄），命中「值即密钥」的键（`deployment.flute.flute_token` / `*.app_secret` / `*.api_key` / `*.password` …）且值非空 ⇒ **WARN**，结论里只写 `profile:键路径` + 一条改法（`<key>_env: <变量名>` + 值放 `profile.env`），**一个字的值都不打印**。判据委托 `config_schema.is_secret_value_key`（与读面脱敏**同一份**判断；`*_env` 引用键不算明文；匹配是**词段级**，`model.max_tokens` 这类预算数字不算凭据面）；无框架解释器时降级为同词表的行扫描（只报叶子键名，如实标注「降级」），**不许崩、不许假装扫过**。**永不 FAIL**（不挡主通道）。
- **CLI 入口单独成项**：`B5 CLI 入口`（`command -v shepherd`）。解析不到 ⇒ **WARN + 一句可复制的修正命令**（建链 + PATH，与安装器 `link` 那段**同源**），**不升级为 FAIL** —— 缺它不挡网关（主通道照常），与 `C5` 同一分级哲学；但它**必须被看见**（「装了却找不到命令」正是本节要消灭的形态）。
- **身份与落点单独成项**：`A7 身份与落点` —— 与安装器守卫**同源判据**（同一份状态函数）：`$HOME` 与登录 home 不一致 ⇒ **WARN**（附「以登录身份重跑」的修复命令）；root 身份 ⇒ **WARN**（说明落到 `/root` 的后果）；判不出登录 home ⇒ 如实报「不判」（**不猜**）；`--allow-foreign-home` ⇒ OK。**永不 FAIL**（错位不挡主通道，但必须被看见 —— 「装了却找不到服务」的常见根因正是「以另一个身份装到了另一个家」，见 §7.1）。
- **部署拷贝与仓库一致性单独成项**：`D8 部署与仓库`（§7.4）—— `ExecStart` 的 `python <脚本>` 向上找最近的 `.git` ⇒ 部署目录，与源仓库（`--repo` 显式，或**同名**仓库：本检出 / `$SHEPHERD_HOME/<名>` / `$HOME/<名>`）比 `HEAD`。不同 ⇒ WARN「落后 / 领先 N 个提交（部署 `a` ≠ 仓库 `b`）—— 重启不会生效」+ 一条 `fetch` + `merge --ff-only`；部署目录非 git ⇒ WARN「无版本信息」；路径不同 ⇒ 附「独立副本，更新后需同步」。**只读**（doctor 不 fetch、不 merge、不改 unit），**永不 FAIL**（不挡主通道，但这是「改了代码重启还是不生效」的唯一可见线索）。

- **播报解释器单独成项**：`D5b 播报解释器`（§7.2）—— 已装 unit 的 `ExecStartPost` 解释器必须是该实例的 venv 解释器。判据**委托生成器**的 `service_unit check-notify`（按 systemd 语义合并主文件 + `<unit>.d/*.conf`，所以 drop-in 的覆盖也算数），**只 WARN 不 FAIL**（不挡主通道，但必须被看见——helper 起不来会让**整个单元** failed）；修法是一条 `service_unit install --force` + `daemon-reload` + `restart`，**不自动改** unit。

- **单元产物漂移单独成项**：`D5c 单元产物`（§7.2）—— **逐 profile** 把「生成器应产出的
  单元名 + 解释器」与「线上实际 unit 名 + `ExecStartPost` 解释器」比一遍，判据委托
  `service_unit audit`（行协议：`状态<TAB>profile<TAB>期望名<TAB>实际名<TAB>人话`）。
  为什么必须**逐 profile**：`D2` 只看本身份的名字、`D5b` 只看本身份的解释器 ——
  2026-12 的两次「生成器对、线上产物错」都是**单 profile 验收漏掉的**（六个网关单元
  全叫 `shepherd-<p>-gateway.service`，而验收只在管理员身上跑过一次）。不一致 ⇒
  **WARN**（不挡主通道：`restart` 已按候选表认领历史命名），结论里逐 profile 写清
  「线上叫什么 / 生成器该叫什么 / 解释器对不对」，并给一条**可复制的**
  `service_unit install --profile <第一个漂移的> … --dry-run` 预览命令；`missing`
  （这个身份没有网关单元）只计数，不算漂移（是否该有归 `D1` 判）。**只读**，不改任何 unit。

- **工作流配置单独成项**：`F5 工作流配置`（0.6.0 · #407）—— 读侧 fail closed 的告警面。
  状态 / 角色 / 迁移策略是**数据行**配置，写侧校验拦不住的坏行（手工改库 / 半截事务 /
  悬空引用）会让相关迁移全被 409 `workflow_config_invalid` 拒掉，但报错只在调用时出现。
  判据委托 `shepherd.flow.workflow_config.config_inventory`（只读盘点：每份策略走一遍
  `status_policy.load_policy`，再查预设 / 绑定 / `issue_roles` 的悬空引用、自建终态与
  **终态出边**（`from_status='done'`，0.6.1 · #436：不自动清理，逐条点名）；
  发现坏行 ⇒ **WARN** + 点名 `<种类> <key>: <原因>` + 一条修法（重新保存策略 / 删坏绑定），
  **不替人改库、永不 FAIL**；库或表不存在 ⇒ OK（内置默认策略即唯一口径）。

验证：`pytest tests/test_install_doctor.py -q`（隔离 `HOME` + 临时 `--unit-dir` + 假 `systemctl`/`journalctl`；含「只读零足迹」「不打印凭据值」「缺 venv 也跑完」用例，以及 `B5 CLI 入口` 的 OK / WARN 两态）；`D8 部署与仓库` 的四态（一致 / 落后一个提交 / 部署目录非 git / `--repo` 显式）在 `tests/test_install_doctor_deploy_sync.py`（用例自己 clone 出「独立副本」，含「只读、不 fetch / merge」断言）；`D5b 播报解释器` 的四态（系统解释器 ⇒ WARN + 修法 / drop-in 覆盖 ⇒ OK / venv ⇒ OK / 判完 unit 逐字节不变）在 `tests/test_install_doctor_notify.py`；`D5c 单元产物` 的五态（一致 ⇒ OK / 历史命名 ⇒ WARN + `--dry-run` / **另一个 profile 的漂移也看得见** / 解释器漂移 / 逐字节不变）在 `tests/test_install_doctor_unit_drift.py`；`C11 明文凭据` 的六态（命中 ⇒ WARN 且值一个字都不打印 / `*_env` 引用键不算明文 / **另一个 profile 的明文也看得见** / 无框架解释器时降级仍给结论 / `model.max_tokens` 这类预算数字**不**误报（有解释器 + 降级两条路径各一态））在 `tests/test_install_doctor.py`。

### 7.7 工具输出的显示模式：`gateway.feishu.tool_display.mode`

**一条配置项、两种取值**（`txt` / `cot`）。默认值只写在
`src/shepherd/config_loader.py` 的 `DEFAULT_CONFIG` —— **2026-12-03 起默认 `cot`**
（牧羊人真机实跑无异常后，按原计划单独一次提交完成切换；切换前默认是 `txt`）。
取值非法时回落 `txt` 并打一行 WARN —— **默认档 `cot` / 故障档 `txt`**。

```yaml
gateway:
  feishu:
    tool_display:
      mode: cot          # cot（默认）| txt
```

- **`txt`** —— 私聊把工具行攒进一条可编辑的「工具组」消息；群聊受
  `gateway.chat.group.show_tool_progress` 门禁（默认 `false`）。接线前的行为逐字不变。
- **`cot`** —— 私聊 / 群大厅开一条飞书**原生「思考过程」气泡**
  （`im/v1/message_cot`），工具事件写进去；群大厅**不受** `show_tool_progress` 限制。
- **两种模式下心跳门禁都不变**（`show_tool_progress`：私聊发、群聊静默）；
  `cot` 另有一条「有话题锚点 ⇒ 连心跳也不发」（零输出）。
- **回滚 = 把值改回 `txt`**，不需要回退代码。
- **灰度**：与其它配置项同一套层级 ⇒ 写进 `profiles/<id>/profile.yaml` 只对该本体生效。
- 机制细节（事件、生命周期、隐私边界）见
  `docs/design/ack-and-status.md` §2.13。

验证：`pytest tests/test_feishu_cot.py -q`（开关两值 / `txt` 零回归 / `cot` 事件顺序 /
话题零输出 / 创建失败回落 / 收尾三路 / 隐私裁剪）。

---

## 八、关键决策

| 决策 | 理由 |
|---|---|
| 默认值收敛进代码（L0），删掉实例级默认文件 | 两份"默认"必然漂移；漂移导致不同机器行为不一致 |
| 五层合并、深合并语义 | 实例只需声明差异部分，不必复制整份配置 |
| 环境变量作为最高优先级层 | 容器与临时调试需要不改文件就覆盖 |
| 路径解析集中、调用方禁拼路径 | "数据在哪"只能有一个答案 |
| 校验全量收集而非首错即停 | 配置错误成簇出现，一次报全效率最高 |
| 校验分级 error / warning | 安全相关的可疑项应提示但不必阻断启动 |
| 未知键判定复用 schema / 豁免前缀 / 消费者扫描，不自造第四份判据 | 判据一多必然漂移：`get` 说未知、`validate` 说没事，人不知道该信谁。所以只问三个既有真源，`difflib` 只负责「像哪个键」（§四） |
| 未知键先开 warning 档，baseline 清完再升 error | 存量实例本就有 schema 未登记的键；一上来 error 会让 `validate` 一片红、`set` 的写前校验连存量配置都拒写（§四） |
| 预设成组而非单点 | 部署形态的差异是成组的，换形态应该是换名字 |
| 内置默认必须无部署信息 | 默认值随仓库分发，带地址的默认值会被所有部署继承 |
| 服务定义由代码生成，不做手工文件 | 副本一旦存在，差异就搬进副本；让差异成为**参数**，副本才不可能跑偏（§7.2） |
| 配置类错误不按瞬时故障重试 | 重连只对"对端可达但暂时断开"有效；对"我少配了东西"只会把根因藏起来（§7.3） |
| `HOME` 与数据目录成对声明 | 数据目录默认从 `HOME` 推导；只改 `HOME` 会静默换库（§7.4） |
| 外部协作服务按需登记、可降级 | 不是每台机器都装了它，因此不能成为启动前提（§7.3） |
| 可选组件（牧笛）的安装 = **委派**，不内置 | 服务端在另一个仓库；内置即第二份真相（版本与参数迟早漂移）。框架只负责问一句 + 跑它的引导件 + 报状态（§7.3） |
| 可选组件缺失 ⇒ **WARN，不 FAIL** | 缺它不影响主通道 ⇒ 按 §7.5 的分级只能降级报告；升级为 FAIL 会把「可选」变成「必需」（§7.3 / §7.6） |
| 新建 Profile **默认不启用**牧笛 | 开箱即「未连接」是噪音；接入必须显式声明 —— 默认安静与「可发现」两者同时成立（§7.3） |
| 框架 CLI 补进 `~/.local/bin`（幂等 · 不接管用户文件 · PATH 只提示） | 补上「装了却找不到命令」与另两处全局入口（`flute` / `hermes`）的不对称；但便利设施**不接管用户文件**、**不改用户 shell rc**（§7.1） |
| 身份 ≠ 落点 ⇒ 告警后继续（root 直接拒绝）+ `--allow-foreign-home` 放行 | 落点从 `$HOME` 推、单元进**用户管理器** ⇒ 以谁跑就装到谁家：`sudo` 一跑会静默落到 `/root`（服务挂到 root 的用户管理器、登录侧看不到），事后表现为「装了却找不到服务」。默认语义不能变（`$HOME` 可重定向 = 隔离验证与容器部署的前提）⇒ 只「把错位显式说出来」并拦下**必然**错位的 root；CI / 容器用开关静默（§7.1 / §7.6） |
| 默认值只在代码里存一份，`CONFIG_SCHEMA` 不存值 | 第二份默认值 = 下一次漂移的种子；schema 只承载「无法从代码推导」的元数据（生效时机 / 可写角色 / 弃用）（§2.1） |
| 消费者由扫描生成，不进 schema | 人工登记行号必然漂移，而漂移的事实表比没有更危险；生成物 + CI diff 才能长期成立（§2.1） |
| 配置读取只走两个入口（`load_config_value` / `load_feature_flag`） | 入口对未声明路径 `raise` ⇒ 拼错的键名不会变成「另一个生效值」；`live` 语义由形态保证，不需要人手声明（§2.1 / §2.2） |
| 生效语义四态，`never` 必须存在 | 三态里没有位置表达「改了没用」，而死键客观存在；表达不了就只能写进备注，备注不进测试（§2.2） |
| 窗口是模型属性，`context_length` 默认 `None` | 把某个模型族的窗口当全局默认，换模型就错且无声；解析链 + 兜底告警比「看起来像真的」的默认值诚实（§2.3） |
| 有效阈值与声明阈值分开建模（`≤512K` 只上调到 0.70） | 半窗空闲就压缩 = 一次摘要调用 + 缓存前缀失效；只显示声明值会制造下一个双份真相（§2.3） |
| `writable_by` 是护栏，不是鉴权 | 同 UID 下 CLI 拦不住有意越权；价值在「误触被挡、越权留痕」。真正的边界在单元权限 / 审批引擎 / 工具层（§2.4） |
| 包 `__init__` 惰性再导出（PEP 562） | 「包被 import」不等于「装了它的依赖」：eager 门面让轻消费者（窗口解析 / 启动播报）被 `providers.adapters` 的 `httpx` 拖死 —— 2026-12-03 的 `ExecStartPost` 事故因此把**整个网关单元**判 failed（§7.2 / `docs/contracts/adapter-contract.md` §十二） |
| `ExecStartPost` 的解释器必须**可核验**（生成器对 ≠ 产物对） | 漂移只在**已装产物**上看得见（drop-in 参与合并）；判据委托生成器 `check-notify`、doctor 只报不修 —— 重读生成器一万次也发现不了「生成器早改对了」（§7.2 / §7.6） |

---

## 九、代码位置

- `src/shepherd/config_loader.py` — 五层合并、继承解析、环境变量覆盖
- `src/shepherd/config_schema.py` — 键的元数据（类型 / 生效时机 / 可写角色 / 弃用别名），**不存默认值**（§2.1）
- `src/shepherd/config_consumers.py` — 消费者扫描器（AST + 三个读入口；`get` 的 `refs`/`dead` 与事实表共用）
- `src/shepherd/config_validator.py` — 校验规则与错误分级
- `src/shepherd/profiles.py` — 命名预设
- `src/shepherd/profile_cli/` — 预设管理与维护命令（`get` 的事实组装在 `facts.py`，身份判据在 `filesystem.py`）
- `scripts/gen-config-table.py` — 生成 `docs/design/configuration-facts.md`（`--check` 供 CI）
- `src/shepherd/deploy/service_unit.py` — 服务定义生成器与安装入口（§7.2）
- `src/shepherd/deploy/profile_role.py` — `profile.yaml` 顶层 `role` 补齐（只补不覆盖，§7.1）
- `src/shepherd/paths.py` — 路径解析（唯一出口）
- `src/shepherd/providers/` — 供应商注册与解析（包 `__init__` 是惰性再导出门面）
- `src/shepherd/_lazy.py` — 模块级惰性再导出工厂（PEP 562；`providers` / `context` 两个门面共用，契约见 `docs/contracts/adapter-contract.md` §十二）
- `src/shepherd/providers/model_catalog.py` — 模型预设定单（**模型名的唯一真源**：安装器的候选菜单与默认项都从这里问，维护方式见 §7.1）
- `src/shepherd/skills/model-config-guide/SKILL.md` — agent-facing 模型/provider 配置速查（只列常用键与判据并指回本文，不复制全文；判据见 `tests/test_model_config_skill.py`）
- `deploy/systemd/` — 执行体单元模板与启动器；网关单元不在此处（由 `src/shepherd/deploy/service_unit.py` 生成，§7.2）

---

## 十、验证方式

```bash
# 配置加载与校验
python3 -m pytest tests/ -k "config or profile" -q

# 配置事实的读面（get 契约 / 来源层 / 死键 / 子树）
python3 -m shepherd.cli profile get muyangren model.context_length          # 524288 + L3
SHEPHERD_OVERRIDE_MODEL__CONTEXT_LENGTH=88888 \
    python3 -m shepherd.cli profile get muyangren model.context_length      # L4 覆盖，shadowed 里有 L3
python3 -m shepherd.cli profile get muyangren model                         # 子树
python3 -m shepherd.cli profile get muyangren no.such.key; echo $?          # 1（键不存在）
python3 -m shepherd.cli profile get chuyang model; echo $?                  # 3（有登记、无配置）
python3 -m shepherd.cli profile get muyangren --all --only-alive            # 脚本形态
python3 -m shepherd.cli profile list                                        # 三区：profiles / device dirs / orphans
python3 -m shepherd.cli profile registry rebuild --dry-run                  # 只打印计划，不写

# 事实表是构建产物：重新生成后必须零 diff（CI 同款）
python3 scripts/gen-config-table.py && git diff --exit-code docs/design/configuration-facts.md

# 供给：服务定义生成 / 漂移检测 / 启动自检
python3 -m pytest tests/test_service_unit.py -q          # 渲染确定性 / 幂等 / 失败分层 / 可重定向 / check-notify
python3 -m pytest tests/test_install_doctor_notify.py -q  # doctor D5b（系统解释器 / drop-in 覆盖 / 只读）
python3 -m pytest tests/test_import_laziness.py -q       # 导入边界：拦掉 httpx 后轻消费者仍可导入
python3 -m pytest tests/ -k "service or provision or startup" -q
python3 -m shepherd.deploy.service_unit check-notify --profile muyangren   # 已装单元：ExecStartPost 解释器漂移

# 一键安装（隔离环境跑法：HOME / SHEPHERD_HOME / --unit-dir 全部重定向）
HOME=/tmp/acc SHEPHERD_HOME=/tmp/acc/.shepherd bash scripts/install.sh \
    --profile demo --model <模型> --dir /tmp/acc/repo --unit-dir /tmp/acc/units --no-enable

# 管理员实例：一条命令建成 —— 写 role: platform-admin，单元名派生为 shepherd-listener.service
HOME=/tmp/acc-admin SHEPHERD_HOME=/tmp/acc-admin/.shepherd bash scripts/install.sh \
    --admin --profile demo --model <模型> --dir /tmp/acc-admin/repo \
    --unit-dir /tmp/acc-admin/units --no-enable
# 判据：exit 0；profile.yaml 含顶层 role: platform-admin；units/ 下只有 shepherd-listener.service；
#       原样重跑 ⇒ 单元 sha256 不变、role 不重复；另造一个 enabled 的 shepherd-<profile>.service
#       再跑 ⇒ 非零退出且报错含两个单元名

bash scripts/install.sh --dry-run --profile demo --model <模型> --dir /tmp/acc/repo   # 只印计划
bash scripts/install.sh --admin --skip-profile --dir /tmp/acc/repo                    # 互斥 ⇒ exit 2

# 零参数向导（零参数 + 有可读输入 ⇒ 三问向导；模型一问是**两级菜单**）：答案经 **fd 3** 注入
# 读取顺序 = 提问顺序：① 安装目录（九阶段之前）② 身份 ③ 提供商 ④ 模型（后三问都在 config 之后）
printf '\n\ntest-model\n' > /tmp/acc/answers.txt   # ③ 打不出提供商 ⇒ 当模型名直接采用（手输出口）
# 或走菜单：printf '\n\n1\n2\n' ⇒ ① 目录回车 ② 回车=管理员 ③ 第 1 家提供商 ④ 该家第 2 个模型
HOME=/tmp/acc SHEPHERD_HOME=/tmp/acc/.shepherd bash scripts/install.sh \
    --no-enable --unit-dir /tmp/acc/units 3< /tmp/acc/answers.txt
# 判据：exit 0；stdout 两行结果 ——「🧭 向导结果（安装目录）：安装目录=…」在 `1/9` 之前，
#       「🧭 向导结果（身份 / 模型）：身份=platform-admin（muyangren / 牧羊人） · 模型=test-model」
#       在 `5/9 config` 之后、`6/9 profile` 之前（一次问几个就报几个）；
#       产出与显式 --admin --model test-model --dir … 逐字一致（同 profile 目录名 / role 仅 1 行 /
#       同单元名 / 同 sha256）；原样重跑 sha 不变
# 菜单判据：每级都能「编号选 / 直接打字 / 0 手输」；回车取该级默认项；`0) 手动输入` 永远在；
#           默认项标出**来源**（框架目录推荐 / 你自己的偏好）且**标记不进取值**（落盘是纯模型名）；
#           框架**调不到**（解释器缺依赖 / 协议版本不认识）⇒ 警告**带原因**后手输，
#           框架明确说**没有**候选 ⇒ 另一句 —— 两种都不静默降级（「调不到」≠「没有」）
# 名单维护（§7.1）：改 `model_catalog.py` 的 CATALOG 后跑 `pytest tests/test_model_catalog.py -q`
#           （结构不变量：id 非空不重复 / 每组至多一条 recommended；默认项优先级；行协议）
# 不读 stdin 的判据：cat scripts/install.sh | bash -s -- --no-enable 3< answers.txt ⇒ 向导仍拿到答案
# 无终端降级（不挂起）：setsid -w bash scripts/install.sh </dev/null ⇒ 零参数 exit 2；
#                       有身份缺 --model ⇒ exit 2（用法错误，零落盘）
# enable 前置预检：模型 key（shared.env 或 profile.env 任一有值）/ 飞书凭据（同一 resolver）/
#         框架解释器（import shepherd）三项未过 ⇒ unit 落盘但不 enable（输出「缺哪项 + 补法」）；
#         填上值后重跑 ⇒ enable；--no-enable 仍不 enable
# （落盘级判据在 tests/test_install_wizard.py，用假 systemctl 记录调用 ⇒ 不碰真机用户级 systemd）

# 可选组件（牧笛 · A2A 消息总线）：收尾之后问一句，走**同一条 fd 3**（向导三答之后的下一行 = 回答；默认 N）
printf '\\n\\ntest-model\\ny\\n' > /tmp/acc/answers.txt      # 末行 y = 装；去掉/写 n = 不装
HOME=/tmp/acc SHEPHERD_HOME=/tmp/acc/.shepherd bash scripts/install.sh \\
    --dry-run --unit-dir /tmp/acc/units 3< /tmp/acc/answers.txt
# 判据（dry-run 只印计划）：答 y ⇒ 打印「将委派牧笛引导件: curl …」；答 n / 缺行 ⇒ 打印「已跳过」；
#        非交互（setsid -w … </dev/null）⇒ 不提问、不阻塞，只打印一行含安装命令的指引；退出码不变
# 委派 + 失败隔离（URL 打桩，无需网络；恒 exit 0 —— 桩非零也不改调用方退出码，并打印可重试命令）
SHEPHERD_FLUTE_INSTALL_URL=file:///tmp/acc/flute-stub.sh bash scripts/install.sh flute
# doctor 三态（各一行 `C5 牧笛`，均为 WARN/OK，**无 FAIL**）：
#   platforms 无 flute ⇒ WARN 未部署；端点不通 ⇒ WARN 不可达；端点通 ⇒ OK
# （判据在 tests/test_install_flute.py 与 tests/test_install_doctor.py 的 C5 组）

# CLI 入口（装完敲得到 shepherd）：与收尾同一份实现 ⇒ 可用子命令单独跑
HOME=/tmp/acc SHEPHERD_HOME=/tmp/acc/.shepherd bash scripts/install.sh link --dir /tmp/acc/repo
# 判据：exit 0；/tmp/acc/.local/bin/shepherd → /tmp/acc/repo/.venv/bin/shepherd（软链）；
#       原样重跑只重指、不留第二份；目标已存在且非本安装器的软链 ⇒ 只告警「不覆盖」；
#       目录不在 $PATH ⇒ 打印 export 行 + 该落到哪个 rc（且不创建 rc 文件）；
#       落点里没有 .venv/bin/shepherd ⇒ 明确跳过、不落悬空软链
# 九阶段侧：--no-link ⇒ 九阶段照跑完（complete 标记仍在）但一个软链都不落；--dry-run ⇒ 只印计划
# doctor 侧：B5 CLI 入口（command -v shepherd）⇒ 取不到 = WARN + 同源修正命令（非 FAIL）
# （判据在 tests/test_install_link.py 与 tests/test_install_doctor.py 的 B5 组）

# 身份与落点守卫（`sudo` 一跑不许静默装到 /root）：HOME 被改写（sudo / CI / worker）⇒ 告警后继续
env -u SHEPHERD_HOME HOME=/tmp/acc-foreign bash scripts/install.sh \
    --admin --no-enable --dry-run --dir /tmp/acc-foreign/repo
# 判据：exit 0；stderr 打印「身份与落点不一致」+ 后果 + 一行可复制的 `env HOME=<登录 home> …`；
#       落点**仍按 $HOME**（消息与计划里的数据/单元目录都在 $HOME 下）；dry-run 零落盘
env -u SHEPHERD_HOME HOME=/tmp/acc-foreign bash scripts/install.sh \
    --allow-foreign-home --admin --no-enable --dry-run --dir /tmp/acc-foreign/repo
# 判据：同一条命令只**多一个开关** ⇒ 静默（无告警、无拒绝）
# root 身份 ⇒ 拒绝（用 PATH 前置的假 `id` 造态，无需真提权；本机 `unshare -r` 不可用 ⇒
# 这也是用例造「root 身份」一态的唯一手法）
PATH=/tmp/fakebin:$PATH HOME=/tmp/acc-foreign bash scripts/install.sh --admin --no-enable
# 判据：exit 2；打印后果 + 两条可复制出路（`sudo -u <用户> -H …` / 同一条命令加
#       `--allow-foreign-home`）；零落盘（一个目录都不落）
# doctor 同源判据（一行 `A7 身份与落点`，WARN 级 · **永不 FAIL**）：不一致 / root ⇒ WARN；
#   一致 / 判不出登录 home / `--allow-foreign-home` ⇒ OK
# （判据在 tests/test_install_identity.py 的守卫组与 tests/test_install_doctor.py 的 A7 组）

# 扩展（壳 / 垂类）装进实例：契约校验 → 落目录 → 记账（extensions.json）
HOME=/tmp/acc SHEPHERD_HOME=/tmp/acc/.shepherd bash scripts/install.sh \
    extensions install web --from /tmp/acc/src/shepherd-web
# 判据：exit 0；$SHEPHERD_HOME/extensions/web 有内容且**不含** .git（除 --with-git）；
#       extensions.json 一条记录（name / kind=shell / version / source / commit / sha256 / installed_at）；
#       原样重跑 ⇒ 「无变化（同来源同提交，跳过）」且目录与 json 都不变（installed_at 不刷新）
HOME=/tmp/acc SHEPHERD_HOME=/tmp/acc/.shepherd bash scripts/install.sh extensions list
# 判据：一项一行（name / kind / version / commit）；未装任何扩展 ⇒ 「未安装任何扩展」+ exit 0
HOME=/tmp/acc SHEPHERD_HOME=/tmp/acc/.shepherd bash scripts/install.sh extensions remove web
# 判据：目录消失、extensions.json 无残留；$SHEPHERD_HOME/data/ 与扩展目录内 data/ 不受影响
# 失败要分清（**落盘之前**退出，已装内容一个字节不动）：来源不存在 / 契约文件缺失 / api_version
#   不匹配 / --ref 与来源不一致 ⇒ exit 2；目标已存在且版本不同（不带 --force）⇒ exit 3
# 单元联动：$SHEPHERD_HOME/extensions/web 存在 ⇒ 生成的 unit 里 `grep WEB_UI_DIR` 落在
#   $SHEPHERD_HOME/extensions/web；extensions/game ⇒ SHEPHERD_VERTICAL 同源；显式
#   --web-ui-dir / --vertical / 环境变量永远优先（不覆盖用户配置），生成后打印实际写入的路径
# doctor 侧：D6 部署路径 —— ExecStart / WorkingDirectory / WEB_UI_DIR / SHEPHERD_VERTICAL 落在
#   $SHEPHERD_HOME 之外 ⇒ WARN（**非 FAIL**）+ 一条可复制的重渲染 unit / 装扩展命令；落在实例内 ⇒ OK
# （判据在 tests/test_install_extensions.py 与 tests/test_install_doctor.py 的 D6 组）
# doctor 侧：D8 部署与仓库 —— unit 的 `python <脚本>` 向上找最近的 .git ⇒ 部署目录，与源仓库比 HEAD：
#   bash scripts/install.sh doctor            # 一致 ⇒ OK「同版本/就是本检出」；不同 ⇒ WARN 两个短 sha
#   bash scripts/install.sh doctor --repo <源仓库>   # 源仓库不在默认落点时显式给
# # 判据：WARN 行含「落后 N 个提交（部署 a ≠ 仓库 b）—— 重启不会生效」+ fetch / merge --ff-only 修法；
#   部署目录非 git ⇒ WARN「无版本信息」；退出码恒 0（只 WARN），且 doctor 不 fetch / 不 merge / 不改 unit
# （判据在 tests/test_install_doctor_deploy_sync.py，用例自己 clone 出「独立副本」）

# 全量
python3 -m pytest tests/ -q

# 隔离自检：跑测试不该动开发者家目录的 .shepherd（前后指纹对比，见 §三）
find ~/.shepherd -printf '%T@ %s %p\n' | sort > /tmp/before.txt
python3 -m pytest tests/ -q
find ~/.shepherd -printf '%T@ %s %p\n' | sort > /tmp/after.txt
diff /tmp/before.txt /tmp/after.txt   # 应无输出
```

手工路径：不提供任何配置文件 → 框架应能用内置默认启动；在实例配置里覆盖一个键 → 该键生效而其余保持默认；给一个必填字段留空 → 校验应报错并一次性列出全部问题；用环境变量覆盖 → 应优先于所有文件层。

供给路径（§七）：按同一份参数生成两次服务定义 → 逐字相同；手工改动已安装定义 → 漂移检测应报出；把数据目录指到一个不存在的路径 → 启动应显式失败而不是新建空库；外部协作服务不可达 → 应降级并照常服务主通道。

---

## 十一、已知限制

- **深合并对列表不友好**：列表通常是整体替换而非合并，覆盖列表类配置时需要提供完整列表
- **环境变量层最难排查**：优先级最高、却最不显眼——线上行为异常时容易被忽略
- **预设与原始配置可能分叉**：预设是快照式组合，配置结构演进后需要同步更新预设
- **校验规则是手写的**：新增配置键时若不补校验，会以 warning/静默的方式漏过
- **`HOME` 派生路径是隐式契约**：任何一处依赖 `HOME` 推导默认值的代码，都会在 `HOME` 改变时静默改变落点（§7.4）；新增依赖 `HOME` 的默认值必须同时进启动自检
- **身份与落点守卫只覆盖安装主流程**：`doctor` 用同源判据只读报 `A7`（WARN）；`link` / `flute` 两个子命令**不跑守卫** —— 前者只在 `$HOME/.local/bin` 落一个软链、后者委派另一个仓库的引导件，都不落安装树（不产生「服务挂错用户管理器」这一后果）。以 root 跑这两个子命令仍会落在 `/root` 下，属已知且有意
- **服务定义生成器需与机制同步**：生成器渲染的是"当前版本的服务定义形态"，机制变化（如新增必需环境变量）时必须同批更新，否则旧定义会被漂移检测判为"期望值之外"
- **单元名只认一种管理员角色**：`role` 派生目前只识别 `platform-admin`（⇒ `shepherd-listener.service`），`skill-admin` 与其余取值一律普通命名；新增管理员类角色时必须同批扩展派生规则，否则「一眼可辨」会悄悄失效
- **`--admin` 只声明角色**：它写 `role: platform-admin`（管理身份），**不含** `developer_mode`（改代码的开关）——两者正交，需要开发者模式时在 `profile.yaml` 显式声明
