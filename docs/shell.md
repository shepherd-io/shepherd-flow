# 壳与内核的契约（shell.json）

内核负责「怎么说话」，壳负责「长什么样」，垂类负责「右边放什么」。
这份文档只讲前两者之间的约定。

## 为什么需要它

壳可以搬到独立仓库（`shepherd-web`），内核就变成「把别人的 HTML 发给浏览器」。
一旦分仓，两边会各自演化，不写契约就会在第三次改动时对不上，而症状通常是白屏。

契约只有两件事：

1. 壳声明自己依赖哪些接口（`endpoints`）
2. 壳声明自己的 `api_version`

## 怎么指定壳

优先级：`create_app(ui_dir=)` > 环境变量 `WEB_UI_DIR` > 内核包内 `static/`。

```bash
WEB_UI_DIR=/srv/shepherd-web python -m ... --port 8800
python -m ... --port 8800 --ui-dir /srv/shepherd-web
```

`WEB_UI_DIR` 指的是**壳仓的根目录**，不是 `ui/`。根目录下要有：

```text
shell.json
ui/index.html
ui/app.js …
```

只有 `ui/` 子目录会被 `GET /ui/*` 暴露出去；仓库根的 README、脚本、LICENSE 读不到。

## shell.json

```json
{
  "api_version": 1,
  "name": "shepherd-web",
  "version": "0.1.0",
  "ui": "ui",
  "endpoints": ["GET /api/tabs", "POST /say", "…"]
}
```

- `api_version`：**删掉/改名一个接口、或改字段含义**时 +1。只加字段不升版本。
- `ui`：静态资源子目录，默认 `ui`，不允许指到仓外。
- `endpoints`：给人看的依赖清单，内核不逐条校验（校验会挡住灰度中的新接口）。

## 回落规则（宁可退回，也不要白屏）

以下任一情况，内核**静默改用包内自带的壳**，并把原因写进 `GET /api/ui` 和启动日志：

- `WEB_UI_DIR` 指向的不是目录
- 根目录没有 `shell.json`
- `shell.json` 不是合法 JSON
- `api_version` 与内核的 `SHELL_API_VERSION` 不一致
- `ui/` 里没有 `index.html`
- `ui` 字段指到了仓库外（`../`）

```bash
curl -s localhost:8800/api/ui
# {"ok":true,"source":"external","api_version":1,"path":"/srv/shepherd-web/ui",…}
# {"ok":true,"source":"bundled","reason":"WEB_UI_DIR 不是目录：…"}
```

## 为什么不复用垂类的 vertical.yaml

- 垂类 = 右栏插件，可以有很多个，一个实例只加载一个
- 壳 = 整个界面，一个实例只有一份

两者的生命周期、数量、失败代价都不同，所以是两套清单，不合并。

## 迁移一个实例到外部壳

1. 先加 `WEB_UI_DIR` 但**不配**：确认行为与之前完全一致（默认走包内）
2. 复制壳到独立仓，用 `--ui-dir` 起一个试验端口，跑一遍登录 / 列表 / 对话 / 右栏
3. 生产改 `WEB_UI_DIR`，重启，看 `/api/ui` 的 `source` 是不是 `external`
4. 观察一段时间后再删内核里的 `static/`

第 3 步之前壳仓必须能独立解释清楚自己依赖哪些接口，否则回滚只能靠改回环境变量。
