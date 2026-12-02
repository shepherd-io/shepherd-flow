# 统一身份上线 runbook（渠道入口 → uid）

> 真源：[`../design/unified-uid.md`](../design/unified-uid.md) §八（迁移与兼容）
> 工具：本仓 `scripts/verify_unified_identity.py`（只读体检 + 显式 `--apply` 建表）
> 牧笛侧：牧笛仓 `scripts/migrate_bindings_claim.py`（`--check` / `--apply`）

这份 runbook 只回答一件事：**把「渠道 ID 当身份」切到「内核 uid 当身份」，切到哪一步
都可以停、都能退回来**。每一步都给出「跑什么 / 看到什么才算过 / 怎么退」，不靠
「发不出消息了」来发现问题。

---

## 一、切的是什么（三处落点）

| 落点 | 现状（旧） | 目标（新） | 谁动它 |
| --- | --- | --- | --- |
| 内核身份账本 `identity.db` | 不存在；人类没有落账位置 | `identities` + `account_bindings`（`(channel, claim, external_id) → uid`） | 本仓脚本 `--apply` 建表并导入存量智能体身份 |
| 牧笛绑定表 `flute.db#account_bindings` | 主键 `(channel, external_id)`，一个渠道只能一个标识 | 主键 `(channel, claim, external_id)`，加 `claim` / `scope`；新增 `identity_unresolved` | 牧笛仓 `migrate_bindings_claim.py` |
| Web 入口 `web.db#web_users` | 只有 `identity_id`（飞书 open_id） | 加 `uid` 列；用户名降为登录路由 | Web 服务用新代码启动时自动 `ALTER`（纯加法、幂等） |

**入口行为**（代码已在仓内，重启才生效）：

- 飞书：`union_id` 做身份、`open_id` 做路由；旧键（`open_id`）进 `identity_aliases` 只供**读**历史
- Web：`web_users.uid` 优先，空则回落 `identity_id`（双读）
- 写路径只写 uid：`sessions.user_id` / `memories.user_id` / `session_bindings` / `story_session_bindings`

**不做什么**（设计 §八.3 / §九，越做越坏）：

- 不批量改写历史 `sessions.user_id` / `memories.user_id` —— 群会话、智能体互聊没有「人」的语义，改写等于编造
- 不删 `account_bindings` 行 —— 解绑是软删（`revoked_at`），历史归属靠它
- 不把 `open_id`（app 级）升成身份，不按显示名/昵称匹配

---

## 二、总览：五步，每步都能停

```
步 1 备份            全程可跳过（只读，不改任何东西）
  ↓
步 2 建内核账本      纯加法：新文件 identity.db，旧代码不看它 ⇒ 零影响
  ↓
步 3 牧笛表升级      单向：重建主键；旧代码仍能写（claim 默认空串），但读别再回旧代码
  ↓
步 4 Web 列迁移      纯加法列；随服务重启自动完成
  ↓
步 5 入口切流        重启网关（属主操作）⇒ 新写入开始落 uid
  ↓
步 6 双读观察        判据：旧键新增连续 7 天为 0，且期间确有 uid 写入
  ↓
步 7 收敛            删读路径的旧键回落分支（历史数据不动）
```

**顺序不能颠倒**：先建账本再切入口（入口要往账本里铸号）；先升表再升牧笛代码
（新代码写 `claim` 列）。

> 重启类动作（网关 / Web / 牧笛服务）**由实例属主执行**，本手册只给命令与判据。

---

## 三、步骤

以下命令在框架仓根执行，用项目环境的解释器（系统 python 缺依赖）：

```bash
PY=.venv/bin/python
export SHEPHERD_HOME="${SHEPHERD_HOME:-$HOME/.shepherd}"
FLUTE_DB="${SHEPHERD_FLUTE_DB:-$HOME/.shepherd-flute/data/flute.db}"
# 🔴 必须指向「服务正在跑的那份 clone」，不是仓库外那份开发 clone。
# 判断方法：systemctl --user show -p ExecStart shepherd-flute 里的路径。
FLUTE_REPO="${FLUTE_REPO:-$HOME/.shepherd-flute/app}"
```

