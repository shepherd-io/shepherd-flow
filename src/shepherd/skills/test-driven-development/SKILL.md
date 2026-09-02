---
name: test-driven-development
description: >-
  Test-Driven Development — RED-GREEN-REFACTOR cycle. Write tests first,
  watch them fail, then write minimal code to pass. Use for new features,
  bug fixes, and behavior changes.
shepherd_category: capability
capability_contract: {}
---

# Test-Driven Development (TDD)

## Iron Law

```
NO PRODUCTION CODE WITHOUT A FAILING TEST FIRST
```

If you wrote code before the test, delete it. Start over.

## RED-GREEN-REFACTOR Cycle

### RED — Write a Failing Test

Write one minimal test showing what should happen, then watch it fail:

1. `write_file` → create the test file
2. `terminal` → run it: `pytest tests/test_xxx.py::test_name -v`
3. **Confirm** it fails because the feature is missing

Test passes immediately? You're testing existing behavior. Fix the test.

### GREEN — Minimal Code

Write the simplest code to pass the test. Nothing more:

1. `write_file` or `patch` → add minimal implementation
2. `terminal` → run the specific test: `pytest tests/test_xxx.py::test_name -v`
3. `terminal` → run **all** tests: `pytest tests/ -q`

**Cheating is OK in GREEN:** hardcode values, copy-paste, skip edge cases. Fix it in REFACTOR.

### REFACTOR — Clean Up

After green only, with `patch`:
- Remove duplication
- Improve names
- Extract helpers
- Simplify expressions

Keep tests green throughout. Don't add new behavior.

### Repeat

Next failing test for next behavior. One cycle at a time.

## Tracking

Use `todo` to track the cycle:

```
{"id": "1", "content": "Write failing test for X", "status": "pending"}
{"id": "2", "content": "Implement X to pass test", "status": "pending"}
{"id": "3", "content": "Refactor X", "status": "pending"}
```

## Why Test-First

Tests written after code pass immediately — that proves nothing. Test-first forces you to see the test fail, proving it actually tests something. It also discovers edge cases before implementation.

## Red Flags — STOP

If you catch yourself thinking any of these, start over with TDD:

- "Quick fix for now, test later"
- "Too simple to need a test"
- "I already manually tested it"
- "One more fix, then I'll write tests"
- "Tests after achieve the same goals"

**All of these mean: Delete code. Start over with TDD.**
