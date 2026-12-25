# 装过之后怎么更新 —— 内核 / 牧笛 / 扩展壳 / 适配器

**两条路，别混：**

```
日常更新（只换代码）   bash scripts/upgrade.sh            ← 不需要 --profile
重放安装（配置/扩展）  bash scripts/install.sh --update latest --profile <id>
```

安装器开头会调 `scripts/self_update.sh` 把框架快进到上游（**默认就是 latest**），
成功后用新代码 `exec` 重跑安装 —— 所以「重跑安装器」确实会更新到最新，这一点没错；
但它同时会重放配置、重写单元，而且**必须带 `--profile`**（普通实例的身份是这台部署
特有的，安装器不替你猜）。

只想把服务代码换成最新、不想动配置时，用 `scripts/upgrade.sh`：拉快进 → 依赖变了才装
→ `try-restart` 在跑的服务，不碰配置与单元定义。

| 组件 | 日常更新 | 说明 |
|---|---|---|
| 内核 + 网页服务 | `bash scripts/upgrade.sh` | 同一检出，一起重启 |
| 牧笛 | `bash scripts/upgrade.sh` | 牧笛安装器还没内建自更新，走自己的脚本 |
| 扩展壳（网页静态） | `git pull` | 写盘即生效，不用重启 |
| 适配器 | 按 `/adapters/index.json` 重装 | 之后重启该 agent 的 gateway |

---

## 0. 升级前必看

- **工作区必须干净**：两条路都只做快进；脏了不 stash、不 reset，直接跳过并说清几处改动
- **只做 `--ff-only`**：本地有分叉提交 ⇒ 拒绝，给一条 `git pull --rebase` 让人自己决定
- **只重启已在跑的服务**：`try-restart`，不会替你 enable 新单元
- **会打断正在跑的回合**：`upgrade.sh` 重启所有在跑的 `shepherd-*.service`
- **数据库迁移不在升级流程里**：有 schema 变更的版本单独带迁移说明。0.3.1（flow.db 迁移 050 /
  runtime.db 迁移 035）见 [api-deploy.md §2.6](../api-deploy.md)——支持从 0.2.0（schema 043）起升级：
  备份 → 只读副本演练 → 写侧迁移 → 验证；低于基线（`schema_unsupported`）的库先升级到 0.2.0
  再升当前版本。历史迁移链 001 → latest 的审计只在夜间/手动 workflow，不在日常 PR 门禁里
- **升级顺序：牧笛 → 内核 → 适配器**。牧笛协议向后兼容（`protocol_min` 3.0.0），
  先升服务端旧适配器不会掉线；反过来可能短暂不兼容

---

## 1. 内核（shepherd-flow，含网页服务 shepherd-web）

```bash
cd ~/.shepherd/shepherd-flow     # 落点按实际安装位置

bash scripts/upgrade.sh --check  # 先看落后几个提交、都是什么
bash scripts/upgrade.sh          # 拉快进 → 依赖（uv.lock 变了才装）→ 重启
```

脚本做的四件事：

1. 守卫：git 检出、工作区干净、在 `main`、本地不落后于分叉
2. `git fetch origin main` + `git merge --ff-only`
3. **只在 `uv.lock` 变了**时跑 `uv sync --frozen`
4. `try-restart` 已在跑的 `shepherd-*.service`（各 agent gateway、`shepherd-listener`、
   `shepherd-web`），然后逐个报 active

常用参数：`--check`（只看）、`--no-restart`（挑时间重启）、`--dry-run`（打印动作）、
`--units "a.service,b.service"`（只重启指定）。

**验收**：

```bash
systemctl --user is-active 'shepherd-*.service'
bash scripts/install.sh doctor --dir ~/.shepherd/shepherd-flow --profile <profile>
```

**回滚**（脚本结束时会打印具体提交号）：

```bash
git -C ~/.shepherd/shepherd-flow reset --hard <旧 HEAD>
systemctl --user try-restart 'shepherd-*.service'
```

### 另一条路：重跑安装器（会自更新）

改了配置、加了扩展、或想让安装器把环境重新对齐时用这条：

```bash
env HOME="$HOME" bash scripts/install.sh \
  --dir "$HOME/.shepherd/shepherd-flow" \
  --profile <本实例 profile> --update latest
```

`self_update.sh` 的行为（守卫与退出码是控制流，不靠解析文案）：

- `0` 已快进 → 用新代码 `exec` 重跑安装（不再提问）
- `10` 已是最新（一个字节不动）· `11` 跳过（keep / 脏 / 非 git）
- `12` 分叉（不自动合并）· `2` 真错误（fetch 失败等）
- `--update keep` ⇒ 不更新代码，只重放配置

