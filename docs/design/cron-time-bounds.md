# Cron 时间上限与可配置 max_runs 上限（0.8.2 · #521）

> **一句话**：定时任务的上限从「只有次数一个维度、且是模块常量」变成「**次数 + 日期**两个维度，先到先停」——新增任务级的**时间上限** `until`（到期停用、`stop_reason='expired'`、通知归属），并把 Agent 侧的 `max_runs` 硬上限从常量 `60` 改为可配置键 `tools.cron.max_runs_limit`（默认仍 60）。
>
> **面向读者**：改 cron 调度与额度（`src/shepherd/cron/`）、Agent 侧 `cron` 工具边界（`src/shepherd/tools/cron_tool.py`）、`shepherd cron` 子命令（`src/shepherd/cli.py`）、cron 通知（`src/shepherd/cron/delivery.py`）、配置键（`src/shepherd/config_loader.py`、`src/shepherd/config_schema.py`）的贡献者。
>
> **前置阅读**：[定时与自主调度](scheduling.md) §9.1（执行额度与续期 · #120）、[配置与实例管理](configuration.md) §2.1–§2.4（配置键的事实模型 / 生效语义 / 权限边界）、[审批与风险分级](approval.md) §4。
>
> 状态：**已落地（M1–M3）** —— 设计于 0.8.2 拍板并沉淀为本文；实现拆 M1（字段 + 配置上限）/ M2（调度停止 + 通知）/ M3（`renew` / `revoke` / CLI / 展示面 + 文档），M1–M3 均已合入。

---

## 零、结论（TL;DR）

1. **时间上限字段名 `until`** —— 工具参数、CLI 选项、`cron_jobs` 列名、`cron show` 字段是**同一个词**，不留别名。不叫 `expires_at`：本仓这个词已有三种互不相同的表示（`cron_lease.expires_at` 是 epoch 浮点、`approval_grants.expires_at` 是本地时间文本、API 侧是 `expires_at_ms` 整数），再挂第四种含义只会让读者猜；也不叫 `stop_at`：它描述的是「什么时候停」而「为什么停」是 `stop_reason`，两处要各解释一遍。`until` 是操作者自己的说法（「跑到 2027-03-31 为止」），也是 `session_search` 已有的「含端点时间上界」用词。
2. **存储形态**：`cron_jobs.until TEXT`，值为**归一化后的服务器本地时间** `YYYY-MM-DD HH:MM:SS`（与 `next_run_at` / `last_run_at` / `created_at` 同一个 `_TS_FMT` 口径）；`NULL` = 不限期。不是 epoch、不是 UTC —— 行内比较保持现行那种字符串比较，不引入第二种时间基准。
3. **输入形态**：日期（`2027-03-31`）⇒ 当天 `23:59:59`；`YYYY-MM-DD HH:MM` ⇒ 该分钟 `:59`；`YYYY-MM-DD HH:MM:SS` 原样（`T` 分隔等价）。与 `src/shepherd/tools/session_search.py` 的 `until` 同一套「含端点」语义。**不接受**带时区偏移的写法、**不接受**相对词（`today` / `3d`）。
4. **边界含端点**：`now <= until` 允许运行；`now > until` 到期。**逾期槽位不补跑** —— 日期是硬停（授权窗口），不是配额。
5. **`max_runs` 上限走配置**：新键 `tools.cron.max_runs_limit`，默认 **60**（值只在 `config_loader.DEFAULT_CONFIG` 里写一次，不再保留 Python 常量副本），取值 **1..10000**，`reload: live`、`writable_by: human`；`create` / `update` / `renew kind=extend` 三处共用同一个读取点。
6. **到期语义**：`status='disabled'` + `stop_reason='expired'`；**保留** job id、`run_count`、`cron_run_log` 运行历史、`cron_grants` 审批链、`cron_job_audit`；通知归属（与 `max_runs_exhausted` 同一条投递链、同一终态 `final_status=cancelled`）。
7. **先到先停**：两个上限并存时，**被触达的时刻早者**决定 `stop_reason`（次数上限被触达的时刻 = 该轮完成时刻；日期上限被触达的时刻 = `until`）；并列（含「恰好跑在 `until` 这一秒」）⇒ 次数上限胜 —— 因为 `until` 是含端点的。
8. **`update` 只收紧，`renew` 才放宽**：Agent 侧 `update` 只能把 `until` 提前或首次设置，不能推后、不能清除（对称于 `max_runs` 只能下调）；推后走既有 P0 续期链路的新种类 `kind=until`（`action='cron.renew'`、`UNIQUE(job_id, request_id)` 幂等、可 `revoke` 重算）。
9. **迁移**：runtime.db 迁移 `038_cron_time_bounds.sql`（`cron_jobs` 两列 + `cron_grants` 两列 + 一个索引，**无回填**），`cron/storage.py::ensure_schema()` 同步自愈。旧库、旧任务零改动：没有 `until` 的任务照旧不限期。无 flow.db 迁移、无 HTTP 契约变更、无新依赖、不新增 ADR（决策记在本文）。

---

## 一、问题（#521 现状与量测）

### 1.1 现状：上限只有「次数」一个维度，而且写死在模块里

按 `main` 的代码事实（逐条可指认）：

- **上限是常量**：`src/shepherd/tools/cron_tool.py` 的 `MAX_RUNS_LIMIT = 60` 在三处当硬上界用 —— `_check_limits`（`create`）、`_update`（`max_runs` 不得超上限）、`_renew`（`kind=extend` 的 `add_runs`）。没有配置键能覆盖它。
- **没有时间维度**：`cron_jobs` 没有任何 `until` / `expires_at` / `stop_at` 字段（`src/shepherd/cron/storage.py::_CRON_JOBS_DDL` 与 `migrations/010 + 017 + 018 + 019 + migrations-runtime/036` 列全了也没有）。模板侧唯一的日期是持久排班的 `cron_grants.review_at` —— 它只驱动 `cron/limits.py::review_due` 的 `(review due)` 标记，**不停止任何东西**。
- **`stop_reason` 是两值闭集**：`max_runs_exhausted` / `grant_revoked`（`cron/limits.py::STOP_MAX_RUNS` / `STOP_GRANT_REVOKED`），没有「到期」。
- **续期的两种形状都不合适**：`kind=extend` 每次 `add_runs ≤ 60`（同样被那个常量卡住），`kind=persistent` 把 `max_runs` 置 `NULL` —— 把「次数上限」整个拿掉，而不是换成「跑到某天为止」。

### 1.2 被卡住的两条路（#521 报告）

一条 `agent` 任务的节律是 `0 9,13,17 * * *`（3 次/天），它的寿命天然由**日期**描述（「这个项目做完为止」），但框架里只能表达成：

- **60 次**：约 20 天就到期（#521 的实测是排到 `2027-01-14`），之后要么每 ~20 天由人批一张 `kind=extend` 的 P0 卡（每次 ≤ 60 次，一次批不出更多余量），要么
- **`kind=persistent`**：把上限整个取消，再挂一个 `review_days=30` 的**提醒** —— 那是复查提醒，不是停止条件。

结果：要么用审批卡换时间，要么用「永不停止」换省事；「跑到 2027-03-31 为止」这句话无法表达。

### 1.3 根因

