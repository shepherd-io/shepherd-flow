# ADR-A076: 代码执行改「正证明只读」，且形态识别先于一切判据

- **ID**：ADR-A076
- **Date**：2026-12-12
- **Status**：superseded（见本文上方最新条目；本条的取源与只读证明保留，`write`/`unknown` 的文本兜底与 L3 豁免缺口由新条收口）· 原落地（[自我防护与审批 · §4.5](../security/self-guard.md#45-code-exec-只读证明v40) · `src/shepherd/security/self_guard.py`（`_extract_code_exec_source` / `classify_code_exec` / `_code_exec_read_pass_result`）、`tests/test_self_guard_code_exec.py`、`locales/{en,zh}.yaml::security.code_exec_read_pass`）
- **Superseded by**：ADR-A086
- **Context**：代码执行类命令（`python3 -c` / `python3 -m` / `perl -e`）的写入路径由代码任意拼装，早期的处置是「命中 `python3 -c` 之后拿**命令全文**找保护路径」—— 判据看着保守，实际两个方向都错：(a) **形态漏判**，`python3 - <<'PY'` 与 `echo … | python3 -` 一种都不识别，同一段代码换个写法即绕过；(b) **反向误伤**，纯只读查询被当作「可能的写」，一律按身份判据拦，与「读永远放行」的设计原则冲突。备选方案有三：(1) **补写 token 黑名单**（把 `INSERT/DELETE/DROP` 等再列一堆）—— 黑名单天然不完备（`WITH … DELETE`、`PRAGMA` 赋值、`exec()` 里再拼），且「没命中黑名单」会被当成「已证明安全」，把失败方向搞反；(2) **一律拦（连只读也拦）**—— 简单，但让「查审计库」「核对 schema」这类基本只读动作都要审批，模型会转而寻找绕路；(3) **正证明**：只有能从源码完整证明「只读」才放行，证明不了一律维持拦截。
- **Decision**：走**正证明**，并把**形态识别**提到分类之前（形态不统一，分类就没有统一输入）：
  1. **先统一取源**（`_extract_code_exec_source`）：token + heredoc 解析出一份 `(source, form)`，`-c` / heredoc / 管道字面量共用同一解析路径 ⇒ **同源同判**；`-m` / `- < file` / 脚本文件识别为代码执行但源码为空 ⇒ `unknown`（**不读文件内容再执行** —— 那只是把绕过挪个位置）。
  2. **再正证明**（`classify_code_exec` → `read` / `write` / `unknown`）：`ast` 白名单（`import sqlite3` / 字面量赋值 / `execute`-`fetchone`-`fetchall`-`print` 调用链）＋ 只读连接（`file:…?mode=ro` 或 `immutable=1` 且 `uri=True`）＋ 常量 SQL 的词法检查（`SELECT` / `EXPLAIN` / 只读 `PRAGMA`）。任何一步证不出来 ⇒ `unknown`；出现写 SQL ⇒ `write`（明确写意图，不是「不确定」）。
  3. **放行必留痕**：只有 `read` **且**命令文本命中保护范围才放行并落 `self_guard_events`（与 git 放行留痕同一口径）；未命中保护范围的只读返回「普通放行」，零审计噪音；`write` / `unknown` **逐字沿用**旧判据（文本兜底 ＋ 身份判据），一条都不放宽。
- **Consequences**：heredoc 与管道形态从「完全不识别」变为「同源同判」，`-m` / 脚本文件从「静默放过」变为「按未证明处理」；只读查询（含 `PRAGMA quick_check`）可以放行且可追溯（形态 / 依据 / ≤120 字符命令摘要写进 reason，正文与源码不进卡片）。代价与已知限制：证明面**只覆盖 sqlite3 只读形态**，`pandas.read_sql`、`subprocess` 包装、`bash -c 'python -c …'` 这类嵌套形态仍是 `unknown` ⇒ 保持拦截（代价是多一次审批，方向安全）；`perl -e` 即使取到源码也必然是 `unknown`（分类器只认 Python AST）；`unknown` 的失败方向是「拦」，因此新增只读用法需要扩展分类器而不是加特例。
- **Related**：[security/self-guard.md §4.5](../security/self-guard.md#45-code-exec-只读证明v40)、[security/developer-mode.md](../security/developer-mode.md)（同一套「放行必留痕」口径）、`src/shepherd/security/self_guard.py`、`tests/test_self_guard_code_exec.py`