> ⚠️ **两份 clone 的坑**（2026-11-21 实测踩过）：牧笛仓常常存在两份 ——
> 服务跑的 `~/.shepherd-flute/app`，以及仓库外的 `~/shepherd-flute`。
> 在后者提交的代码**重启也不生效**，因为 systemd unit 指向前者。
> 所以 `FLUTE_REPO` 一律填 `ExecStart` 里那个路径；迁移脚本也只认它。
> 内核侧同理：`ExecStart` 指向 `~/.shepherd/shepherd-flow`，不要另建副本。

Web 库路径**不要猜**：它常被 systemd unit 里的 `WEB_DB` 指到别处。取法：

```bash
WEB_DB=$(systemctl --user show -p Environment shepherd-web | tr ' ' '\n' | sed -n 's/^WEB_DB=//p')
echo "$WEB_DB"        # 空 ⇒ 用默认 $SHEPHERD_HOME/data/web.db
```

### 步 1 · 备份（5 分钟）

```bash
STAMP=$(date +%Y%m%d-%H%M%S)
BK="$SHEPHERD_HOME/data/backups/uid-cutover-$STAMP"
mkdir -p "$BK"
for db in "$SHEPHERD_HOME/data/runtime.db" "$SHEPHERD_HOME/data/memory.db" \
          "$SHEPHERD_HOME/data/identity.db" "${WEB_DB:-$SHEPHERD_HOME/data/web.db}" "$FLUTE_DB"; do
  [ -f "$db" ] || { echo "跳过（不存在）：$db"; continue; }
  sqlite3 "$db" ".backup '$BK/$(basename "$db")'"
done
ls -l "$BK"
```

看到什么才算过：

- 每个库里**存在**的都有一份副本；`identity.db` 第一次上线时本来就不存在 ⇒ 显示「跳过」是对的
- 逐份 `sqlite3 "$BK/<file>" 'PRAGMA integrity_check;'` 必须是 `ok`
- 把 `$BK` 路径贴进变更单（这是所有回滚的基线）

`.backup` 是 SQLite 的在线备份（WAL 安全），**不要**用 `cp` 拷正在写的库。

### 步 2 · 建内核账本（纯加法）

```bash
$PY scripts/verify_unified_identity.py --apply
```

它做两件事，都幂等：建 `identity.db` 的五张表（0600 权限）；把
`$SHEPHERD_HOME/profiles/*/agent.json` 里的智能体身份导入 `identities`，
并写 `framework:profile → uid` 的别名（`identity_legacy_aliases`）。

看到什么才算过：

- `✓ 账本已就绪：…/identity.db`，`导入身份 N 条、别名 N 条`（N = 已注册的 profile 数）
- 连跑第二次：仍然 `导入身份 N 条`，且 `identities` 总数不变（幂等）
- `ls -l "$SHEPHERD_HOME/data/identity.db"` ⇒ `-rw-------`

**这一步不产生人类绑定**：人类 uid 在步 5 之后由入站流量首次解析时铸造（`allow_create`）。

### 步 3 · 牧笛绑定表升级（单向）

```bash
cd "$FLUTE_REPO"
$PY scripts/migrate_bindings_claim.py --db "$FLUTE_DB" --check     # 只读：报「将回填多少 / 无法判定多少」
$PY scripts/migrate_bindings_claim.py --db "$FLUTE_DB" --apply     # BEGIN IMMEDIATE 内重建主键
$PY scripts/migrate_bindings_claim.py --db "$FLUTE_DB" --check     # 复查
```

看到什么才算过：

- `--check`（升级前）：`主键 (channel, external_id)`、`已升级 否`、`审计表 未建`
- `--apply`：`✓ 升级完成`，`主键 (channel, claim, external_id)`、`审计表已存在`
- 第二次 `--apply`：`回填 0 条`、`审计表已存在`（幂等）
- `无法判定 > 0` 的行 ⇒ 这些老绑定的 `claim` 留空，**在线解析永不命中**，需要人工
  确认后用 `IdentityStore.bind()` 补一条（不是故障，是设计：弱标识不自动合并）：

  ```bash
  $PY -c "from shepherd.identity_store import IdentityStore; \
  s=IdentityStore(); s.bind('feishu','union_id','on_xxx','<uid>',created_by='ops'); s.close()"
  ```