1. 上限模型只有一维（次数），时间维度缺席；
2. 上限阈值是**代码里的派生常量**，不是「操作者可以拍的数字」—— 与 `configuration.md` §2.1 的既定口径相反（可调的阈值走配置键，默认值进 `DEFAULT_CONFIG`，改阈值不必改代码、不必重启）。

这两条各自独立，所以拆成两件事落地：日期上限（`until`）与可配置的次数上限（`tools.cron.max_runs_limit`），后者不依赖前者。

---

## 二、时间上限字段 `until`

### 2.1 语义

`until` 是一个任务的**授权窗口右端点**：任务的自动触发只在 `now <= until` 时被允许；过了这个点，任务以 `stop_reason='expired'` 停用（§四）。

它**不是**：

- 不是「最后一轮的触发时刻」—— 不要求 `until` 与表达式对齐；最后一个被允许的槽位是「`next_run_at <= until` 中最大的那个」，由现有 `croniter` 计算得出，不需要新算法；
- 不是提醒（那是 `cron_grants.review_at` 的职责）；
- 不是配额（次数是配额，日期是窗口）。

### 2.2 存储形态

- 列：`cron_jobs.until TEXT`（可空）。有效值永远是归一化后的 `YYYY-MM-DD HH:MM:SS`（`cron/storage.py::_TS_FMT`，服务器本地时间，与 `next_run_at` / `last_run_at` / `exhaustion_notified_at` 同基准）。
- 基线列：`cron_jobs.base_until TEXT`（可空）。与 `base_max_runs` 同一角色 —— 创建 / `update` 写下的基线，`renew` 只动 `until`，`revoke` 据基线重算（§五 5.4）。
- `NULL` = **不限期**。这是旧任务与旧库的默认状态，**不做任何回填**。

为什么是本地时间文本、不是 epoch：

- cron 模块所有时间比较都是同一张表内的字符串比较（`next_run_at <= ?`），并且 `croniter` 按服务器本地时钟推下一次触发；
- 存 UTC 或 epoch 会在这张表里制造**第二个时间基准**，每个读点都要换算一次，早晚有一处漏换 —— 那正是本仓一直在消灭的漂移。

### 2.3 输入形态与归一化

一个函数（建议 `src/shepherd/cron/time_bounds.py::normalize_until`）负责把用户输入归一化为存储值；语义与 `session_search` 的 `until` 对齐（含端点）：

| 输入 | 归一化结果 | 说明 |
|---|---|---|
| `2027-03-31` | `2027-03-31 23:59:59` | 只给日期 ⇒ 当天末尾（含端点）。「跑到 3 月 31 日为止」= 3 月 31 日那一天还能跑 |
| `2027-03-31 18:00` | `2027-03-31 18:00:59` | 分钟粒度 ⇒ 该分钟末尾（与 `session_search` 的 `HH:MM` 一致） |
| `2027-03-31 18:00:00` | `2027-03-31 18:00:00` | 原样 |
| `2027-03-31T18:00:00` | `2027-03-31 18:00:00` | `T` 分隔等价（与 `session_search` 一致） |

**拒绝**（`until_invalid`，明确报错、不落库）：

- 相对词（`today` / `yesterday` / `3d` / `12h`）：值为**绝对期限**，会在审批卡的等待期、进程重启之后被再次读取；相对写法需要一个解析锚点，让「这条任务哪天停」取决于打命令那一刻，排障时读不出来。相对写法要的话留到后续（§十 未采纳）。
- 带时区偏移 / `Z`（`2027-03-31T18:00:00Z`、`+08:00`）：见 2.5。
- 不存在的日期（`2026-02-30`）、只有时间没有日期、其它格式。

**范围校验**（不落库）：
- 创建 / `update` / `renew` 给出的归一化值必须 **> 当前时间** ⇒ 否则 `until_in_past`。要「立刻停」用 `cron disable`，不要写一个已经过去的期限来冒充停用（两者 `stop_reason` 不同：人停用是 `NULL`，到期是 `expired`）。

### 2.4 含端点（inclusive）边界

- **运行许可**：任务被调度周期发现到期（`next_run_at <= now`）并占位的那一刻，只要 `now <= until` 就照常执行 —— 恰好落在 `until` 那一秒的槽位/运行是允许的。
- **到期**：`now > until` 即到期（比较用字符串，`until < _fmt(now)`）。
- **不补跑**：若某个**已在窗口内**的槽位（`next_run_at <= until`）因为调度器停机而错过，恢复时 `now` 已经 `> until` ⇒ 该槽位**不补跑**，任务直接以 `expired` 停用。理由：`until` 表达的是「到某个时刻为止可以跑」，过了这个时刻再跑就违背了它的字面意思；同时这是 fail-closed 的方向（不因停机把已关闭的窗口重新打开）。与 `scheduling.md` §十五「逾期任务只补跑一次」的既有取舍不冲突：那条说的是**没有**时间上限的任务。

### 2.5 时区

- **一个基准**：全部按**服务器本地朴素时间**解释与比较（`cron/storage.py::_now()` → `datetime.now()`，`_TS_FMT`），与 cron 表达式（`0 9 * * *` = 本地 9 点）同一坐标系。任务是「本地墙上时钟的节律」，它的右端点也用同一把尺。
- **不接受偏移量**：输入带 `+08:00` / `Z` 一律 `until_invalid` —— 不假装能跨时区换算（本仓没有任何一处做 tz 换算，局部实现一个只会引入不一致）。
- **已知限制**（写进 §十）：改服务器时区 ⇒ 存量 `until` 的字面墙上时间不变，实际到期瞬间随之平移；夏令时重复的那一小时里 `until` 指向哪一个实例是平台默认（不区分）。这两条与 cron 表达式本身的限制同源，不额外兜。

---

## 三、可配置的次数上限 `tools.cron.max_runs_limit`

### 3.1 键名

**`tools.cron.max_runs_limit`**

- 归属 `tools.*` 命名空间：它约束的是**工具层的边界**（`tools/cron_tool.py` 的边界 4），不是调度器行为（人用 CLI 创建任务时从来不受 60 约束，今后也不受 —— 人就是批准方，见 3.5）。同族先例：`tools.file_read.direct_max_bytes`（`tools/<工具名>.<阈值>`）。
- 不选 `cron.*`：仓里没有 `cron.*` 命名空间，也不该为一个阈值新开一个（见 `configuration.md` §2.1 的命名空间划分）。
- 不选 `deployment.cron.*`：`deployment.*` 装的是**部署形态开关**（`deployment.cron_enabled`），不是 Agent 侧边界的阈值。

### 3.2 默认值与取值范围

| 项 | 值 | 依据 |
|---|---|---|
| 默认 | `60` | 与现行常量 `MAX_RUNS_LIMIT` 一致 —— 缺省行为的字节级不回归 |
| 类型 | `int` | 次数 |
| 范围 | `1 ≤ v ≤ 10000` | 下限 1 = 一次都不许等于禁用（禁用用 `disable`）；上限 10000 = 粗粒度防呆（`600` 写成 `6000` 这种手误拦住），同时仍覆盖现实节律 —— 每天 3 次跑 9 年，或每分钟一次跑 7 天。**这是 schema 防呆，不是安全边界** |
| `reload` | `live` | 每次工具调用现读（`config_loader.load_config_value`，不缓存）⇒ 改 `profile.yaml` 即生效，不必重启网关 |
| `writable_by` | `human` | 提升自己的持续执行额度 = 自己续期，必须是人拍的数字（与 `tools.file_read.*` 同档；写路径护栏见 `configuration.md` §2.4） |

