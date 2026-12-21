# 部署：把一个网页实例放到公网（TLS 必选）

> 本目录还放**只读内核接口**的部署件（`nginx-shepherd-api.conf`；它的**系统级单元由
> 生成器渲染** —— `python -m shepherd.deploy.service_unit api-render` / `api-install`，
> 与网关单元同一个生成器，路径全是参数）—— 那是另一条部署面（独立用户 + 只读库 +
> 内网反代），见 [api-deploy.md](../docs/api-deploy.md)。

**前提**：只有一条入口 —— nginx（443）；应用本身只绑 `127.0.0.1`。

## 0. 先决定要不要登录

`WEB_AUTH` 三档（默认 `auto`）：

- `auto` —— **声明了 `WEB_PUBLIC_ORIGIN` 就强制登录；没声明视为内网，免登录**
- `password` —— 永远要登录
- `none` —— 永远免登录（只给内网用）

内网跑（不设 `WEB_PUBLIC_ORIGIN`）就是免登录，少一层麻烦；一旦开外网，务必设 origin 并让它走 HTTPS。

**无登录模式仅支持本机 Flute**：登录态下网页的只读牧笛调用（`/api/tabs` 的页签、
`/api/flute/channels`、`/api/flute/messages`）一律带**登录用户自己的** `device_key`，
绝不回落到进程级 `FLUTE_TOKEN`；而 `WEB_AUTH=none` / 免登录形态没有登录者，只能带空凭据，
**仅支持与网页同机回环直连的牧笛**。跨主机部署牧笛时请启用登录（`password` 或带
`WEB_PUBLIC_ORIGIN` 的 `auto`）并给账号绑定牧笛身份，否则读接口会如实返回
`401 无登录凭据，仅回环可用`（不会伪装成 502，也不会共用管理员令牌）。

## 1. 建账户

```bash
cd ~/shepherd-flow

# 方式 A：首次登录自己设口令（推荐，口令不经过任何人的手）
.venv/bin/python -m shepherd.plugins.platforms.web.accounts adduser \
    --username alice --bootstrap

# 方式 B：现在就把口令定下来（交互输入，不回显）
.venv/bin/python -m shepherd.plugins.platforms.web.accounts adduser --username alice
```

方式 A 会打印一次性「初始口令」，形如 `a1b2-c3d4-e5f6`。打开登录页 → **首次设置** →
输入用户名 + 初始口令 + 新口令；设置成功后初始口令立即作废。

账户库在 `$SHEPHERD_HOME/data/web.db`，口令用 scrypt 加盐存储。

改口令 / 看账户：

```bash
.venv/bin/python -m shepherd.plugins.platforms.web.accounts passwd  --username alice
.venv/bin/python -m shepherd.plugins.platforms.web.accounts list
```

## 2. 绑定牧笛身份（可选，用于「以人类身份发言」）

```bash
.venv/bin/python -m shepherd.plugins.platforms.web.accounts set-flute \
    --username alice --agent human:alice --token-stdin
```

令牌写入 `$SHEPHERD_HOME/data/web-secrets/alice.flute-token`（`0600`）。
**没绑也能用**：网页照常聊天，只是牧笛页签只读。

## 3. 起服务

**先看清这一步的前提**：壳与垂类是**可选组件**，用 `bash <检出>/scripts/install.sh --optional web,game`
装进 `$SHEPHERD_HOME/extensions/web` / `$SHEPHERD_HOME/extensions/game`。**安装器只复制扩展文件，
不生成网页服务单元**（它只会对**已存在**的 `shepherd-web.service` 做一次 `try-restart`）—— 浏览器端
要真的出现，必须由部署者按本节手工起这个单元：

```bash
# 单元落点固定是用户级 systemd 的 unit 目录（要重定向安装器识别的那一份也放这里）
cp deploy/shepherd-web.service ~/.config/systemd/user/shepherd-web.service
# 按需修改文件里的 SHEPHERD_PROFILE / WEB_PUBLIC_ORIGIN / 端口
systemctl --user daemon-reload
systemctl --user enable --now shepherd-web.service
systemctl --user status shepherd-web.service --no-pager
```

装过可选组件时，单元里这两行要与扩展的实际落点对上（**网页服务才是它们的消费者**，写进网关单元
没有用）：

```ini
Environment=WEB_UI_DIR=%h/.shepherd/extensions/web
Environment=SHEPHERD_VERTICAL=%h/.shepherd/extensions/game
```

对不上不会崩，只会**静默回落**（壳回落到包内自带的那份、垂类不加载）—— 所以装完跑一次
`bash scripts/install.sh doctor`：`D7 网页端` / `D7 网页壳` / `D7 网页垂类` 会把「服务没部署 /
没启用 / 没指向」逐条报出来（只 WARN，**不会**替你改 unit）。

健康检查：`curl -s http://127.0.0.1:8801/healthz`

## 4. 反代 + 证书

见 `deploy/nginx.conf.example`。要点：

- **只代理到 127.0.0.1**，应用不直接对外
- **SSE 必须关缓冲**：`proxy_buffering off;` 与 `proxy_read_timeout 3600s;`
- `X-Forwarded-For` / `X-Forwarded-Proto` 必须传 —— 登录限流与 Secure Cookie 都依赖它们
- TLS 用 certbot；80 端口只做 301

```bash
sudo nginx -t && sudo systemctl reload nginx
```

## 5. 验证清单

```bash
# 未登录跳登录页
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' https://example.com/
# 未登录调接口 401
curl -s -o /dev/null -w '%{http_code}\n' https://example.com/api/me
# 登录页 200
curl -s -o /dev/null -w '%{http_code}\n' https://example.com/login
# 安全头
curl -s -D - -o /dev/null https://example.com/login | grep -i content-security-policy
```

## 安全边界（必须知道）

- 登录成功后，这个人**能让智能体在你的机器上执行工具** —— 等价于给了一个 shell。账户只发给你信得过的人。
- 账户库与令牌是明文文件，**备份即泄露**；`web-secrets/` 目录权限必须是 `0700`。
- 连续 5 次口令错误锁 15 分钟（按 IP）。换 IP 可绕过 —— 这是防爆破的下限，不是上限。
- 目前**没有**：2FA、找回口令、审计日志、多设备会话管理。开源版本可加，但不要把「有登录」当成「已经安全」。