**顺序**：先升表，再让牧笛跑新代码（新代码会写 `claim` / `scope`）。
表升级后旧代码仍能写入（`claim` 默认空串），但**旧代码按 `(channel, external_id)`
单键读**，一旦同一外部 id 存在多条 claim 行就会命中多行 ⇒ 回滚到旧代码前必须恢复
步 1 的 `flute.db` 副本。

### 步 4 · Web 列迁移（随服务重启自动）

Web 侧没有独立脚本：`web_users` 的 `uid` 列由 Web 服务启动时的增量迁移加上
（`ALTER TABLE … ADD COLUMN uid TEXT NOT NULL DEFAULT ''`，幂等）。

```bash
# 属主重启 Web 服务后：
systemctl --user show -p ActiveEnterTimestamp shepherd-web
sqlite3 "${WEB_DB:-$SHEPHERD_HOME/data/web.db}" "PRAGMA table_info('web_users')" | grep -w uid
```

看到什么才算过：列清单里出现 `|uid|TEXT|notnull|''|0`（位置在末列）。
存量用户的 `uid` 是空串 ⇒ 下次登录/设置口令时回填（`web_users.uid` 空即「待回填」）。

### 步 5 · 入口切流（属主重启网关）

飞书入口默认**已开**统一身份，没有额外开关要打开；只要网关跑的是含本次改动的代码：

```bash
# 属主逐个重启（示例：每个 profile 一个 unit）
systemctl --user restart shepherd-<profile>.service
# 2026-12 之前线上叫 shepherd-<profile>-gateway.service；已按 ADR「单元名由角色派生」
# 统一改为规范名，restart 子命令会自动探测历史形态，不必再手写 --unit
systemctl --user restart shepherd-listener.service
```

看到什么才算过（切完立刻跑，**只读**）：

```bash
$PY scripts/verify_unified_identity.py \
    --web-db "${WEB_DB:-$SHEPHERD_HOME/data/web.db}"
```

- 账本从 `identities=N（human=0）` 变成出现 `human≥1`
- `account_bindings` 出现 `(channel, claim) = feishu/union_id`、`feishu/open_id`
- `未识别审计` 不持续增长（若增长，看 `identity_unresolved` 的 `channel/claim` 补绑定）
- 旧格式反查里 `窗口内新增：uid > 0`

切完**不要**立刻看「旧键为 0」—— 双读期旧键行还会被更新（活跃会话仍挂在旧键上），
这是正常的，判据看步 6。

### 步 6 · 双读观察（默认 7 天）

每天（或每班）跑一次，落一份 JSON 存档：

```bash
$PY scripts/verify_unified_identity.py --days 7 --json \
    --web-db "${WEB_DB:-$SHEPHERD_HOME/data/web.db}" \
    > "$SHEPHERD_HOME/data/uid-cutover-$(date +%F).json"
$PY scripts/verify_unified_identity.py --days 7 \
    --web-db "${WEB_DB:-$SHEPHERD_HOME/data/web.db}" | tail -15
```

判据（全部成立才能进步 7）：

| 判据 | 期望 | 不成立时说明 |
| --- | --- | --- |
| 内核账本已建表并导入身份 | `identities>0` 且 `活绑定>0` | 入口没切 / 账本被移走 |
| 牧笛绑定表已升级 | 主键三元组 | 步 3 没做 |
| 窗口内有 uid 写入 | `> 0` | 入口没切，或近期无流量（空转的绿：旧键为 0 也不算过） |
| **窗口内旧格式新增 = 0** | `0` | 仍有入口在写旧键（看是哪张表：`sessions` ⇒ 会话键；`memories`/`skill_candidates` ⇒ 记忆与学习写入） |
| 窗口内旧键行没有被更新 | `0` | 读路径还在回落（正常现象，但收敛前应归零） |
| Web 用户已回填 uid | 待回填 `0` | 用户还没重新登录，或 Web 服务没跑新代码 |
| 无悬挂绑定 | `0` | 数据损坏，先修再谈收敛 |