- 默认值只写在 `config_loader.DEFAULT_CONFIG`（`"tools": {"cron": {"max_runs_limit": 60}}`）；`config_schema.py` 只登记元数据（`type` / `min` / `max` / `reload` / `writable_by` / `note`），**不存 `default`**（`test_config_schema.py` 对此有断言）。
- 因此 `tools/cron_tool.py` 里**不再保留 `MAX_RUNS_LIMIT` 常量**（避免默认值两处写、迟早漂移）。测试里引用上限的地方改读 `cron_tool.max_runs_limit()`（3.4）。
- **Profile 可覆盖**：`tools.cron.max_runs_limit` 与其它工具阈值一样支持 Profile 层覆盖（`load_config_value` 的实例层 → Profile 层），按 profile 灰度。

### 3.3 消费者与判定

一个读取点，三处调用：

| 调用点 | 位置（`tools/cron_tool.py`） | 判定 |
|---|---|---|
| `create` | `_check_limits` | `max_runs` 必填且 `1 ≤ max_runs ≤ limit`，否则 `max_runs_out_of_range`（报文里的 `limit=` 就是**生效值**） |
| `update` | `_update` | `1 ≤ max_runs ≤ limit`；另加既有「只能下调」规则（`max_runs_raise_denied`） |
| `renew kind=extend` | `_renew` | `1 ≤ add_runs ≤ limit`，否则 `add_runs_out_of_range` |

- 三个边界都是**同一个上限**：一次额度操作（创建时的额度、单次续期追加的额度）都不超过这个数。要更大的总量就分批批（每次一张卡、一条 `cron_grants`），审计链上一条不少。
- 建议实现：

```python
def max_runs_limit() -> int:
    """当前生效的 Agent 侧 max_runs 上限（现读配置，不缓存）。"""
    try:
        value = load_config_value(CRON_MAX_RUNS_LIMIT_KEY)  # "tools.cron.max_runs_limit"
    except Exception as exc:           # 配置层整体不可用（YAML 损坏等）
        logger.warning("cron cap: 配置层读取失败，退回内置默认 · %s", exc)
        return int(DEFAULT_CONFIG["tools"]["cron"]["max_runs_limit"])
    return _validated_limit(value)     # 非 int / 越界 ⇒ 抛出明确错误（不静默换数）
```

### 3.4 失败语义

- **配置层整体读不到**（YAML 损坏、文件权限）⇒ 退回内置默认 60 并 `logger.warning`（同 `tools/read_file.py::_read_limits` 的取舍：配置坏了不该让工具连文件都读不了）。
- **值是手改出来的非法值**（非整数 / `0` / 负数 / `>10000`）⇒ **明确报错**（`status="rejected"`, `code="config_invalid"`，报文点名键名与非法值），**不静默换成 60**。理由见 `config_loader.load_config_value` 的契约：默默换一个数，实际生效的就是另一个数，正是要消灭的静默失败。正常写入路径上这种值写不进去（`profile_cli set` 按 `config_schema` 的 `min/max/type` 拦下）。
- 拒绝报文里回显**生效上限**（`limit=<n>`）—— 报错要能回答「凭什么是这个数」。

### 3.5 边界与不动的东西

- **旧任务不受影响**：现存的 `max_runs`（含已批准的 `extend` / `persistent`）**不因上限调低而被追溯裁剪**；上限只约束「新的额度操作」。降上限不是收回已批准的东西（收回要走 `revoke`，那条路径已经有）。
- **人不受这个上限约束**：`shepherd cron create --max-runs` / `shepherd cron renew --add-runs` 是 CLI（人即批准方），今天没有 60 这个上限，今后也不加。这一点必须在文档与拒绝报文里说清，否则「我批了 600 次却还在报上限」会变成一个假 bug。
- **审计**：配置键的写入走既有配置写路径（`writable_by="human"` 护栏 + 配置文件层级审计）。此外，Agent 侧 `create` 的 `(created)` 审计行在 `max_runs` **超过内置默认 60** 时追加 `/max_runs_limit=<生效上限>` 段，使审计链能回答「这条 600 次的任务为什么当年被放行」。
- **`timeout_seconds` 的上限（1800）不动**：本次只动 `max_runs`；`TIMEOUT_LIMIT` 留作常量，单独议题。

---

## 四、调度器判定与停止语义

### 4.1 单一谓词

```
expired(job, now)  ⇔  job.until IS NOT NULL  AND  until < _fmt(now)      # 即 now > until
```

三个判断点都用这一个谓词（不要在别处再写一遍 `now >= until`）。

### 4.2 三个判断点（缺一不可）

| 判断点 | 位置 | 作用 |
|---|---|---|
| **① 扫除** | `CronScheduler.tick()` 里、`_cleanup_zombies()` 之后、`_execute_due_jobs()` 之前，新方法 `_expire_jobs(now)` | 把**已经过了 `until` 的 active 任务**停掉并通知 —— 不等它下一个槽位（否则 `until=03-31` 的任务要等到 04-01 09:00 才会被发现，期间 `cron list` 里看着还是 active） |
| **② 占位守卫** | `_claim_job` 的 SQL | `UPDATE cron_jobs SET ... WHERE id = ? AND status = 'active' AND running_since IS NULL AND (until IS NULL OR until >= ?)` —— 到期即**占不到位**，数据库层原子判定，不靠应用层时序（与既有占位模式一致） |
| **③ 收尾** | `_finish_job` | 本轮跑完时重算控制态：若 `completed_at > until` ⇒ `disabled` + `stop_reason='expired'`（覆盖「开跑时还在窗口内、跑完已经越界」） |

扫除（①）的查询：

```sql
SELECT * FROM cron_jobs
 WHERE status = 'active' AND until IS NOT NULL AND until < ?
   AND running_since IS NULL
```

- **全局、不按 owner 过滤**（与 `_cleanup_zombies` 同款：租约是全库唯一的，只有持租约的实例执行；停用不是执行，不涉及替别人跑东西）。被停任务的通知走**该任务自己的**投递目标与归属凭据（`cron/delivery.py::resolve_delivery_target` + 既有 owner-scoped 投递凭据），不越界。
- **跳过 `running_since IS NOT NULL`**：正在跑的那一轮不打断、不抢控制态（4.5）。
- 命中一条就写一条审计：`record_job_audit(job_id, changed_by="system:cron", field="status", old_value="active", new_value="disabled", reason="until reached · 到期停用 until=<until>")`。扫除是一条没有 run 的状态迁移，`cron_run_log` 里没有它的证据 —— 审计行是它唯一的痕迹。（`_finish_job` 的自动停用今天不写审计行，因为那一轮有 run 日志；扫除没有。）

### 4.3 先到先停与优先级

两个上限并存时，比较**被触达的时刻**，早者决定 `stop_reason`：

| 情形 | `stop_reason` |
|---|---|
| 只到次数（`completed_at <= until` 或没有 `until`）且 `run_count >= max_runs` | `max_runs_exhausted` |
| 日期先到（`until < completed_at` 或扫除命中，且次数未到） | `expired` |
| 两者在同一刻（`until == completed_at`，或扫除时两者都已满足） | `max_runs_exhausted`（`until` 含端点 ⇒ 这一秒的运算是被允许的，是次数把它停下的） |
| 人撤销批准后重算已到上限 | `grant_revoked`（现行逻辑不动） |
| 人手动停用 | `NULL`（沿用现状：手动停用不带原因） |

