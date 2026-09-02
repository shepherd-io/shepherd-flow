---
name: git-workflow
description: >
  Git version control workflow for Shepherd development. Covers branch
  strategy (develop/master), Conventional Commits, version tagging,
  commit-msg hooks, and release process. Use when working with git,
  committing code, creating branches, tagging releases, or setting up
  repository hooks.
shepherd_category: capability
capability_contract: {}
---

# Git Workflow

## Branch Strategy

```
master    — release only, never commit directly
  │
  └── develop — main development branch
        │
        ├── feat/xxx  — feature branches (cut from develop, merge back)
        ├── fix/xxx   — bugfix branches
        └── chore/xxx — maintenance branches
```

**Rules**:
- `master` only accepts merges from `develop`, never direct commits
- `develop` is the daily development branch
- Feature branch naming: `feat/<name>`, `fix/<name>`

## Initializing a Repository

```bash
cd /path/to/project
git init
git checkout -b develop

# Create .gitignore (see template below)
# First commit
git add .
git commit -m "chore: initial commit"
```

## .gitignore Template

```
# Python
__pycache__/
*.py[cod]
*.egg-info/
dist/
build/
.venv/
venv/

# Secrets
.env
*.key
*.pem

# IDE
.vscode/
.idea/

# Database
*.db
*.db-journal
*.db-wal

# OS
.DS_Store
Thumbs.db
```

## Conventional Commits

Format: `type(scope): description`

Types:
- `feat` — new feature
- `fix` — bug fix
- `refactor` — code restructure (no behavior change)
- `docs` — documentation
- `test` — tests
- `chore` — maintenance/dependencies/tools
- `perf` — performance optimization

Examples:
```bash
git commit -m "feat(gateway): add FeishuAdapter WebSocket support"
git commit -m "fix(memory): handle NULL values in memories table"
git commit -m "docs: update Phase 3 design document"
```

## Common Operations

```bash
# Create feature branch
git checkout -b feat/phase4-engine develop

# Merge after development
git checkout develop
git merge feat/phase4-engine
git branch -d feat/phase4-engine

# Undo
git checkout -- <file>          # discard working tree changes
git reset HEAD <file>            # unstage
git reset --soft HEAD~1          # undo last commit (keep changes)
```

## Version Tags

```bash
git tag -a v0.1.0 -m "Phase 0-3 complete, internal trial"
git push origin v0.1.0
```

## Commit-msg Hook

Create `.git/hooks/commit-msg`:

```bash
#!/bin/bash
MSG=$(cat "$1")
PATTERN='^(feat|fix|refactor|docs|test|chore|perf|style|build|revert)(\([a-z0-9_-]+\))?: .+'

if ! echo "$MSG" | grep -qE "$PATTERN"; then
    echo "❌ Commit message format error"
    echo "Correct format: type(scope): description"
    exit 1
fi
```

```bash
chmod +x .git/hooks/commit-msg
```
