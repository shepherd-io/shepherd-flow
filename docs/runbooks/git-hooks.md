# 提交前检查（git hook）

## 为什么要装

`scripts/prepush-redline-check.sh` 是**手动**门禁 —— 它只在你想起它的时候跑。
红线出现在一次忘记跑的推送里，就永远留在历史中了。把它挂成 `pre-push` hook，
「忘了跑」这条路径就不存在了。

## 安装（每个仓库一次）

```bash
cd <repo>
bash scripts/install-git-hooks.sh      # 设置 core.hooksPath=.githooks
```

装完验证：

```bash
git config --get core.hooksPath      # => .githooks
```

⚠️ 设了 `core.hooksPath` 之后，`.git/hooks/` 下的 hook **不会**再被执行 ——
`scripts/install-inventory-hook.sh` 已经跟着这条规则走（写进 `.githooks/post-commit`）。

## 它做什么

`pre-push` 调 `scripts/prepush-redline-check.sh`，扫描范围是**未推送提交**
（`origin/main..HEAD`）：

- 命中红线 ⇒ 脚本非零退出 ⇒ **push 被拒**
- 零命中 ⇒ 放行
- 仓库里没有该脚本 ⇒ 打印一行「跳过」并放行（不挡无关仓库）

## 私有词表

私有词表不进仓库，路径由 `REDLINE_PRIVATE_PATTERNS` 指定，或放在
`scripts/redline-private.patterns`（软链到仓库外）。**linked worktree 里没有这个文件**
（不共享被 gitignore 的本地文件）时，脚本会经 `git-common-dir` 回退读主 checkout 的同名
文件 —— pre-push 门禁因此在 worktree 里与主 checkout 同档。公开 clone 两侧都没有，
仍只跑通用层。没有加载私有词表时脚本会明确提示「仅运行通用规则」—— 那种结果
**不能**当作「已通过」。

## 绕过

```bash
git push --no-verify
```

会绕过**所有** hook。只在明确知道后果时用；绕过之后再补检查没有意义 ——
红线已经进历史了。