`_finish_job` 的动作顺序（在现有 `exhausted` 判定之前先算 `expired`）：

```python
expired_now = bool(job.get("until")) and completed_at > str(job.get("until"))
if expired_now:
    control, stop_reason = "disabled", _limits.STOP_EXPIRED
elif exhausted:
    control, stop_reason = "disabled", _limits.STOP_MAX_RUNS
elif <既有失败计数分支>:
    ...
```

### 4.4 停止语义（与 `max_runs_exhausted` 同语义）

- `status = 'disabled'`、`stop_reason = 'expired'`（`cron/limits.py` 新增 `STOP_EXPIRED = "expired"`，`stop_reason` 闭集变成 `{NULL, max_runs_exhausted, grant_revoked, expired}`）。
- **保留**：`id`、`name`、`run_count`、`cron_run_log`（历史轮次）、`cron_grants`（审批链）、`cron_job_audit`（变更审计）、`cron_story_bindings`（Story 绑定）。停用是控制态迁移，不是删除；要删是 `cron remove`（走审批）。
- **不自动续期、不自动重建**；恢复的路径只有两条：人 `cron renew --kind until --until <更晚>`（有审批记录）或人 `cron update --until <更晚>`（有人工审计）。
- 到期**不影响 `cron run-once`**：人工显式触发对 disabled / suspended 任务本来就允许（`run_job_once` 只认 `running_since IS NULL`），到期任务同样 —— 人按下去就跑，跑完仍是 disabled。

### 4.5 正在跑的那一轮

- 占位守卫在**开跑前**判定 ⇒ 已经开跑的一轮不再被 `until` 打断（授权在占位那一刻给出，中途不撤回；中途打断会让 `cron_run_log` 留一条半截记录）。
- 它跑完之后由 `_finish_job`（③）收尾：`completed_at > until` ⇒ 停用 `expired` 并通知（§4.6）。
- 一轮跑完之后算出的 `next_run_at` 若已经 `> until`，**不在收尾时提前停用**：控制态只在「到期」这一个时刻翻转（4.2 ①），这样「什么时候停」只有一个定义，不会出现「离到期还有两周但已经 disabled」的困惑。槽位本身无害 —— 到点时 ② 不会放行，且 ① 早已把它停掉。

### 4.6 通知

复制 `#120` 耗尽通知的三件套，落在 `cron/delivery.py`：

- 文案：`build_expired_notice(job, *, until, run_count, max_runs)` —— 说明**为什么停**（`stop_reason=expired`）、**停在哪一刻**（`until`）、**已执行多少**（`run_count/max_runs`），并给出两条人走的路（`cron renew <job> --kind until --until <…> --reason "…"` / `cron update <job> --until <…>`）与审批轨迹入口（`cron grants <job>`）。
- 投递：`notify_expired` / `notify_expired_now` 走既有统一入口 `_hub_deliver`，`status="expired"`、`final_status="cancelled"`、`subject_marker=f"limit-expired-{until}"`、`detail=f"until={until} run_count={run_count} max_runs={max_runs}"`。
- **一次**：通知挂在**状态迁移**上（`rowcount == 1` 的那次才是赢家，扫除与收尾两条路径共用这个判据），同一 `until` 的终态通知幂等。
- **不做到期前提醒**：`cron_grants.review_at` 已经把「人该复查了」这件事管了（`review_due`）；再加一层倒计时提醒是噪声源（§十 未采纳）。

---

## 五、`update` / `renew` / `revoke`

### 5.1 `update`：Agent 只收紧，人可放宽

| 主体 | 能做什么 | 拒绝 |
|---|---|---|
| Agent（`cron` 工具 `action=update`） | 设置 `until`（原来没有时）／把 `until` **提前**（`new <= current`） | 推后（`new > current`）⇒ `until_raise_denied`；清除（空值）⇒ `until_clear_denied` |
| 人（`shepherd cron update --until … / --clear-until`） | 任意未来的值：推后、提前、清除 | 过去的值 ⇒ `until_in_past`；不给 `--reason` ⇒ 既有必填校验 |

- 写入口径与 `max_runs` 对齐：`update` 同时写 `until` 与 `base_until`（正如 `max_runs` 同时写 `max_runs` 与 `base_max_runs`）。已生效的 `kind=until` 批准仍留在 `cron_grants` 轨迹里，但不再抬高上限（`base_until` 已被改写）—— 与 `max_runs` 的既有口径一致。
- 收紧到「早于当前 `next_run_at`」是允许的：任务保持 active 直到到期那一刻被扫除停掉，期间不会再跑（② 挡住）。
- `until` 变化走既有审计循环（`record_job_audit(field="until", old_value, new_value, reason)`），不需要额外代码。
- `UPDATABLE_FIELDS` 加 `"until"`；`update_job` 校验归一化与 `> now`（防御性：工具层已经校过，调度层再校一次，与 `schedule` 同款双保险）。

### 5.2 `renew kind=until`：推后日期要人批

- 新批准种类 `GRANT_UNTIL = "until"`（`cron/limits.py::GRANT_KINDS` 变成 `("extend", "persistent", "until")`）。
- 请求形状：`cron(action='renew', job_id=…, kind='until', until='2027-06-30', review_days=30, request_id=…)`；CLI：`shepherd cron renew <job> --kind until --until 2027-06-30 --review-days 30 --reason "…"`。
- **前置条件**（不满足 ⇒ 拒绝、不落 grant）：
  - 任务必须**已有** `until`（没有就无从「续」；要加时间上限用 `update`，那是收紧）；
  - `new_until > current until`（严格更晚；等于不算续期）且 `new_until > now`（`until_in_past`）。
- **审批**：复用既有链路，不新造 —— `action='cron.renew'`（P0 发卡等决策；拒绝 / 超时 fail-closed 不落地；`resolve_approval_actor` fail-closed 的口径不变）。批准人写规范人类 uid（`cron_grants.approved_by`）与审计 `changed_by='human:<uid>'`。
- **自续期拒绝**：由定时任务唤起的运行（`SHEPHERD_CRON_CONTEXT` 非空）不得 `renew`（既有边界 8 不动）；`terminal` 直调 `shepherd cron renew` 已被 `security/self_guard.py` 拦（`_CRON_SHAPE_ANYWHERE` 已含 `renew`，无需改）。
- **幂等**：`UNIQUE(job_id, request_id)` 不动 —— 同一 `request_id` 重试只落一行、只应用一次；`_renew_replay` 原样返回既有结果。`kind=until` 的目标值是**绝对值**（不是累加量），所以重放天然无副作用（这也是不选「追加 N 天」的理由之一）。
- **grant 行新增列**：`previous_until`、`new_until`（`previous_max_runs` / `new_max_runs` 的时间侧对应物；`added_runs` / `new_max_runs` 在 `until` 行留空）。

### 5.3 落地（`apply_grant`）