结论只有四种取值，**都不用猜**：

- `未就绪` —— 账本 / 牧笛还没到位；回到步 2/3
- `尚需观察` —— 已切但旧键还在写/还在被更新
- `可以移除旧键` —— 七条判据全绿
- `数据不一致` —— 有悬挂绑定；先修数据

> 脚本退出码：`0` 跑完（结论可能是未就绪）/ `1` 数据不一致 / `2` 参数或路径错 /
> `3` `--strict` 且未达成「可以移除旧键」。日常观察不要加 `--strict`（未就绪也会非 0，
> 不适合当日报）。

### 步 7 · 收敛（删回落分支，**不动历史数据**）

判据全绿后，删的是**读路径的旧键回落**，不是数据：

| 位置 | 删什么 |
| --- | --- |
| `src/shepherd/gateway/feishu_identity.py` | `legacy_ids` 属性（`open_id` 旧键出口） |
| `src/shepherd/gateway/feishu_adapter.py` | `InboundMessage.identity_aliases` 的填充 |
| `src/shepherd/gateway/core.py` | `SessionManager.get_or_create(legacy_user_ids=…)` 的旧键查询分支 |
| `src/shepherd/gateway/router.py` | `_route_shared` 里按 `identity_aliases` 再查 DM 绑定 |
| `src/shepherd/gateway/run_feishu.py` | `_session_story_map` 按旧 `open_id` 再读焦点 |
| `src/shepherd/plugins/platforms/web/auth.py` | `User.identity_key` 的 `uid or identity_id` 回落（改为只认 uid） |
| `src/shepherd/plugins/platforms/web/server.py` | `_identity_keys()` 返回的多键与 `identity_aliases` |
| `src/shepherd/gateway/adapter_base.py` | `InboundMessage.identity_aliases` 字段本身 |

收敛后立刻重跑体检：

```bash
$PY scripts/verify_unified_identity.py --days 7 --strict   # 期望退出 0
$PY -m pytest tests/test_feishu_identity_claims.py tests/test_web_identity_uid.py \
     tests/test_verify_unified_identity.py -q
```

历史 `sessions.user_id` / `memories.user_id` 里的旧键**保持只读**：它们回答的是
「当时这条消息算谁的」，改写等于伪造历史（设计 §八.3）。

---

## 四、回滚矩阵（每步独立，按「最小步子」退）

| 步 | 回滚动作 | 生效条件 | 边界 |
| --- | --- | --- | --- |
| 2 建账本 | `mv "$SHEPHERD_HOME/data/identity.db" "$SHEPHERD_HOME/data/identity.db.off-$(date +%s)"`（**不删**） | 必须先做步 5 的入口回滚，否则入口会重新建一个新账本 | 纯加法文件，留着也不影响旧代码 |
| 3 牧笛表 | 停牧笛 → 用步 1 的 `flute.db` 副本覆盖 → 起旧代码 | 牧笛服务由属主重启 | 已写入多 claim 行后，旧代码单键读会命中多行 ⇒ 必须恢复副本，不能只删列 |
| 4 Web 列 | 不用回滚 | 立即 | 纯加法列，旧代码不读；真要清只能从备份恢复（会丢期间新口令，别做） |
| 5 飞书入口 | 环境变量 `SHEPHERD_IDENTITY_LEGACY_FEISHU=1` 后重启该网关 | 重启即生效，无需改代码 | 置 1 后身份回到 `open_id`，不铸号、不碰账本；历史 uid 会话的**读**仍靠双读，不受影响 |
| 5 Web 入口 | 代码回退（`git revert` Web 入口那个提交）后重启 Web | 重启即生效 | Web 侧没有环境变量开关；`web_users.uid` 列留着无害 |
| 7 收敛 | `git revert` 收敛提交 | 重启网关 | 数据未改，回滚后双读逻辑原样恢复 |

