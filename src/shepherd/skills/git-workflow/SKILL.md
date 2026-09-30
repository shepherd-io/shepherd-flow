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
- `style` — formatting / whitespace (no behavior change)
- `build` — build system or external dependencies
- `revert` — reverts a previous commit

This list is the **enforced** set — the `commit-msg` hook below rejects anything
else. Subject: imperative mood, no trailing period.

### Scope (optional)

`type(scope):` — scope is a **short identifier for the affected area**:
`gateway`, `memory`, `security`, `tools`, `flow`, `cli`, `paths`, `docs`, …
Omit it when the change really is repo-wide (`docs: …`, `chore: …`).

### Multi-line Body

Wrap at **72 characters**. When a commit carries more than one change, use one
bullet per change — the body is what a reviewer reads when the subject is not
enough:

    fix(memory): handle NULL values in the memories table

    - Guard `recall()` against rows with a NULL `content` column
    - Backfill the migration for rows already written with the old shape
    - Add a regression test for the empty-content path

    Closes #42

### Linking Issues

In the commit body or footer:

    Closes #42          # closes the issue when merged
    Fixes #42           # same effect
    Refs #42            # references without closing
    Co-authored-by: Name <email>

Only **public** issue numbers go in a commit message. Internal identifiers
(story ids and any private numbering) stay in the internal tracker and never
reach a commit message or the public repo.

### One commit, one scope (project rule)

**The subject must cover the full scope of the commit.** A semantic change that
spans modules (for example the runtime-identity call site `_current_profile`)
must be either **split into its own commit** or **named in the subject** —
otherwise an audit that reads the subject alone will miss it.

Examples:
```bash
git commit -m "feat(gateway): add FeishuAdapter WebSocket support"
git commit -m "fix(memory): handle NULL values in memories table"
git commit -m "docs: update flow engine design"
```

## Common Operations

```bash
# Create feature branch
git checkout -b feat/process-engine develop

# Merge after development
git checkout develop
git merge feat/process-engine
git branch -d feat/process-engine

# Undo
git checkout -- <file>          # discard working tree changes
git reset HEAD <file>            # unstage
git reset --soft HEAD~1          # undo last commit (keep changes)
```

## Version Tags

```bash
git tag -a v0.1.0 -m "First public release"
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