- `kind=until`：`cron_jobs.until = new_until`（`base_until` 不动）；审计 `field="until", old_value=previous_until, new_value=new_until, changed_by="human:<uid>"`。
- **复活判定**（把当前 `apply_grant` 的 `STOP_MAX_RUNS / STOP_GRANT_REVOKED` 集合扩成 `{max_runs_exhausted, grant_revoked, expired}`，并按「剩余约束是否允许继续跑」判定）：
  - 任务 `disabled` 且 `stop_reason='expired'`，且次数未耗尽（`max_runs is None or run_count < max_runs`）且 `new_until > now` ⇒ `status='active'`、`next_run_at = compute_next_run(schedule)`、审计一行 `disabled → active`；
  - `new_until <= now`（批准拖过了期限）⇒ **不复活**，任务保持 `disabled` + `stop_reason='expired'`（grant 记 `active` 并留 `new_until`，审计如实写「已落地但不放行」）—— fail-closed：批准的是「到 6 月 30 日」，而现在已经 7 月，能不能再跑不是这张卡决定的；
  - 次数已耗尽（`run_count >= max_runs`）⇒ 任务保持 `disabled`，`stop_reason` 归为仍然约束它的那一个（`max_runs_exhausted`）。续期日期救不了次数用尽的任务，这一点要在 `_renew_detail` 的返回里写明。

### 5.4 撤销（`revoke_grant`）

现行逻辑按剩余生效批准**重算**次数上限（`base_max_runs + Σ active extend` / 有 active persistent ⇒ `None`）。时间侧同构：

```
until_eff = max( [base_until] + [g.new_until for g in active until grants if g.new_until] )  # 全空 ⇒ NULL
```

- 撤销一条 `kind=until` 的 active 批准后：按上式重算 `until` 并写回；审计 `field="until"`。
- 若重算后 `until_eff is not None and until_eff < now`（撤销把它拉回到了过去）且任务当时是 active ⇒ `disabled` + `stop_reason='expired'`（与 `grant_revoked` 的既有处理对称：`run_count` 达上限时停成 `grant_revoked`，这里停成 `expired`，因为约束它的是日期而不是「批准被撤」本身）。审计一行 `status`。
- 撤销不动 `base_until`、不动 `run_count`、不撤回已发生的执行。

### 5.5 组合矩阵（停用原因由「仍然约束的那个上限」决定）

| 任务状态 | 次数上限 | 日期上限 | `stop_reason` |
|---|---|---|---|
| active | 有，未到 | 无 | —（`estimated_stop_at` = 次数耗尽预估） |
| active | 无（persistent） | 有，未到 | —（`estimated_stop_at` = `until`） |
| active | 有，未到 | 有，未到 | —（`estimated_stop_at` = 两者中更早的；并列 ⇒ 次数） |
| disabled | 已到 | 未到 / 无 | `max_runs_exhausted` |
| disabled | 未到 / 无 | 已到 | `expired` |
| disabled | 已到 | 已到 | `expired`（日期被触达的时刻不晚于次数；见 4.3 并列规则） |
| disabled | 任意 | 任意 | `grant_revoked`（撤销把生效上限拉回越线） |
| disabled / suspended | 任意 | 任意 | `NULL`（人手动停用 / 连续失败自动暂停） |

---

## 六、CLI · 工具参数 · `cron show` 呈现

### 6.1 CLI（`src/shepherd/cli.py` 的 `cron` 子命令）

| 命令 | 新增 | 说明 |
|---|---|---|
| `cron create` | `--until <date\|datetime>` | 可选；归一化后落库 |
| `cron update` | `--until <date\|datetime>`；`--clear-until` | 人可推后 / 提前 / 清除；`--reason` 已是必填 |
| `cron renew` | `--kind until` + `--until <date\|datetime>` | 人即批准方（记录 `cli:<user>`）；`--until` 仅在 `--kind until` 时必填 |
| `cron revoke` | —（不变） | 撤销 `until` 批准后按 5.4 重算 |
| `cron grants` | 输出多两列：`prev_until` / `new_until` | `kind=until` 的行不再显示 `added=None` 就完事 |
| `cron show` / `cron list` | 见 6.3 | |

- `--kind extend` 与 `--add-runs`、`--kind until` 与 `--until` 的互斥（给了不匹配的参数 ⇒ 退出码 2，同现有 `--add-runs only applies to --kind extend` 的写法）。

### 6.2 Agent 工具（`tools/cron_tool.py`，工具名 `cron`）

- `handler(...)` 新增可选参数 `until: str = ""`（沿用现有「空串 = 未提供」的约定，`_provided()` 判定）；docstring 同步。
- `handler(...)` 另加 `clear_until: bool = False` —— 智能体侧「清除」的表达：空串按约定等于「未提供」，若不给开关就永远走不到 `until_clear_denied`。任何动作上一律 `until_clear_denied`（清除 = 放宽，只有人类 `cron update --clear-until` 能做；见 5.1）。
- `create`：`until` 可选。**`max_runs` 依然必填** —— 不变式 1「bounded 是默认」不动：加日期不替代次数上限，只是多一个更早的停止条件。到期时间在 `until_in_past` / `until_invalid` 时拒绝且不落库。
- `update`：`until` 只能收紧（5.1）。
- `renew`：`kind="until"` 时需要 `until`（绝对值）；`kind="extend"` 时 `until` 必须为空。
- **拒绝码（新增，稳定字符串）**：`until_invalid`、`until_in_past`、`until_raise_denied`、`until_clear_denied`、`renew_until_no_bound`、`renew_until_not_later`、`config_invalid`。
- **i18n**：新增 / 修订的用户可见文案进 `locales/zh.yaml` + `locales/en.yaml` 同一批（`python -m shepherd.locales check` 校验键集合一致）：`tool.cron.until_invalid`、`until_in_past`、`until_raise_denied`、`until_clear_denied`、`renew_until_no_bound`、`renew_until_not_later`、`config_invalid`；`max_runs_out_of_range` / `add_runs_out_of_range` 沿用（文案里的 `{limit}` 换成生效值即可）。

### 6.3 `cron show` / `cron list` / 工具 `_summary` 的呈现

- **原始字段**：`until`（归一化后的 `YYYY-MM-DD HH:MM:SS`，与 `next_run_at` 同风格）；`show` 逐个打印 job 列，自动带出 `until` / `base_until`；`cron list` 的行追加 `until=<值或 ->`。
- **派生字段**（`cron/limits.py::limit_view` 扩，工具 `_summary` 与 CLI 共用同一个 `limit_view`）：
  - `estimated_stop_at`：`min(estimated_exhaustion_at, until)`（两者都要非空才比较，只有一个就用那一个，都没有 `None`）；只在 `status == 'active'` 时给（与 `estimated_exhaustion_at` 的既有口径一致：停机了就看 `stop_reason`，不预测）。
  - `stop_basis`：`"runs"` / `"until"` / `None`（哪个上限先到；并列 ⇒ `"runs"`）。回答「先到先停，到底是哪个先到」。
  - `until_remaining` **不加**：剩余时间由 `until - now` 一眼可得，多一个会随读取时刻变化的字段只会进快照测试。
- 工具 `_summary` 增加 `until`、`estimated_stop_at`、`stop_basis`（`runs_remaining` / `estimated_exhaustion_at` / `stop_reason` 保持原位不动）。

---

## 七、数据模型与迁移

### 7.1 列与索引（runtime.db）

