---
name: systematic-debugging
description: >-
  4-phase root cause debugging. Understand bugs before fixing — reproduce,
  isolate, hypothesize, fix with a regression test. Use for test failures,
  unexpected behavior, performance problems, and build/integration issues.
shepherd_category: capability
capability_contract: {}
---

# Systematic Debugging

## Core Principle

Random fixes waste time and create new bugs. Always find root cause before attempting fixes.

## Iron Law

```
NO FIXES WITHOUT ROOT CAUSE INVESTIGATION FIRST
```

## The Four Phases

### Phase 1: Root Cause Investigation

**BEFORE attempting ANY fix:**

1. **Read error messages carefully** — use `read_file` on source files, `search_files` to find error strings
2. **Reproduce consistently** — use `terminal` to run the failing test or trigger the bug
3. **Check recent changes** — `terminal`: `git log --oneline -10`, `git diff`
4. **Gather evidence** — for multi-component systems, add diagnostic logs at each boundary
5. **Trace data flow** — use `search_files` to trace function calls and variable assignments upstream

**Completion checklist:**
- Error messages understood
- Issue reproduced
- Recent changes reviewed
- Root cause hypothesis formed

**STOP.** Do not proceed until you understand WHY.

### Phase 2: Pattern Analysis

1. Find working examples with `search_files`
2. Compare against references
3. Identify every difference between working and broken
4. Understand dependencies

### Phase 3: Hypothesis and Testing

1. Form a single hypothesis: "I think X is the root cause because Y"
2. Test minimally — one variable at a time
3. Verify before continuing
4. If wrong, form a new hypothesis

### Phase 4: Implementation

1. **Create failing test** — proves the bug exists
2. **Fix root cause** — one change at a time, no bundled refactoring
3. **Verify** — run the regression test + full suite

### The Rule of Three

If 3+ fixes fail → question the architecture, not the fix. Discuss with the user.

## Tracking

Use `todo` to track the 4 phases:

```
{"id": "1", "content": "Phase 1: Reproduce and understand bug", "status": "pending"}
{"id": "2", "content": "Phase 2: Analyze pattern and compare", "status": "pending"}
{"id": "3", "content": "Phase 3: Form and test hypothesis", "status": "pending"}
{"id": "4", "content": "Phase 4: Fix with regression test", "status": "pending"}
```

## Red Flags — STOP

- "Quick fix for now, investigate later"
- "Just try changing X and see"
- "I don't fully understand but this might work"
- "One more fix attempt" (when already tried 2+)

**All of these mean: Return to Phase 1.**

## Diagnostic Commands

```bash
# Recent logs
tail -100 logs/agent.log

# Run specific test
pytest tests/test_xxx.py -v --tb=long

# Run full suite
pytest tests/ -q
```

**No shortcuts. No guessing. Systematic always wins.**
