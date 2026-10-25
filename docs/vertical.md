# 垂类 · Vertical

> 项目：Shepherd · 类型：契约 · 状态：已落地（内核侧）

## 一句话

垂类**不写服务、不写登录、不存会话**，只交三样东西：一份声明、一张面板、一点领域资产。

网页 UI 对牧羊人不是必需品 —— 它也可以只靠飞书跑。垂类的价值是给**已有壳**换一个领域面板，
不是再造一个应用。

## 一个垂类长什么样

```
my-vertical/
├── vertical.yaml          声明（唯一入口）
├── panel/index.html       右栏面板（shell 模式）
├── ui/theme.css           换脸入口（可选）
├── skills/                领域技能（可选，内核按 SKILL.md 发现）
└── domain/                知识、判据、模板（可选，自行组织）
```

### vertical.yaml

```yaml
api_version: 1
kind: vertical
name: hello                    # 唯一 id，出现在 URL 里
display_name: 样板垂类 · HelloVertical
version: 0.1.0

ui:
  mode: shell                  # shell | standalone
  panel: panel/index.html      # 右栏 iframe
  theme: ui/theme.css          # 可选：壳会在 </head> 前注入一行 <link>
  standalone:                  # 仅 mode=standalone 时用
    url: "http://127.0.0.1:8810/"

domain:
  skills: skills/              # 追加到该实例的技能搜索路径
```

`api_version` 不匹配 ⇒ 内核拒绝加载，退回「无垂类」状态，不带半坏状态跑。

## 内核做了什么

配了 `SHEPHERD_VERTICAL=<目录>`（或 `$SHEPHERD_HOME/vertical/` 存在）时：

1. **页签面板**指向垂类：`/api/tabs` 里 agent 页签的 `panel` 变成
   `vertical/<name>/panel/index.html`
2. **静态资源**挂到 `/vertical/<name>/*`，只允许白名单后缀、
   只允许 root 内路径、单文件上限 2 MB
3. **主题**在壳页面 `</head>` 前注入一行 `<link>`
4. **技能**：`domain.skills` 追加到 `ContextBuilder.builtin_dirs`

没配垂类 ⇒ 一切照旧，右栏用默认面板。**垂类是增强，不是依赖。**

## 边界（这是设计的一部分）

- 垂类**不许**自己起 HTTP 服务：登录、会话、SSE、历史都归内核
- 垂类**不许**碰内核代码：声明 + 面板 + 领域资产，三样之外都算越界
- 垂类页面在**同源 iframe** 里跑，CSP `frame-ancestors 'self'`
- 面板允许内联 `<style>`（画布游戏的布局基本都写在里面），但**不允许内联 `<script>`** ——
  `script-src 'self'`，逻辑必须放进 `.js` 文件。这条是硬的，不能为了省事放开
- 想要完全不同的产品形态 ⇒ 用 `ui.mode: standalone`，那是另一条路（自带整页、自带登录）

## 还没做的

- `standalone` 模式的令牌透传（`sh_token`）只有约定，内核还没实现签发
- 领域上下文文件（`domain.context`）已解析但未注入系统提示
- 一个实例只加载一个垂类；多垂类并存要先定「页签从哪来」