| 表 | 列 | 类型 | 说明 |
|---|---|---|---|
| `cron_jobs` | `until` | `TEXT` | 生效上限（归一化本地时间）；`NULL` = 不限期 |
| `cron_jobs` | `base_until` | `TEXT` | 基线（创建 / `update` 写；`revoke` 据此重算） |
| `cron_grants` | `previous_until` | `TEXT` | 该批准落地前的 `until` |
| `cron_grants` | `new_until` | `TEXT` | `kind=until` 的目标值 |
| 索引 | `idx_cj_until` | — | `CREATE INDEX IF NOT EXISTS idx_cj_until ON cron_jobs(until)` |

- **无 CHECK 约束**（与 `cron_jobs` 其它列一致：值域由代码判定，便于手工修库）。
- `cron_grants.kind` 的取值闭集扩到 `extend | persistent | until`（`limits.GRANT_KINDS`；列本身是 `TEXT`，无迁移）。

### 7.2 迁移与运行时自愈（双写）

- 新文件：`src/shepherd/migrations-runtime/038_cron_time_bounds.sql`（carrier-db: runtime，requires-table: cron_jobs、cron_grants）：4 条 `ALTER TABLE … ADD COLUMN` + 1 条 `CREATE INDEX IF NOT EXISTS`。**无 UPDATE / 无回填**。
- 运行时副本：`cron/storage.py::ensure_schema()` ——
  - `_ADDED_JOB_COLUMNS` 加 `until` / `base_until`（老 `cron_jobs` 自动补列）；
  - `_CRON_GRANTS_DDL` 加 `previous_until` / `new_until`，**并新增 `cron_grants` 的补列循环**（今天 `ensure_schema` 只建表、不补列 —— 老库的 `cron_grants` 表已存在，`CREATE TABLE IF NOT EXISTS` 不会加列，这会直接 `no column named new_until`。补列写法照 `_ADDED_JOB_COLUMNS` 的 `PRAGMA table_info` 模式）；
  - `_CRON_INDEXES` 加 `idx_cj_until`。
- 迁移文件与 `ensure_schema` 的 DDL **逐字等价**（`tests/test_cron_run_log_run_id_schema.py` 的同一套断言方式，扩到 038）。

### 7.3 旧库与旧任务兼容

- 存量行 `until = NULL`、`base_until = NULL` ⇒ 永不触发 `expired`（4.1 的谓词先看 `IS NOT NULL`）。**零回填、零改写**。
- 旧代码读新库：`SELECT *` 多出来的列被 `dict(row)` 吃掉，没有消费点 ⇒ 无害；`update_job` 的字段白名单不认识 `until` ⇒ 不会被旧进程误写。回滚版本只需回退代码，列留着不动（不留别名、不删列）。
- 生成物：M1 需重跑 `scripts/gen-config-table.py`（`docs/design/configuration-facts.md` 新增一行键）与 `src/shepherd/tools/gen_inventory.py`（`framework-inventory.md` 的迁移清单加 038）。

---

## 八、验收标准

| # | 断言 | 判据 |
|---|---|---|
| A1 | 日期输入归一化 | `until="2027-03-31"` ⇒ 库内 `2027-03-31 23:59:59`；`"2027-03-31 18:00"` ⇒ `… 18:00:59`；`"2027-03-31T18:00:00"` ⇒ `… 18:00:00` |
| A2 | 非法输入不落库 | `"2026-02-30"` / `"3d"` / `"2027-03-31T18:00:00+08:00"` ⇒ `until_invalid`，`cron_jobs` 无新行 / 原值不变 |
| A3 | 过去的期限被拒 | `until <= now` ⇒ `until_in_past`（create / update / renew 三处） |
| A4 | 无 `until` 的行为逐字不变 | 既有 cron 测试全绿；`until IS NULL` 的任务永不被扫除 |
| A5 | 配置上限生效 | 默认 `tools.cron.max_runs_limit=60` ⇒ `create max_runs=61` 报 `max_runs_out_of_range`（`limit=60`）；置 `600` 后 `create max_runs=120` 成功，`update` / `renew extend add_runs=120` 同样放行；值 `0` / `-1` / `"abc"` / `20000` ⇒ 写入被配置校验拒；手改进文件的非法值 ⇒ 工具报 `config_invalid`（**不回退 60**） |
| A6 | 配置上限不追溯 | 旧任务 `max_runs=600`（上限调回 60 后）照旧按 600 跑完；`renew` 追加一次不超当前上限即可 |
| A7 | 到期停用的字段面 | 到期后 `status='disabled'`、`stop_reason='expired'`；`id` / `run_count` / `cron_run_log` / `cron_grants` / `cron_job_audit` 行数不变 |
| A8 | 含端点边界 | `until == 那一秒` 的槽位照常执行（`now <= until`）；`now = until + 1s` ⇒ 不执行、停用 `expired` |
| A9 | 逾期不补跑 | `next_run_at <= until` 且 `now > until` ⇒ `_execute_due_jobs` 不执行该任务；它被扫除停用 |
| A10 | 扫除不等槽位 | `until` 刚过、`next_run_at` 还在未来的任务，在第一个 tick 就被停用（不必等下一个槽位） |
| A11 | 先到先停 | 次数先到 ⇒ `max_runs_exhausted`；日期先到 ⇒ `expired`；同时 ⇒ `max_runs_exhausted` |
| A12 | 在跑不被打断 | 占位后 `until` 才过 ⇒ 该轮跑完；`_finish_job` 判 `expired` 并停用 |
| A13 | 到期通知 | 归属收到一条 `final_status=cancelled` 的通知，正文含 `stop_reason=expired`、`until`、续期 / 改期指引；同一 `until` 不重发 |
| A14 | `update` 的方向约束 | Agent：提前 / 首次设置成功；推后 ⇒ `until_raise_denied`；清除 ⇒ `until_clear_denied`。人 CLI：推后 / 清除成功并留审计 |
| A15 | `renew kind=until` 审批与幂等 | 工具侧必须发 P0 卡（`action='cron.renew'`）；拒绝 / 超时 ⇒ 任务不变、grant 落 `denied`/`timeout`；同一 `request_id` 重试 ⇒ 只落一行、只应用一次；无 `until` 的任务 ⇒ `renew_until_no_bound` |
| A16 | 批准拖过期 | `new_until <= now` 的批准落地 ⇒ 任务**不复活**，仍 `disabled` + `expired`，grant 记 `active` |
| A17 | 撤销重算 | 撤销唯一 `kind=until` 批准 ⇒ `until` 回到 `base_until`；若回到过去 ⇒ 任务 `disabled` + `expired`；有更晚的其它 active `until` 批准时 ⇒ 取较大者 |
| A18 | 展示面 | `cron show` / `_summary` 含 `until`、`estimated_stop_at`、`stop_basis`；`cron list` 含 `until=`；`cron grants` 显示 `prev_until` / `new_until` |

---

## 九、测试清单

新增 `tests/test_cron_time_bounds.py`（沿用 `tests/test_cron_execution_limits.py` 的隔离夹具：临 `SHEPHERD_HOME` + `SHEPHERD_RUNTIME_DB_PATH` + `SHEPHERD_PROFILE`），另在 `tests/test_cron_tool.py` 补 2–3 条边界用例。

**归一化 / 校验（纯函数，无 DB）**

- `T1` 四种合法形态 → 期望字符串（表见 2.3）；空串 ⇒ `None`（未提供）。
- `T2` 非法：`2026-02-30`、`2027-13-01`、`24:00`、`2027-03-31 18:60`、`today`、`3d`、`+08:00` 后缀、`Z` 后缀、只有时间 ⇒ 全部 `CronError(until_invalid)`（或归一化器返回 `None`，调用方报错 —— 选一种并测到底）。
- `T3` 闰年 / 跨年 / 月末：`2028-02-29` 合法、`2027-02-29` 非法；`2027-12-31` ⇒ `23:59:59`。

