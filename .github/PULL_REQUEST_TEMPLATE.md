## What does this PR do?

<!-- Describe the change clearly. What problem does it solve? Why is this approach the right one? -->



## Related Issue

<!-- Link the issue this PR addresses. If no issue exists, consider creating one first.
     Use `Closes #N` / `Fixes #N` to close it on merge, `Refs #N` to reference without
     closing. Public issue numbers only — internal identifiers never appear here. -->

Fixes #

## Type of Change

<!-- Check the one that applies. -->

- [ ] 🐛 Bug fix (non-breaking change that fixes an issue)
- [ ] ✨ New feature (non-breaking change that adds functionality)
- [ ] 🔒 Security fix
- [ ] 📝 Documentation update
- [ ] ✅ Tests (adding or improving test coverage)
- [ ] ♻️ Refactor (no behavior change)
- [ ] 🎯 New flow / skill

## Changes Made

<!-- List the specific changes. Include file paths for code changes. -->

-

## How to Test

<!-- Steps to verify this change works. For bugs: reproduction steps + proof that the fix works. -->

1.
2.
3.

## Checklist

<!-- Complete these before requesting review. -->

### Code

- [ ] I've read [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md)
- [ ] My commit messages follow [Conventional Commits](https://www.conventionalcommits.org/) (`fix(scope):`, `feat(scope):`, etc.)
- [ ] No internal task / card / story ids or internal agent names appear in commits, code, or docs
- [ ] `bash scripts/dev-preflight.sh push` passes locally (or `... commit` before each commit)
- [ ] My commit subjects cover the **full scope** of each commit (cross-module changes are split out or named in the subject)
- [ ] My PR contains **only** changes related to this fix/feature (no unrelated commits)
- [ ] `python -m pytest tests/ -q` passes
- [ ] I've added tests for my changes (required for bug fixes, strongly encouraged for features)
- [ ] `python -m compileall -q src` and `python -c "import shepherd"` pass

### i18n & Documentation

- [ ] New user-facing strings go through `LocaleManager` — no hardcoded bilingual strings
- [ ] `python -m shepherd.locales check` passes (both `en.yaml` and `zh.yaml` updated)
- [ ] I've updated relevant documentation (README, AGENTS.md, docstrings) — or N/A

### Security

- [ ] Security-sensitive changes route through SelfGuard / approval engine (or N/A)

## Screenshots / Logs

<!-- If applicable, add screenshots or log output showing the fix/feature in action. -->
