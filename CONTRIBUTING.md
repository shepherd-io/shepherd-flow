# Contributing to Shepherd

Thank you for contributing to Shepherd — the agent framework where processes grow. 🌱

This guide covers the development workflow, code standards, and what you need to do to get a PR merged. For the architecture overview, read [AGENTS.md](AGENTS.md) first — it is the canonical map for AI coding assistants and humans alike.

---

## Contribution Priorities

We value contributions in this order:

1. **Bug fixes** — crashes, incorrect behavior, data loss. Always top priority.
2. **Security hardening** — prompt injection, path traversal, privilege escalation, self-modification guardrails. See [Security](#security).
3. **Reliability** — retry logic, error handling, graceful degradation, session lifecycle correctness.
4. **New flows / skills** — process-type skills that teach the framework new workflows. See [Flows and Skills](#flows-and-skills).
5. **Performance** — context management, memory engine, gateway throughput.
6. **Documentation** — fixes, clarifications, new examples.

Before opening an issue or PR, search [existing issues](https://github.com/shepherd-io/shepherd-flow/issues) to avoid duplicates.

---

## Development Setup

### Prerequisites

| Requirement | Notes |
|-------------|-------|
| **Git** | Standard git workflow |
| **Python 3.14.7** | Required by `pyproject.toml` (`>=3.14,<3.15`); the bundled runtime pin |
| **pip / venv** | Use Python 3.14.7; 3.11–3.13 are not supported |

### Install

```bash
git clone https://github.com/shepherd-io/shepherd-flow.git
cd shepherd-flow
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

### Configure

Copy the template and fill in your LLM API key:

```bash
cp .env.example .env
# edit .env — add your API key, e.g. SHEPHERD_API_KEY=...
```

Shepherd keeps **behavior configuration in YAML** (`profile.yaml` / `defaults.yaml`) and **secrets in `.env`**. Never put non-secret config in `.env`, and never commit real credentials.

---

## Project Layout

```
src/shepherd/
├── cli.py                 # CLI entry point (python -m shepherd.cli)
├── core/                  # Agent loop, LLM, context, memory
├── gateway/               # Feishu / CLI / Flute adapters, run_feishu.py
├── skills/                # Three-tier skill system (knowledge / capability / process)
├── locales/               # i18n: en.yaml + zh.yaml (both are source of truth)
├── security/              # SelfGuard, approval engine
├── paths.py               # Unified path resolution (env-overridable)
└── _feishu_bridge.py      # Flute → Feishu bridge (single shared module)

tests/                     # pytest suite
locales/                   # en.yaml / zh.yaml at repo root (mirrors src)
```

---

## Running Tests

Test, lint, locale-sync and duplication-check commands are owned by
[AGENTS.md → Key Commands](AGENTS.md#key-commands); the test-writing invariants are owned by
[AGENTS.md → Testing](AGENTS.md#testing). Run them from there so there is exactly one place to
keep them correct.

## i18n: Bilingual Locales (Mandatory)

Shepherd is bilingual by design: user-facing strings go through `LocaleManager` and land in
**both** locale files, never as hardcoded `"中文 · English"` strings. The key rule, the key
namespaces and the verification command are owned by
[AGENTS.md → i18n](AGENTS.md#coding-conventions); the PR checklist below points back to them.

---

## Flows and Skills

The three-tier contract (knowledge / capability / process / meta) is documented in
[AGENTS.md → Skill System](AGENTS.md#skill-system). What matters when contributing:
every `SKILL.md` must carry a `shepherd_category`, and a process skill must also carry a
valid flow template. Run the validators:

```bash
python -m shepherd.skills.contract_validator   # contract checks
python -m shepherd.skills.flow_validator       # flow step checks
```

New process skills are **the most valuable contribution type** — they teach the framework
a new way to work. Use `create-flow` to build one; do not hand-roll the step format.

---

## Code Style

Code standards (type hints, imports, indentation, path resolution, SQLite settings, i18n)
are owned by [AGENTS.md → Coding Conventions](AGENTS.md#coding-conventions) and checked by the `Lint` workflow (`python -m compileall -q src` plus an import smoke test). This section covers only the **commit** contract.

### Commit messages

Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/):

- `feat(scope): description` — new capability
- `fix(scope): description` — bug fix
- `refactor(scope): description` — no behavior change
- `docs(scope): description` — documentation
- `chore(scope): description` — housekeeping
- `perf` / `test` / `style` / `build` / `ci` / `revert` — also accepted by the preflight message check

`scope` is a **short identifier for the affected area** (`gateway`, `memory`,
`security`, `tools`, `flow`, `cli`, `paths`, `docs`) — omit it for repo-wide changes.

Examples from the history: `feat(flow): Flow 命名统一 -flow 后缀`, `fix(gateway): on_msg 改 fire-and-forget`, `refactor(paths): 开源适配 - 43 处硬编码路径配置化`.

**Multi-line body** — wrap at 72 characters, one bullet per change; **link the issue**
with `Closes #N` (closes on merge) / `Fixes #N` (same) / `Refs #N` (reference only) in
the body or footer. Public issue numbers only — internal identifiers (story ids,
private numbering) never go into a commit message or the public repo:

    fix(memory): handle NULL values in the memories table

    - Guard `recall()` against rows with a NULL `content` column
    - Add a regression test for the empty-content path

    Closes #42

**Public records only** — commit history is a public record:

- Reference issues with `Refs #N` / `Closes #N` / `Fixes #N`; `feat` commits
  **must** carry one (a new capability needs a public issue to explain it).
- Never put internal task / card / story ids, internal agent names, or private
  numbering in a message. Keep the internal mapping outside the repository.
- Generated merge / revert commits are exempt; they were not authored here.

**One commit, one scope** — the subject must cover **everything** the commit touches.
A semantic change that spans modules must be split into its own commit or named in the
subject; otherwise an audit that reads only the subject will miss it.

Keep a change reviewable: above roughly 800 changed lines (or 500 for complex logic),
stage the work as a series of smaller PRs rather than one large diff.

### Commit identity on merges

A human-created commit must have the **same author and committer** (`preflight` checks
this on the PR head). A GitHub-side rebase merge is different: GitHub keeps the PR
author but may write itself as the committer (`GitHub <noreply@github.com>`). That
address is a platform identity, not a mailbox.

The `Identity Audit` workflow runs on pushes to `main` and accepts exactly two forms:

- `author == committer` — a human-created commit;
- `committer == GitHub <noreply@github.com>` and the subject ends with `(#N)` — a
  platform merge of PR `N`.

Any other mismatch fails. PRs are merged with **rebase** (see [Pull Request Workflow](#pull-request-workflow));
do not use "Create a merge commit". Keep PR commit subjects ending with `(#N)` so a
platform-generated commit also passes the audit. Do not relax the auditor to accept
merge commits.

Code and CLI stay English; user-facing strings are bilingual via `locales` (see above).

### Preflight

[`scripts/dev-preflight.sh`](scripts/dev-preflight.sh) is the single executable gate for
humans and coding agents. It wraps the redline scanner and adds the public-record rules
above, so contributors and CI agree on the same verdict:

    bash scripts/dev-preflight.sh start     # checkout sanity + read order
    bash scripts/dev-preflight.sh commit    # staged diff (before you commit)
    bash scripts/dev-preflight.sh push      # unpushed commits: messages + redline

Exit codes: `0` pass, `1` rule violation, `2` usage / environment error / empty scan
(an empty scan is **not** a pass).

The redline scanner has two layers: a generic layer shipped in this repository, and a
private layer that stays on your machine (`REDLINE_PRIVATE_PATTERNS`, see
[`scripts/README.md`](scripts/README.md)). Never commit the private lexicon.

Multi-line messages: write the body to a file and use `git commit -F <file>`. Some agent
shells garble multi-line `-m` arguments; `dev-preflight.sh check-message --message <file>`
validates the same file before you commit.

**Agent hooks** — point your runtime's pre-tool hook at the same script and fail closed:
block `git commit` / `git push` unless `commit` / `push` returns 0. CI runs
`dev-preflight.sh ci --base origin/<base>` on every pull request as the backstop.

## Code Duplication Check (jscpd)

Shepherd uses [jscpd](https://github.com/kucherenko/jscpd) (v5, Rust engine) as the
copy/paste detector — no Java required. CI runs it as an **incremental gate** on every PR
(`.github/workflows/dup-check.yml`): it compares against `origin/main` and fails only when
the PR introduces **more than 3 new clone groups** — historical duplication is not in scope.

Run the same check locally before committing changes under `src/`. The command itself
(`--min-tokens 100`, baseline from `origin/main`, fail on >3 new clones) is kept in
[AGENTS.md → Key Commands](AGENTS.md#key-commands), so it is not duplicated here.

- Baseline snapshot for the historical-debt cleanup effort: **5 clones / 102 lines /
  0.27% duplicated** at the Sep 2026 baseline — all same-file self-duplicates

> ⚠️ jscpd markdown quirk: the markdown tokenizer **self-matches** ```-fenced code blocks
> whose content looks like markdown (headings / bullet lines), reporting the same block
> twice as a clone — a false positive, not real duplication. Workaround used in repo docs:
> keep such templates as 4-space indented code blocks instead of ``` fences (renders
> identically, not double-tokenized). If you must use a ``` fence in a skill/markdown doc,
> expect 1-2 false-positive clones per fenced block and mention it in the PR.

---

## Security

Shepherd's two load-bearing security mechanisms — **SelfGuard** (tool-level interception of
self-restart / self-modification / protected-directory writes, gated by flow mode) and the
**approval engine** (P0/P1/P2 risk-graded cards for sensitive operations) — and the rule that a
new tool or shell-capable path must route through them are documented in
[AGENTS.md → Approval Engine & SelfGuard](AGENTS.md#approval-engine--selfguard). Do not weaken
either. Report vulnerabilities per [SECURITY.md](SECURITY.md).

---

## Documentation

Documentation is **part of the codebase** — same PR, same review. Changing a mechanism means
updating its design doc in the same PR; decisions that move architecture boundaries, contracts or
cross-module behavior get a new decision file under `docs/adr/` (`python3 scripts/adr.py new <slug>`;
index and writing guide in [docs/ADR.md](docs/ADR.md)).

- Doc types, reading order, the document ↔ code map and the **writing rules** (resolvable
  citations, verification steps, no secrets / environment-specific paths / internal instance
  names) live in [docs/README.md](docs/README.md) — read it before writing.
- The pre-push leak scanner — what it checks, how to run it, and where its word lists and inline
  exemptions are configured — is documented in [AGENTS.md → Documentation](AGENTS.md#documentation).

This guide does not restate any of it.

---

## Pull Request Workflow

1. **Fork & branch** — work on a feature branch, keep PRs focused on one change.
2. **Test** — run the full suite before pushing.
3. **Locales** — run `python -m shepherd.locales check`; update both `en.yaml` and `zh.yaml`.
4. **Lint** — `python -m compileall -q src` and `python -c "import shepherd"`.
5. **Open the PR** — fill out [PULL_REQUEST_TEMPLATE.md](.github/PULL_REQUEST_TEMPLATE.md). Reference the issue it fixes.
6. **CI** — tests, locales check, and lint run automatically. All must pass. PRs that only change Markdown files (`*.md` and similar) still trigger the workflows so required checks are reported, but the expensive test, lint, locales, and duplicate-check steps are skipped; `docs-check`, `records`, and `common-ancestor` always run. Non-Markdown files under `docs/` (such as API contracts) still run the full suite.
7. **Never rewrite shared history by default** — `main` is **append-only** for normal work: no force-push, no rebase, no amending already-pushed commits. Rewriting is allowed only for **your own unpushed commits** and **your own unmerged branches**. Fix anything already published with a **new commit**, never by rewriting. **Exception:** a maintainer may authorize a one-time structural rewrite (for example, linearizing mistaken merge commits) only after pushing remote backups of `main` and affected tags, confirming the final tree is unchanged, and updating tags/releases; see [docs/maintenance/history-policy.md](docs/maintenance/history-policy.md).
8. **Merge with rebase** — PRs are merged with **rebase**, keeping `main` linear; do not use "Create a merge commit". API automation uses `merge_method=rebase`. Keep the PR commit subject ending with `(#N)`. If a merge commit is genuinely required, it must be **explicitly authorized by a human maintainer**; without that authorization, always rebase (all automation defaults to rebase).
9. **Automated workspaces do not push** — work executed inside an automated or card-scoped workspace stays local: it commits locally and **never pushes to `main`**. The push to `main` happens only after a human maintainer's explicit approval, and the maintainer runs it. Hand such work off as local commits (or a branch) instead of pushing it yourself.

### Checklist before requesting review

- [ ] I've read [AGENTS.md](AGENTS.md) and this guide
- [ ] Commit messages follow Conventional Commits
- [ ] Full test suite passes (commands: [AGENTS.md → Key Commands](AGENTS.md#key-commands))
- [ ] `python -m shepherd.locales check` passes (both locale files updated)
- [ ] `python -m compileall -q src` and `python -c "import shepherd"` pass
- [ ] New user-facing strings go through `LocaleManager`
- [ ] Security-sensitive changes route through SelfGuard / approval engine (see [Security](#security))
- [ ] Docs updated in the same PR if a mechanism changed (see [Documentation](#documentation))
- [ ] No rewrite of shared history (append-only `main`; my branch only)
- [ ] PR merged with rebase; no merge commit introduced
- [ ] Tests added for new behavior (required for bug fixes, encouraged for features)

---

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