**边界与时间（含时区口径）**

- `T4` 含端点：`now == until` ⇒ 占位成功、跑；`now == until + 1s` ⇒ 不跑、`expired`。
- `T5` 字符串比较等价性：`until` 与 `_fmt(now)` 在同一格式下比较（构造 `09:00:00` vs `9:00:00` 之类边界，确认不会因为格式不一致误判）。
- `T6` 本地基准：`normalize_until` 用可注入的 `now`（monkeypatch）钉死「今天」，断言「过去/未来」的判定不依赖测试机时区（与 `session_search` 的 `_local_now` 同一手法）。
- `T7` 逾期不补跑：`next_run_at` 落在窗口内、`now` 已越过 `until` ⇒ 无执行、`expired`（4.1 / A9）。

**调度器（DB 层）**

- `T8` 扫除：active + `until < now` ⇒ 一个 tick 后 `disabled` + `stop_reason='expired'` + 一条 `cron_job_audit`（`field='status'`）。
- `T9` 扫除跳过在跑：`running_since` 非空的任务不被扫除；跑完后由 `_finish_job` 收尾。
- `T10` 占位守卫：`_claim_job` 在 `until < now` 时返回 `False`；`until` 为 `None` 时行为不变。
- `T11` 控制态迁移：`_finish_job` 在 `completed_at > until` 时 `disabled`/`expired`；`completed_at == until` 时按次数判定。
- `T12` 组合矩阵：把 5.5 的八行逐行参数化（含 `persistent` 无次数上限 + 有 `until`）。
- `T13` 旧任务列：`until IS NULL` 的 active 任务，tick 后控制态逐字段不变（A4）。

**通知（旁路与幂等）**

- `T14` 到期通知一次：伪造投递通道，断言 `host` 收到 1 次 `final_status='cancelled'`、正文含 `stop_reason=expired`；再 tick 一次不重发。
- `T15` 通知失败不影响状态：投递抛错 ⇒ 任务仍 `disabled`/`expired`（旁路语义，同 `#120` 的现有测试）。
- `T16` 无投递目标：`resolve_delivery_target` 为空 ⇒ 跳过并记日志，不抛错。

**续期 / 撤销 / 更新**

- `T17` `renew kind=until` 正向：批准后 `until` 推后、`cron_grants` 两列齐全、审计 `field='until'`；`disabled`+`expired` 的任务被复活且 `next_run_at` 重算。
- `T18` 幂等：同 `request_id` 两次 ⇒ 一行 grant、`until` 只推后一次。
- `T19` 拒绝 / 超时：任务与 `until` 不变，grant 状态 `denied` / `timeout`。
- `T20` 批准过期：`new_until <= now` ⇒ 任务不复活（A16）。
- `T21` 撤销重算：单条 / 多条 active `until` 批准 + `base_until` 的三种组合（A17）。
- `T22` `update` 方向：Agent 推后 / 清除被拒、提前成功；人 CLI 推后 / `--clear-until` 成功并留审计（A14）。
- `T23` `run-once` 不受限：`disabled` + `expired` 的任务 `run-once` 仍执行一次（4.4）。

**配置上限**

- `T24` 默认 60：`create max_runs=61` ⇒ `max_runs_out_of_range`（报文含 `limit=60`）；`60` 通过。
- `T25` Profile 覆盖：`profile.yaml` 写 `tools.cron.max_runs_limit: 600` ⇒ `create max_runs=120` 通过；`update` 与 `renew extend add_runs=120` 同样按 600 判定。
- `T26` 非法值：写 `0` / `-5` / `"abc"` / `20000` ⇒ 配置校验拒绝；绕过校验直写文件 ⇒ 工具 `config_invalid`（**不回退 60**）。
- `T27` 配置层损坏：把 `profile.yaml` 写成非法 YAML ⇒ 退回 60 且 warning（`caplog`）。
- `T28` 不追溯：`max_runs=600` 的旧任务在上限调回 60 后仍能跑完（A6）。
- `T29` 审计：`max_runs=120` 的 `(created)` 审计 `new_value` 含 `/max_runs_limit=600`（>60 才写）。

**schema 自愈与迁移一致**

- `T30` `ensure_schema` 在老形状库（无 4 列的 `cron_jobs` / `cron_grants`）上补列 + 建索引，且幂等（跑两遍不报错）。
- `T31` `migrations-runtime/038_cron_time_bounds.sql` 与 `cron/storage.py` 的 DDL 等价（照 `test_cron_run_log_run_id_schema.py` 的断言方式）。

**门禁**

- `python -m compileall -q src` · `python -c "import shepherd"` · `python -m shepherd.locales check` · `bash scripts/check-docs.sh .` · `bash scripts/dev-preflight.sh commit` / `push` · `scripts/gen-config-table.py --check`。

---

## 十、风险、边界与未采纳方案

### 10.1 风险

| 风险 | 表现 | 处置 |
|---|---|---|
| **时区 / DST** | 改服务器时区 ⇒ 存量 `until` 的实际时刻平移；夏令时重复小时里 `until` 指向哪一次不区分 | 与 cron 表达式同源，写进§2.5 的已知限制；不引入 tz 换算（那才是新的一致性问题） |
| **停机后批量到期** | 长停机后第一次 tick 可能同时停掉多个任务、发多条通知 | 一条任务一条通知（`#120` 已是这个形状）；数量受任务数约束；不为此加摘要批处理（§10.3） |
| **手改配置出错** | `tools.cron.max_runs_limit` 写成非数 / 越界 | 写路径校验拒绝；绕过则消费侧 `config_invalid` fail-closed，绝不静默换成 60 |
| **调度层 / 工具层判定漂移** | 工具层算「能不能设」、调度层算「还能不能跑」，两处各写一遍谓词 | 谓词只写一次（`cron/time_bounds.py`）；其它地方调它 |
| **`ensure_schema` 漏补 `cron_grants`** | 老库缺 `new_until` ⇒ 一续期就 `no column` | §7.2 明确要求新增 `cron_grants` 补列循环 + `T30` 覆盖 |
| **续期把已关闭的窗口重新打开** | 批准拖过期限仍放行 | `apply_grant` fail-closed：`new_until <= now` 不复活（§5.3 / `T20`） |
| **提前停用造成误读** | 收尾时 `next_run_at > until` 会不会让人以为「已经停了」 | 不提前停（§4.5）：控制态只在到期那一刻翻转 |

### 10.2 边界（明确不做）

- 不加「每任务默认 `until`」的配置键（全局期限应由任务自己声明，不由部署默认猜）；
- 不改人 CLI 的次数上限（人是批准方）；
- 不动 `TIMEOUT_LIMIT` / `timeout_seconds`；
- 不改 `cron_run_log` / `agent_runs` 的任何口径（到期停用不产生 run）；
- 不新增 HTTP 契约操作（`docs/contracts/api-v1.yaml` 不动）；
- 不新增 ADR：改动落在 cron 内部机制 + 一个配置键，决策与理由完整记在本文（`docs/adr/` 收的是跨模块架构决策）。

### 10.3 未采纳 / 留待后续