---

## 2. 牧笛（shepherd-flute）

牧笛的 `install.sh` 遇到已有检出只做「复用」，**没有 self_update**（第 1340 行），
所以牧笛走自己的脚本：

```bash
cd ~/.shepherd-flute/app

bash scripts/upgrade.sh --check
bash scripts/upgrade.sh --health http://127.0.0.1:8765/api/v1/onboarding
```

它做四件事：守卫（干净 / `main` / 可快进）→ `merge --ff-only` →
`requirements.txt` 变了才 `uv pip install` → `try-restart shepherd-flute.service`。

手工等价写法：

```bash
git pull --ff-only
uv pip install --python .venv/bin/python -r requirements.txt   # 只在依赖变了时
systemctl --user try-restart shepherd-flute.service
```

> **待收敛**：把 `self_update.sh` 接进牧笛安装器后，两仓就都回到「重跑安装器 = 更新」
> 这一条口径，`upgrade.sh` 可以退化成薄壳或删掉。

**回滚**：

```bash
git -C ~/.shepherd-flute/app reset --hard <旧 HEAD>
systemctl --user try-restart shepherd-flute.service
```

---

## 3. 扩展壳（网页前端静态资源）

```bash
cd ~/.shepherd/extensions/web
git pull --ff-only
```

- 静态文件**写盘即生效**，不需要重启 `shepherd-web`
- 如果 `index.html` 里的 `ui/app.js?v=` / `ui/base.css?v=` 变了，浏览器要**硬刷新**
- 扩展的后端插件（`src/shepherd/plugins/**`）在内核仓，跟着第 1 步升级
- 扩展本身也有更新策略：安装器的 `--ext-version latest|keep`（默认 latest，
  上游无新提交则报「已是最新」不动）

---

## 4. 适配器（Hermes 侧）

牧笛升级后，适配器按需跟上：

```bash
curl -fsS https://<牧笛域名>/adapters/index.json   # 看 latest 与 versions
bash <适配器包>/install.sh                         # 装到 $HERMES_AGENT_HOME/plugins/platforms/flute
systemctl --user try-restart <该 agent 的 gateway>
```

- 版本由 `manifest.json` 的 `version` 与各文件 `sha256` 钉住
- 只改注释也会变 sha：装之前先确认 `manifest.json` 与包内文件一致
- 兼容基线也在 `manifest.json`：`protocol_min` / `protocol_max`

---

## 5. 出问题怎么看

**「已经是最新」但功能不对** —— 先确认跑的是哪个落点：

```bash
systemctl --user cat shepherd-web.service | grep -E "WorkingDirectory|ExecStart"
readlink -f "$(command -v shepherd)"
```

**更新被跳过（工作区脏）** —— 两条路都会明说几处改动，且一个字不动：

```bash
git status --short
git stash push -m "before-upgrade"   # 或 git commit
bash scripts/upgrade.sh
git stash pop
```

**自定义工作流策略从终态 `done` 出发（0.6.1 起读侧拒）** —— `done` 是唯一终态，不能作为
迁移边的 `from_status`（写侧保存时已拒 `invalid_workflow_config` / `reason=terminal_from_status`，
读侧 fail closed）。升级前手工建过的这类边**不会自动清理**，doctor F5 会 `WARN` 点名；
先查出存量行：

```bash
sqlite3 "$SHEPHERD_HOME/data/flow.db" "SELECT policy_key, transition_key, from_status, to_status, effect FROM workflow_transitions WHERE from_status = 'done';"
```

修法：`PATCH /v1/workflow/policies/{policyKey}` 整表重保存该策略（去掉终态出边），或直接删掉那几行
`workflow_transitions` 后跑 `scripts/install.sh doctor` 复查。

**分叉** —— 都不合并、不 rebase。自己来：

```bash
git pull --rebase origin main
```

**单元没起来** —— 先回滚，别在原地排查生产：

```bash
journalctl --user -u <unit> -n 80 --no-pager
git reset --hard <旧 HEAD> && systemctl --user try-restart <unit>
```

**依赖没对齐** —— 手动补：

```bash
uv sync --frozen                                              # 内核
uv pip install --python .venv/bin/python -r requirements.txt   # 牧笛
```

---

## 6. 验收清单

- 每个 gateway 单元 `active`
- 网页能登录、能收发一条消息
- 牧笛 `/api/v1/onboarding` 可达
- `scripts/install.sh doctor` 无 FAIL（WARN 记录但可接受）
- 适配器 `ADAPTER_VERSION` 与 `/adapters/index.json` 的 latest 一致（如果这次升了适配器）
