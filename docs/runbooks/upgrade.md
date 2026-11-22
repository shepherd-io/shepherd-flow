# 装过之后怎么更新 —— 内核 / 牧笛 / 扩展壳 / 适配器

**一句话：装过之后不要再重跑 `install.sh`。** 安装器的 `stage_repository` 会
**复用既有检出**、刻意不 `git pull`（避免动到本地改动），所以重跑它不会把代码
变新 —— 升级是另一条路径。

```
内核（含网页服务）   bash scripts/upgrade.sh
牧笛                bash scripts/upgrade.sh
扩展壳（网页静态）   git pull（写盘即生效）
适配器              按 /adapters/index.json 重装
```

---

## 0. 升级前必看

- **工作区必须干净**：三个升级脚本都会先检查，脏了就拒绝（升级会动文件）
- **只走 `main` 与 `--ff-only`**：本地有分叉提交就停下，不替你合并
- **只重启已在跑的服务**：`try-restart`，不会替你 enable 新单元
- **数据库不在升级脚本里**：有 schema 变更的版本会单独带迁移说明，见对应 runbook
- **升级顺序：牧笛 → 内核 → 适配器**。牧笛协议向后兼容（`protocol_min` 3.0.0），
  先升服务端不会让旧适配器掉线；反过来则可能短暂不兼容

---

## 1. 内核（shepherd-flow，含网页服务 shepherd-web）

```bash
cd ~/.shepherd/shepherd-flow     # 落点按实际安装位置

bash scripts/upgrade.sh --check  # 先看落后几个提交、都是什么
bash scripts/upgrade.sh          # 拉快进 → 依赖（uv.lock 变了才装）→ 重启
```

脚本会：

1. 校验工作区干净、在 `main`、本地不落后于分叉
2. `git fetch origin main` + `git merge --ff-only`
3. **只在 `uv.lock` 变了**时跑 `uv sync --frozen`
4. `try-restart` 所有 `shepherd-*.service` 中**正在运行**的单元
   （各 agent 的 gateway、`shepherd-listener`、`shepherd-web`）
5. 打印回滚命令

常用参数：

- `--check` 只看不动
- `--no-restart` 只更新文件（想挑时间重启）
- `--dry-run` 打印将要执行的动作
- `--units "a.service,b.service"` 只重启指定的

**验收**：

```bash
bash scripts/install.sh doctor --dir ~/.shepherd/shepherd-flow --profile <profile>
systemctl --user is-active shepherd-*-gateway.service shepherd-listener.service shepherd-web.service
```

**回滚**（脚本结束时会打印，含具体提交号）：

```bash
git -C ~/.shepherd/shepherd-flow reset --hard <旧 HEAD>
systemctl --user try-restart shepherd-*-gateway.service shepherd-listener.service shepherd-web.service
```

---

## 2. 牧笛（shepherd-flute）

```bash
cd ~/.shepherd-flute/app

bash scripts/upgrade.sh --check
bash scripts/upgrade.sh --health http://127.0.0.1:8765/api/v1/onboarding
```

与内核同一套纪律，差异只有两点：

- 依赖看 `requirements.txt`（变了才 `uv pip install`）
- 只重启 `shepherd-flute.service`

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
  （`Ctrl+Shift+R` / 移动端清站点数据）
- 扩展的后端插件（`src/shepherd/plugins/**`）在内核仓，跟着第 1 步升级

---

## 4. 适配器（Hermes 侧）

牧笛升级后，适配器按需跟上：

```bash
curl -fsS https://<牧笛域名>/adapters/index.json   # 看 latest 与 versions
bash <适配器包>/install.sh                         # 装到 $HERMES_AGENT_HOME/plugins/platforms/flute
systemctl --user try-restart <该 agent 的 gateway>
```

- 适配器版本由 `manifest.json` 的 `version` 与各文件 `sha256` 钉住
- 只改注释也会变 sha：升级后若 `manifest.json` 与实际文件不符，安装器会拒绝
- 兼容基线在 `manifest.json`：`protocol_min` / `protocol_max`

---

## 5. 出问题怎么看

**「已经是最新」但功能不对** —— 检查是不是跑在了另一个落点：

```bash
systemctl --user cat shepherd-web.service | grep -E "WorkingDirectory|ExecStart"
readlink -f $(command -v shepherd)
```

**工作区脏，升级被拒** —— 先收好再升：

```bash
git status --short
git stash push -m "before-upgrade"   # 或 git commit
bash scripts/upgrade.sh
git stash pop
```

**依赖装失败** —— 代码已更新、依赖没对齐，**先别重启**：

```bash
uv sync --frozen        # 内核
uv pip install --python .venv/bin/python -r requirements.txt   # 牧笛
```

**单元没起来** —— 直接回滚，别在原地排查生产：

```bash
journalctl --user -u <unit> -n 80 --no-pager
git reset --hard <旧 HEAD> && systemctl --user try-restart <unit>
```

**分叉（本地有自己的提交）** —— 升级脚本会拒绝。分支上自己 `rebase` 到
`origin/main` 后再跑；不要在运行目录里 merge 出合并提交。

---

## 6. 验收清单

- 每个 gateway 单元 `active`
- 网页能登录、能收发一条消息
- 牧笛 `/api/v1/onboarding` 可达
- `scripts/install.sh doctor` 无 FAIL（WARN 记录但可接受）
- 适配器 `ADAPTER_VERSION` 与 `/adapters/index.json` 的 latest 一致（如果这次升了适配器）