| 方案 | 不采纳的理由 |
|---|---|
| 字段叫 `expires_at` | 本仓已有三种表示的 `*expires_at`（epoch / 文本 / `_ms`），第四个含义只会误读 |
| 字段叫 `stop_at` | 与 `stop_reason` 重复一半语义，解释成本更高 |
| 存 epoch 秒 / ms | 在同表里引入第二时间基准，每个读点都要换算 |
| 相对写法（`--until 30d` / `today`） | 绝对期限要能跨审批等待、跨进程重启被重读；相对写法需要一个解析锚点，排障读不出「哪天停」。可作轻量糖（解析后立刻归一化成绝对，存绝对值）在后续加，不阻塞本次 |
| `until` 带时区偏移量 | 全仓无 tz 基础设施；局部换算 = 新的口径分裂 |
| 到期前提醒（倒计时 / N 天前） | `review_at` 已承担人工复查提醒；再加倒计时是与 `#120` 重复的噪声 |
| `kind=until-persistent`（一并清掉时间上限） | 正交：persistent 只解决次数；清掉时间上限本身就是放宽，应走人 `update --clear-until`（有审计） |
| 停机后按窗口补跑错过的槽位 | 日期是授权窗口不是配额；补跑等于在窗口关闭后继续跑（fail-open） |
| 追加式续期（`--add-days 30`） | 重放与「当前值」耦合（累加量重放有副作用风险）；绝对值天然幂等，且「批到 6 月 30 日」比「再给 30 天」更符合审批语义 |

---

## 十一、实现拆解（M1–M3）

每个里程碑一个 PR（docs-only 设计与实现分离；本设计 PR 不动代码）。**三者都不改 flow.db 与 HTTP 契约。**

### M1 — 字段 + 配置上限（只加数据面与校验，不改调度行为）

- 新增 `src/shepherd/cron/time_bounds.py`：`normalize_until`、`is_expired`、`UNTIL_FMT`（唯一谓词与归一化点）。
- `src/shepherd/cron/storage.py`：`_ADDED_JOB_COLUMNS` += `until` / `base_until`；`_CRON_GRANTS_DDL` += `previous_until` / `new_until`；新增 `cron_grants` 补列循环；`_CRON_INDEXES` += `idx_cj_until`。
- 新增 `src/shepherd/migrations-runtime/038_cron_time_bounds.sql`（与 `ensure_schema` 逐字等价）。
- `src/shepherd/config_loader.py::DEFAULT_CONFIG`：`tools.cron.max_runs_limit = 60`；`src/shepherd/config_schema.py`：键元数据（`int` / `min=1` / `max=10000` / `reload="live"` / `writable_by="human"`）；重跑 `scripts/gen-config-table.py`（`docs/design/configuration-facts.md`）。
- `src/shepherd/tools/cron_tool.py`：`max_runs_limit()` 读取点 + 三处调用；去掉 `MAX_RUNS_LIMIT` 常量；`until` 参数（`create` / `update`）；新拒绝码；`locales/zh.yaml` + `en.yaml` 新键。
- `src/shepherd/cron/scheduler.py`：`create_job(until=…)` 落库（含 `base_until`）、`update_job` 白名单 + 归一化 / `> now` 校验；`UPDATABLE_FIELDS` += `until`。
- `src/shepherd/cli.py`：`cron create --until`、`cron update --until / --clear-until`。
- 生成物：`src/shepherd/tools/gen_inventory.py`（`framework-inventory.md` 迁移清单）。
- 测试：`tests/test_cron_time_bounds.py`（`T1`–`T3`、`T24`–`T31`）+ `tests/test_cron_tool.py` 边界用例。

### M2 — 调度停止 + 通知

- `src/shepherd/cron/limits.py`：`STOP_EXPIRED`、`limit_view` 的 `until` / `estimated_stop_at` / `stop_basis`。
- `src/shepherd/cron/scheduler.py`：`tick()` 调 `_expire_jobs(now)`；`_claim_job` 的 `until` 守卫；`_finish_job` 的 `expired` 分支（先于 `exhausted`）；扫除的审计行；`_notify_…` 接线。
- `src/shepherd/cron/delivery.py`：`build_expired_notice` / `notify_expired` / `notify_expired_now`。
- 测试：`T4`–`T16`、`T23`。

### M3 — `renew` / `revoke` / CLI / `show` / 文档

- `src/shepherd/cron/limits.py`：`GRANT_UNTIL`、`GRANT_KINDS` 扩；`claim_request(new_until=…)`；`apply_grant`（复活规则 + 过期期限 fail-closed + `expired` 进可复活集合）；`revoke_grant`（按 `base_until` + active `until` 重算）；`_effective_until`；审计 `field="until"`。
- `src/shepherd/tools/cron_tool.py`：`renew kind=until` 分支、`_renew_detail`、`_summary` 新字段、i18n 键。
- `src/shepherd/cli.py`：`cron renew --kind until --until`、`cron revoke` 输出、`cron grants` 两列、`cron show` / `cron list` 的 `until` / `estimated_stop_at` / `stop_basis`。
- 文档：`docs/design/scheduling.md` §9.1（`stop_reason` 闭集加 `expired`、续期种类加 `until`、指向本文）、§十二 关键决策两行、§十三 代码位置、§十四 验证方式；`docs/README.md` 索引与映射；本文状态行改「已落地（M1–M3）」。
- 测试：`T17`–`T22` + A18 展示面。

---

## 十二、验证方式

```bash
# 时间上限：归一化 / 边界 / 扫除 / 占位守卫 / 通知 / 组合矩阵
python3 -m pytest tests/test_cron_time_bounds.py -q

# 额度与续期（#120）不回归 + 新增 kind=until
python3 -m pytest tests/test_cron_execution_limits.py -q

# Agent 侧 cron 工具边界（上限、拒绝码、i18n）
python3 -m pytest tests/test_cron_tool.py -q

# 调度器与控制态（占位 / 收尾 / 僵尸对账）
python3 -m pytest tests/test_cron_lifecycle.py tests/test_cron_zombie_reconcile.py -q

# 全量 cron
python3 -m pytest tests/ -k "cron" -q

# 门禁
python3 -m compileall -q src && python3 -c "import shepherd"
python3 -m shepherd.locales check
bash scripts/check-docs.sh .
python3 scripts/gen-config-table.py --check
```

手工路径（发布前抽查）：

- `shepherd cron create --name … --schedule "0 9,13,17 * * *" --type agent … --max-runs 90 --until 2027-03-31 --reason "…"` → `cron show` 的 `until` 为 `2027-03-31 23:59:59`，`estimated_stop_at` 为两者中更早者；
- 把 `until` 设成 1 分钟后 → 第一个 tick 后 `status=disabled`、`stop_reason=expired`，归属收到一条含两条恢复指引的通知，`cron audit <job>` 有 `field=status` 的一行；
- `shepherd cron renew <job> --kind until --until <更晚> --reason "…"` → 任务复活，`cron grants <job>` 显示 `prev_until` / `new_until`；
- `shepherd cron revoke <grant_id> --reason "…"` → `until` 回到基线，必要时任务转 `disabled` + `expired`；
- 把 `profile.yaml` 的 `tools.cron.max_runs_limit` 调到 600 → 智能体侧 `cron create max_runs=120` 通过，`create max_runs=601` 报 `max_runs_out_of_range`（`limit=600`）。
