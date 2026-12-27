# 项目知识库检索 · Project knowledge-base search

> 对应代码：`src/shepherd/knowledge/search.py`、`src/shepherd/knowledge/tool.py`（只读入口）
> 对应验收：`tests/test_kb_search.py`、`tests/test_kb_tool.py`（工具层）
> 上游：`knowledge/scaffold.py`（布局与文件约定）、`flow/project_store.py`（`project_kb` 绑定）
> 阶段：项目归属 + 知识库推进序列的 C8（只做检索与入口加载，不做向量索引）

## 一、要解决的问题

知识库建好了（C7），但「智能体怎么用」不能靠把整个库塞进上下文：

- 库会长大，`decisions/` + `pitfalls/` + `issues/` 迟早超过上下文预算；
- 用户问「我们这个服务的端口是多少」，答案可能在三处，但**答案必须能指回原文**，
  否则和凭印象编一句没有区别；
- 一期不允许引入向量库 / embedding / FTS5：多一套索引就多一套漂移、备份与权限问题。

所以检索做成**廉价的字面全文检索**（ripgrep），入口做成**有硬上限的 MOC**，
回答时给 `path:line` 而不是「文档里好像提过」。

## 二、检索协议（固定顺序）

```text
① load_project_md   入口 MOC（≤2000 token）—— 项目是干什么的、索引在哪
② load_facts        facts.yaml —— 仓库 / 服务 / 端口 / 库位置（机器可读，不靠散文）
③ search_project    上面答不了才全文检索 —— 每条命中带 path + line
④ 顺链接读原文       project_context 给出 next_reads，调用方打开原文再下结论
```

顺序是**先便宜后昂贵**：入口与事实表是 O(1) 读文件，全文检索要遍历整树；
能靠前两步回答的问题不该跑第三步。

`project_context(query, ...)` 一次跑完 ①②③ 并按 ④ 给出待读清单；
`search_project` 单独可用（工具层、脚本、另一个智能体都只需要这一层）。

## 三、检索入口

```python
search_project(query, path_glob=None, max_results=20, context=2, *,
               root=None, project_id=None, timeout=TIMEOUT_S)
```

- `query` 是**字面**串（`-F/--fixed-strings`）：`部署` 这类中文两字词照常命中，
  正则元字符（`a.b`、`[]`）不会被解释成模式 —— 查一个写错的模式比查一个写错的词更难解释。
- 库定位：显式 `root` > `project_kb.repo_path`（按 `project_id`）。**两者都没有就报错**，
  不猜「当前项目」：猜错等于把别人的知识当本项目的答案。
- 每条命中恰好四个键：

  ```python
  {"path": "decisions/deploy.md",      # 相对知识库根；引用形态 `path:line`
   "line": 12,                         # 1 起算
   "snippet": "…匹配行 + 上下各 context 行…",
   "updated_at": "2026-12-05T05:30:00+00:00"}   # 文件 mtime（UTC）
  ```

  多出来的键会诱使调用方拼自己的引用形态；少一个键就少一个可核对维度。

## 四、三条不变量

| 不变量 | 落点 | 为什么 |
|---|---|---|
| 超时返回空 | `TIMEOUT_S = 2.0`，`TimeoutExpired ⇒ []` | 半截结果会被读成「只有这些」，比空更危险 |
| rg 缺失形状不变 | `_rg_binary()` 为 `None` ⇒ Python 逐行扫描，字段与 rg 路径完全一致 | 调用方不需要「rg 有没有装」的分支；降级不改变契约 |
| 只读 | 本模块不写库、不建目录、不碰 `project_kb` | 检索失败不该有副作用；写入是 `inbox/` 与 curator 的事 |

补充口径：

- **命中按 `(path, line)` 排序**再截断 —— 同一份库在任何机器上给同一份结果；
- **同一文件多处命中各算一条**（引用要指到行，不是指到文件）；
- `rg` 退出码 2（出错）但**已有命中**时保留命中（部分证据好过没有），一条都没有才报错；
- 降级扫描跳过点目录、`__pycache__`/`node_modules`、二进制与 >2 MB 文件 ——
  与 rg 的默认忽略口径对齐（`.git` 是历史，`.obsidian` 是本机状态）。

## 五、`PROJECT.md` 硬上限

入口是 MOC，不是论文：

- 上限 `PROJECT_MD_MAX_TOKENS = 2000`（估算口径：中日韩字符 ≈ 1 token、
  其余每 4 字符 ≈ 1 token、空白不计；**不引入分词器依赖**）；
- 超限 ⇒ `ProjectMdTooLarge`，**拒绝加载**，文案（`knowledge.project_md_too_large`）
  直接说该把长内容移到 `decisions/` / `pitfalls/` / `issues/`；
- **不返回半截入口**：截断后剩下的索引会缺条目，读它的人以为自己看全了；
- `project_context` 把超限当**告警**处理（`warnings` 里给原文，`project_md=None`），
  检索照常跑：入口坏了的时候恰恰最需要检索证据。

## 六、`facts.yaml` 结构化

```yaml
project: {id: "prj-a", name: "示例项目"}
repos:     [{path: "src/example", branch: "main"}]
services:  [{name: "gateway", port: 8080}]
ports:     [{port: 8080, owner: "gateway"}]
databases: [{engine: "sqlite", path: "data/example.db"}]
```

- 四个分区必须是**映射列表**（每条事实一个映射）；标量条目 ⇒ `KnowledgeError`。
  静默把 `- just-a-string` 收成 `{"value": ...}` 会把笔误洗成「已验证的事实」；
