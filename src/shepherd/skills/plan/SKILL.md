---
name: plan
description: >-
  Plan mode — write actionable markdown plans before coding.
  Research codebase, design approach, create bite-sized tasks.
  Use when building multi-step features or breaking down complex requirements.
shepherd_category: capability
capability_contract: {}
---

# Plan Mode

## Core Principle

Before writing code, create a plan. A good plan makes implementation obvious.

## When to Use

- Multi-step features (3+ files or steps)
- User explicitly asks for a plan
- Delegating complex work

## Process

### 1. Research the Codebase

Use `search_files` and `read_file` to understand:

- Project structure: `search_files("*.py", target="files", path="src/")`
- Similar patterns: `search_files("target_pattern", path="src/", file_glob="*.py")`
- Key files: `read_file("src/core/important.py")`

### 2. Design the Approach

Decide architecture, file organization, dependencies, and testing strategy.

### 3. Write the Plan

Save to `{workspace}/plans/YYYY-MM-DD_HHMMSS-<slug>.md` with `write_file`.

Include:
- **Goal** — one sentence
- **Architecture** — 2-3 sentences
- **Files to create/modify** — exact paths
- **Step-by-step tasks** — bite-sized (2-5 min each)
- **Verification** — how to confirm success

### 4. Track Progress

Use `todo` to create a task list from the plan's steps.

## Task Granularity

Each task = one action:

```
✅ Good: "Create TodoStore class in todo_tool.py"
❌ Bad:  "Build todo system"
```

## Output Format

```markdown
# [Feature Name] 实现计划 · Implementation Plan

**目标 · Goal:** One sentence
**架构 · Architecture:** 2-3 sentences
**技术栈 · Tech Stack:** Python, Shepherd

---

### Task 1: Descriptive Name
- Create: `exact/path.py`
- Code: (complete, copy-pasteable)
- Verify: `pytest tests/test_xxx.py -v`

### Task 2: ...
```

## Principles

- DRY — Don't repeat yourself
- YAGNI — Only what's needed now
- Exact paths — never "somewhere in src/"
- Complete code — copy-pasteable, not "add validation"
- Bite-sized — 2-5 minutes per task

**A good plan makes implementation obvious.**
