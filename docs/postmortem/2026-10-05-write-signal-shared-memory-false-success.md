# 复盘：write_signal 共享记忆的「假成功」—— 缺 import 触发被吞掉的 NameError

> **面向读者**：维护记忆层、共享感知与工具系统的贡献者。
> **前置阅读**：[会话与记忆](../design/session-and-memory.md)、[工具系统](../design/tool-system.md)。
> **影响等级**：高（静默数据丢失：共享记忆从未落到游标表，写入方却一直收到成功）｜ **状态**：已修复。

---

## 一、现象

`write_signal(signal_type="shared_memory", ...)` 返回：

```
✅ 信号已写入共享层 (id=…, type=shared_memory)
```

但 `shared_memories` 表**不新增行**。该表正是共享感知的游标数据源
（`src/shepherd/context/builder.py` 的共享信号注入按 `created_at` 游标读取）
⇒ 写入方以为共享成功，接收方**永远感知不到**这条记忆。

## 二、影响

- **静默数据丢失**：信号本体落在 `memories`（`layer='shared'`），但游标表不落 ⇒ 感知链路断在中间。
- **不可诊断**：没有日志、返回值也不提示失败，写入方无从察觉。
- 表内既有行（`knock` / `approval_request` 等）来自其它模块的直写路径，与本工具无关 ——
  表面上「表里有数据」，反而掩盖了缺陷。

## 三、根因

`src/shepherd/tools/write_signal.py::_sync_to_shared_memories` 用了 `os.path.expanduser`，
但模块**从未 `import os`** ⇒ 每次调用抛 `NameError`；该异常又被同函数的
`except Exception: pass` **静默吞掉**。

两族缺陷叠加：

1. **用了未导入的名字**（`NameError`）⇒ 功能从未生效；
2. **`except: pass` 静默吞异常** ⇒ 上层收到「假成功」。

逐模块 import 冒烟只覆盖**模块级**名字，抓不到「只在函数体里使用、且调用被
`try/except` 吞掉」的名字 —— 这类盲区需要静态扫描补刀（见第五节）。

## 四、修复

1. **路径走统一出口**：改用 `paths.get_memory_db_path()`（认 `SHEPHERD_DB_PATH` /
   `SHEPHERD_HOME`），**不再手拼** `~/.shepherd/...`。
   这一点不能只补一行 `import os` 了事：硬编码路径会绕过测试隔离，把同步写到**真实生产记忆库**。
2. **失败不静默**：`except Exception` 记 `WARNING`，并返回 `None` 让上层如实回报；
   工具返回值在同步失败时给出 `⚠️` 而非 `✅`。重复写入（同 `source_agent` + `predicate`
   + `object`）视为幂等，不算失败。

## 五、防复发

- **行为护栏**：`tests/test_write_signal_shared_memory.py` —— 断言 `shared_memory`
  信号真的落 `shared_memories`；`target_agent` 决定 `scope`（空 ⇒ `team`，有值 ⇒
  `agent:<id>`）；同步失败时**有日志 + 返回值不再报全成功**。
- **静态护栏**：`tests/test_import_smoke.py::test_no_used_but_never_bound_names` ——
  用 stdlib `symtable` **递归所有嵌套作用域**，找「被引用、是全局引用、但模块顶层从未绑定」
  的名字，补上逐模块 import 的盲区（带正反对照用例）。注意**必须递归子表**：module
  顶层表看不到只在嵌套作用域里引用的名字。
- **验证方式**：

  ```
  PYTHONPATH=src:. python -m pytest tests/test_write_signal_shared_memory.py tests/test_import_smoke.py
  ```