- 未知顶层分区原样保留（事实表会长新分区，不因此拒绝加载）；
- 每条事实建议带 `source` / `updated_at`（脚手架已在注释里给出形状），
  但本模块**不强制**：缺来源是质量问题，不是加载失败。

## 七、顺链接读原文

`project_context.next_reads` 从入口与命中文件里抽 Markdown 行内链接，按
「相对来源文件所在目录」解析，只保留**库内存在**的文件：

- `http(s)` / `mailto:` / 纯锚点 `#x` / `/` 开头的绝对路径一律忽略；
- 解析后必须仍在知识库根内（`..` 逃逸出库的链接不算项目知识）；
- 命中文件本身不重复列出；上限 10 条；
- 只给路径不读正文：读原文是调用方的下一步（它才知道要读哪一段、要不要引用）。

## 八、为什么不引入 embedding / 向量库 / FTS5

- **要的是可引用**：`path:line` 已经足够回答「依据在哪」；向量命中给不出稳定的行号；
- **索引会漂移**：知识库是独立 git 仓库，多一份派生索引就多一份「与正文不一致」的可能；
- **成本**：本机、离线、零依赖的 `rg` 已覆盖「找得到」这一层；「找得准」等有真实
  语料与失败样本再谈，别先建一套没人验证过的语义层。

## 九、边界

- **不做**语义检索 / 重排 / 摘要；
- **不做** `inbox/` 提交与整理（`knowledge/inbox.py` / `curator.py`）；
- **不判断**「查到了就算答案」——命中是线索，回答要指回原文；
- **不写**知识库（只读模块）。

## 十、只读入口：`knowledge` 工具

检索协议在库里，但**运行中的智能体需要一条工具通道**才能用它 —— 在此之前
`search.py` 只有 `rollout.py` 一个调用点：库建好了，会话里的模型却读不到。

一个工具两个动作（`docs/design/tool-system.md` §3.4 判据 4：同一对象、同风险、≤ 8 动作）：

| action | 风险 | 做什么 |
|---|---|---|
| `view` | `read_only` | 加载 `PROJECT.md` + `facts.yaml` |
| `search` | `read_only` | 按 `query`（可选 `glob` / `limit` / `context`）全文检索 |

**为什么不并进 `workspace`**：`workspace` 已有 7 个动作且都带写面（落点 / 提升 / 丢弃 /
延后 / 清扫）。读知识库与写候选知识是**风险不同**的两件事，合并会让「读」继承「写」的门禁。

返回体 `status` 三态（形状稳定，调用方不猜结构）：

- `ok` —— 全部读到了；
- `partial` —— 有 `warnings`，但仍有东西可读（**入口超 2000 token / 缺失**就在这里：
  `project_md=null`，事实表照常给）；
- `error` —— 什么都没读到或调用非法，带机器码 `error` + 可读 `message`
  （`project_required` / `project_not_found` / `project_ambiguous` / `query_required` /
  `unknown_action` / `knowledge_unavailable` / `kb_unreadable`）。

**项目引用（#255）**：`project` 接受**内部 id / `project_key` / 项目名**（如
`project-1a2b3c4d` / `PAY` / `示例项目`），由 `flow/projects.py::resolve_project_ref`
（全仓唯一解析点）解析成唯一项目后，才用它去查 `project_kb`。三种形态**同时**比对：

- 恰好命中一个 ⇒ 用规范 id 走 KB 解析，返回体带 `project`（规范 id）与 `project_ref`（调用方原文）；
- 命中多个不同项目（跨形态撞名 / 脏数据）⇒ `project_ambiguous` + `candidates`
  （`id` / `name` / `project_key`），**绝不**替调用方挑一个；
- 三种都没命中 ⇒ `project_not_found`（"不是项目"，**不**邀请建库）；
- 项目存在但没 `project_kb` 行 / 目录不存在 ⇒ 仍是 `knowledge_unavailable`
  （"项目存在但没建库"）。两类拒绝**不混用**同一提示。

三条硬边界：

- **只读**：模块里只有 `resolve_kb_root` / `load_project_md` / `load_facts` /
  `search_project` 四个调用，没有任何写盘原语（`tests/test_kb_tool.py` 用 AST 守）；
- **不猜项目**：`project` 必填；未知 / 歧义 / 未建库 / 目录不存在 ⇒ 各自报错，**不回落**当前目录，
  也不拿团队知识库顶替 —— 猜错等于把别人的知识当本项目的答案；
- **不给半截**：超限入口整份拒绝（截断后的 MOC 会缺索引条目，读它的人以为自己看全了）。

状态图标 `📔`（`tool.label.knowledge`：知识库 / knowledge）；`view` 走查看类图标例外 `👀`。

## 十一、验证

```bash
pytest tests/test_kb_search.py tests/test_kb_tool.py -q
python -m shepherd.locales check
```

- 中文两字词命中，命中形状恰好四键、`path` 相对且不含 `..`；
- 路径过滤（单串 / 序列）生效，过滤后不混入别的分区；
- 超时 ⇒ 空列表；`rg` 缺失 ⇒ 降级扫描，与 rg 路径的 `(path, line)` 逐条一致；
- `PROJECT.md` 超限 ⇒ 拒绝加载 + 告警，检索仍然可用；
- `facts.yaml` 形状不对 ⇒ 明确报错；未知分区保留；
- 按 `project_id`（以及 `project_key` / 项目名引用）能找到绑定库；未建库 ⇒ 本地化提示
  （不自动建库）；未知引用 ⇒ `project_not_found`；歧义引用 ⇒ `project_ambiguous` + 候选；
- 工具层：`view` / `search` 各一条正向用例，入口超限与缺失各一条降级用例，
  加「跑完目录树逐文件不变 + `project_kb` 绑定不变」的只读判据。