> 只回滚「入口」（步 5）是最常用的止损：账本与表都留着，下次再切时不用重做步 2/3。

---

## 五、验收清单（逐条可跑，结果留档）

| # | 命令 | 期望 |
| --- | --- | --- |
| 1 | `$PY scripts/verify_unified_identity.py --web-db "$WEB_DB"` | 退出 0；输出「内核账本 / 跨渠道同一人 / 旧格式反查」三块 |
| 2 | 同上，`identity.db` 不存在时 | 明确写「账本未建表」；**不创建** `identity.db`（`ls` 验证） |
| 3 | `$PY scripts/verify_unified_identity.py --apply` ×2 | 两次都 `导入身份 N 条`；`identities` 总数不变；文件 0600 |
| 4 | `cd "$FLUTE_REPO" && $PY scripts/migrate_bindings_claim.py --db "$FLUTE_DB" --check` | 报现状；一个字节不写（`--check` 连 `query_only=ON`） |
| 5 | 同上 `--apply` ×2 | 第一次换主键；第二次 `回填 0 条`（幂等） |
| 6 | `$PY -m pytest tests/test_verify_unified_identity.py -q` | 8 passed（分类口径 / 只读零写入 / `--apply` 幂等 / 判据四态 / JSON） |
| 7 | 演习：把五份库拷到临时目录，`--identity-db/--runtime-db/--memory-db/--web-db/--flute-db` 指过去跑 | 与现网同口径；`--strict` 在「已收敛」副本上退出 0，在「仍在写旧键」副本上退出 3 |

**实测记录（2026-11-21，参考实例，只读）**

- 账本：`identity.db` 不存在 ⇒ 判据 `未就绪`（入口代码已在仓内，网关进程尚未用新代码重启）
- 牧笛：`accounts=10（agent=10）`；`account_bindings=0 行`，主键 `(channel, external_id)` ⇒ 未升级
- 旧键：`sessions` 34 行（旧键 22 / 群键 12）；`memories` 442 行（旧键 326）；`skill_candidates` 442 行（旧键 261）；
  `web_users` 2 行，无 `uid` 列；近 7 天旧键新增 16 行（`sessions` 8 + `skill_candidates` 8），uid 新增 0
- 结论：`未就绪` —— 与「代码已合入、尚未重启上线」的事实一致

---

## 六、常见错误

- `未找到 web.db` / `web_users 表不存在`
  ⇒ `WEB_DB` 被 systemd unit 指到了别处。按第三节开头的 `systemctl --user show -p Environment shepherd-web` 取路径，用 `--web-db` 或 `export WEB_DB=` 指过去。
- 体检报 `仍是旧主键 (channel, external_id)`，结论 `未就绪`
  ⇒ 步 3 没做（或做到副本库上去了）。用 `--db "$FLUTE_DB"` 指对真身再确认。
- `identity_unresolved` 的 `hits` 一直涨
  ⇒ 有入站认不出来：看 `channel/claim/external_id`，确认是缺绑定（用 `IdentityStore.bind()`
  补一条，见步 3）还是只有 `app` 级标识（设计上不自动合并，需人工确认）。
- 窗口内「旧键新增」不为 0，但账本看起来正常
  ⇒ 看是哪张表：`sessions` ⇒ 还有入口在写会话旧键；`memories` / `skill_candidates` ⇒ 记忆与
  学习写入还带着旧 `user_id`（检查刻印闸门的 `user_id` 入参是否已是 uid）。
- `--apply` 报 `导入身份 0 条`
  ⇒ `$SHEPHERD_HOME/profiles/*/agent.json` 都还没注册 uid（先跑
  [`identity-rollout.md`](identity-rollout.md) 的 `--register`），或 `--profiles-dir` 指错了。
- 回滚后旧键会话「不见了」
  ⇒ 回滚顺序错了：先做入口回滚（步 5）再移账本（步 2）。账本被移走而入口还开着，
  入口会重新铸一套新 uid，历史会话只能靠双读命中 —— 双读被收敛删掉后就断了。
