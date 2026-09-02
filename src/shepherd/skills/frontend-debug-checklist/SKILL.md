---
name: frontend-debug-checklist
description: >-
  前端页面/UI bug 排查检查清单。使用场景：页面白屏、渲染异常、样式错乱、
  交互失效、浏览器控制台报错。与 bug-fix-flow 配合使用。
  Use when debugging frontend/UI issues — white screen, rendering bugs,
  broken styles, dead interactions, console errors. Companion to bug-fix-flow.
shepherd_category: capability
capability_contract:
  domain: debugging
  injection_mode: on_demand
  requires_tools:
    - terminal
    - read_file
    - search_files
companion_flow: bug-fix-flow
compatibility: "Companion of bug-fix-flow; requires terminal + read_file + search_files"
---

# Frontend Debug Checklist · 前端排查检查清单

> **配合 bug-fix-flow 使用**：骨架步骤（复现→根因→修复→回归）见 `bug-fix-flow`，
> 本清单只提供**前端专属要点**，每段与 bug-fix-flow 对应 Step 对齐。
> ⚠️ 内容为初版 placeholder，机制先行，后续迭代精化内容。

## 前端核心原则 · Core principles

- **浏览器控制台是第一现场**——Console 报错 + Network 面板 + Elements 状态三者对照
- **先分复现环境**——只在某浏览器/机型复现 → 兼容性问题；全环境复现 → 逻辑问题
- **区分「没渲染」和「渲染错了」**——白屏是没挂载，样式错是 CSS 覆盖，交互失效是事件绑定

## Step 1 · 复现要点（对应 bug-fix-flow Step 1）

- [ ] 固定复现路径：URL + 进入方式 + 操作步骤，记录浏览器版本 + 机型/分辨率
- [ ] 打开控制台看 Console 报错：JS 异常、资源加载失败、CSP 拦截
- [ ] Network 面板：请求状态码、响应、资源是否 404/超时/跨域
- [ ] Elements 面板：目标节点是否存在、是否被插入、样式是否被覆盖
- [ ] 区分类型：白屏 / 部分渲染 / 样式错乱 / 交互失效 / 性能卡顿

## Step 2 · 根因要点（对应 bug-fix-flow Step 2）

- [ ] JS 异常：定位报错栈 → 组件/函数 → 数据来源（接口返回不符预期？）
- [ ] 渲染链路：组件挂载 → 数据获取 → 状态更新 → DOM 更新，逐环节排查
- [ ] 样式链路：CSS 优先级、变量覆盖、媒体查询、组件库主题覆盖
- [ ] 交互链路：事件绑定时机（动态元素未绑定）、阻止冒泡/默认行为、状态未更新
- [ ] 环境差异：浏览器兼容（旧版语法）、机型差异（视口/像素比）、缓存（旧资源）

## Step 3 · 修复要点（对应 bug-fix-flow Step 3）

- [ ] 最小改动，不夹带样式重构
- [ ] 数据侧修复：接口返回结构不匹配 → 修数据层或加兼容处理
- [ ] 渲染侧修复：条件渲染、空态处理、loading 状态
- [ ] 修复必须配套验证：手动走一遍交互路径 + 关键浏览器

## Step 4 · 回归要点（对应 bug-fix-flow Step 4）

- [ ] 原复现路径重走 PASS
- [ ] 相邻交互回归（改动了公共组件/样式的重点查）
- [ ] 多环境抽查：至少再验证一个浏览器/分辨率
- [ ] 交接文档：根因、改动、验证记录、遗留风险

## 红旗信号 · Red flags — STOP

- 「刷新一下就好了」——没有根因解释的修复不可接受
- 只改样式不查数据源——样式错乱往往是数据或状态问题
- 控制台报错没看就改代码

**出现以上信号 → 回到 bug-fix-flow Step 1，重新收集证据。**
