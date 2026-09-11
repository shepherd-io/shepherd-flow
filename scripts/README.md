# push 前红线复扫（scripts/prepush-redline-check.sh）

`prepush-redline-check.sh` 扫描**未推送范围**，找出不该公开的内容
（凭据、平台真实长 ID、内部文档编号、团队实例名、本机绝对路径……）。
命中即退出码 1，可挂到 git pre-push 钩子上直接阻断推送。

## 快速开始

    bash scripts/prepush-redline-check.sh [repo-path] [base-ref]
    bash scripts/prepush-redline-check.sh --selftest
    bash scripts/prepush-redline-check.sh --help

- `repo-path` 默认 `.`；`base-ref` 默认 `origin/main`
- 退出码: `0` 通过（可 push）；`1` 发现红线（禁止 push）；`2` 用法 / 环境错误

五步检查:

1. 未推送新增行（`git diff BASE..HEAD` 的 `+` 行）→ 通用层 + 私有层模式
2. 未推送 commit message
3. 工作区私有引用归属判定（逐行 `git blame`，区分已推送 / 未推送）
4. 已推送历史 message 仅记录（不追溯）
5. untracked 文件陷阱提醒（amend / rebase 时禁用 `git add -A`）

## 词表分层

### 通用层（内置于脚本，随仓库分发）

只放「任何使用本框架的项目都可能踩的坑」:

- 凭据 / 密钥: `sk-` 开头的 API Key、`AKIA` 访问密钥、`PRIVATE KEY` 块
- 平台真实长 ID: `cli_` / `oc_` / `ou_` / `flute_` 前缀 + 长度阈值
- 调试残留: dbg 短横线开关、方括号 dbg 前缀
- 绝对 home 路径: `/home/<user>/`、`/Users/<user>/`、Windows 盘符 Users 目录
  （可用 `REDLINE_HOME_PREFIXES` 追加自定义前缀，追加而非替换）
- 占位符白名单: 形如 `oc_xxxxxxxx` 的示例值不算红线

### 私有层（外置文件，不进仓库）

项目 / 团队特定信息: 内部文档编号引用、内部任务编号、团队实例名、
内部部署路径前缀、内部验证用语。

- 路径: 环境变量 `REDLINE_PRIVATE_PATTERNS`，默认 `<脚本目录>/redline-private.patterns`
- 格式: `<标签名><空格或制表符><正则>`，一行一条；`#` 开头为注释；正则用 POSIX ERE
- 模板: `scripts/redline-patterns.example`（只含占位示例，不含任何真实内部值）
- 标签名以 `@` 开头 = 该条额外用于第 3 步归属判定（适合引用型模式）
- **追加而非替换**: 私有层永远叠加在通用层之上，配置不会削弱通用层
- **缺失不静默**: 未加载私有词表时输出 `[i] 未加载私有词表，仅运行通用规则`

⚠️ 真实词表不要提交 —— `.gitignore` 已忽略 `redline-private.patterns`。

## 豁免机制（redline-ignore）

规则 / 规范文本经常需要**举反例**，而反例本身正好是模式要抓的字符串。
这时不要改写措辞，直接在行内标注豁免。两种写法，逐行生效:

- `<!-- redline-ignore -->` —— Markdown 友好，渲染时不可见
- 行尾 `# redline-ignore` —— 适合代码 / 配置文件

示例（下面两行本身就会命中模式，靠标记放行）:

    - 反例: 见 design-alpha-v1.2 <!-- redline-ignore -->
    config_path = "/home/alice/work/repo"   # redline-ignore

同一行去掉标记 → 立即命中，说明豁免是「逐行显式」而不是全局开关。

限制:

- 仅用于「规则 / 规范文本中展示违规样本」；**不得用于真实违规内容**
- **豁免不静默**: 被豁免的行会输出计数（`豁免 N 行（已跳过）`），便于审计
- 豁免是行级的，不会连带放过同一行的其它模式
  （这与占位符白名单不同 —— 白名单是整行过滤，只应用于示例值）

## 作为 git pre-push 钩子

`.git/hooks/pre-push`（记得 `chmod +x`）:

    #!/bin/sh
    repo="$(git rev-parse --show-toplevel)"
    exec "$repo/scripts/prepush-redline-check.sh" "$repo" origin/main

退出码 1 会中止 push。团队协作可用 `git config core.hooksPath <dir>` 统一分发。

## 自检

    bash scripts/prepush-redline-check.sh --selftest

覆盖通用层样本（正 / 负）、私有层样本（临时 fixture）、分层正确性、豁免用例、
示例模板可解析性。**改动脚本或词表后先跑自检**，再跑一次真实仓库扫描。

## 判定基准（v3）

红线不是「提到某个词」，而是**该引用能否在仓库内解析**:

- 合法（放过）: 仓库内相对链接、自指通用词
- 非法（命中）: 无法在仓库内解析的外部私有编号 / 版本引用

改 pattern 消除误报时，不要用白名单做「整行免检」—— 那会连带漏掉同行的真红线，
必须改 pattern 本身。

---

## 词表维护纪律

### 新增模式后必须跑一次全量扫描

未推送范围扫描（默认用法）**只能发现新产生的命中**。补全模式后必须对
**已追踪文件 + 全部历史**再扫一遍：

    # 当前工作树（已追踪文件）
    git ls-files -z | xargs -0 grep -lE "<新模式的标签>"

    # main 全历史逐提交
    for c in $(git rev-list main); do git grep -lE "<新模式>" $c 2>/dev/null; done

**原因（实测）**：首次补全「团队名 / 外部系统链接」模式后，一次全量扫描
就在**已推送内容**中发现 36 处此前从未被发现的内部标识——旧词表缺模式
等于**静默漏检**，而不是「没有风险」。

### 私密模式归私有层

团队名 / 实例名 / 租户域名 / 内部系统链接等**本身即敏感**的信息，
只能加进**本地私有词表**（`redline-private.patterns`，已 gitignore）；
只有「任何项目都可能踩的通用坑」才进脚本内置的通用层。

判据：**模式本身泄漏了会不会有害？会 → 私有层。**

### 模式必须特征化，禁止裸通用词

裸词（如单独的「设计文档」）会误伤合法自指表述，产生假阳性；
假阳性会掩盖真阳性。要求「词 + 编号 / 版本 / 路径特征」才算命中。

### 历史重写后的扫描基线

重写历史后 `origin/main` 与本地历史全部变化：

- **push 完成前**跑本脚本**必然报 exit 1**（基线仍指旧历史，全部提交被判为未推送）
  —— 这是重写场景的正常伪信号，不是真红线
- **push 完成后再跑**才准确（预期 `零红线 ✅`）

完整流程见 [历史重写规范](../docs/maintenance/history-rewrite.md)。
