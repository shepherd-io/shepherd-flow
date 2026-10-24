# 部署：把一个网页实例放到公网（TLS 必选）

**前提**：只有一条入口 —— nginx（443）；应用本身只绑 `127.0.0.1`。

## 0. 先决定要不要登录

`WEB_AUTH` 三档（默认 `auto`）：

- `auto` —— **声明了 `WEB_PUBLIC_ORIGIN` 就强制登录；没声明视为内网，免登录**
- `password` —— 永远要登录
- `none` —— 永远免登录（只给内网用）

内网跑（不设 `WEB_PUBLIC_ORIGIN`）就是免登录，少一层麻烦；一旦开外网，务必设 origin 并让它走 HTTPS。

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

```bash
cp deploy/shepherd-web.service ~/.config/systemd/user/
# 按需修改文件里的 SHEPHERD_PROFILE / WEB_PUBLIC_ORIGIN / 端口
systemctl --user daemon-reload
systemctl --user enable --now shepherd-web.service
systemctl --user status shepherd-web.service --no-pager
```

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
