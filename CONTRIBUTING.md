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
| **Python 3.11+** | Required by `pyproject.toml` |
| **pip / venv** | Any Python 3.11+ environment works |

### Install

```bash
git clone https://github.com/shepherd-io/shepherd-flow.git
cd shepherd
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

```bash
# Full suite
python -m pytest tests/ -q

# A single file
python -m pytest tests/test_self_guard.py -q
```

The suite uses `asyncio_mode = "auto"` (pytest-asyncio). Tests must not touch the network or real credentials — mock the LLM and adapters.

## i18n: Bilingual Locales (Mandatory)

Shepherd is bilingual by design — user-facing text must work in both Chinese and English. The `locales/` directory has **two source-of-truth files**:

- `locales/en.yaml`
- `locales/zh.yaml`

**Every new user-facing string must be added to BOTH files** with identical keys. Verify with:

```bash
python -m shepherd.locales check
```

This command fails if the key sets diverge or values contain mixed-language hardcoding. CI runs it on every PR.

Never hardcode bilingual strings like `"💾 记住 2 条 · Stored 2"` in code — always go through `LocaleManager` (`from shepherd.locales import LocaleManager`).

---

## Flows and Skills

Shepherd's skill system is three-tier and contract-validated:

- `knowledge` — reference material injected into the LLM catalog
- `capability` — tools/enhancements injected into the LLM catalog
- `process` — workflow skills executed by ProcessEngine (not LLM catalog)
- `meta` — framework-level injection

Every skill's `SKILL.md` must carry a `shepherd_category` field and a valid flow template if it is a process skill. Run the validators:

```bash
python -m shepherd.skills.contract_validator   # contract checks
python -m shepherd.skills.flow_validator       # flow step checks
```

New process skills are **the most valuable contribution type** — they teach the framework a new way to work.

---

## Code Style

- **Python 3.11+**, type hints encouraged.
- Format and lint with [ruff](https://docs.astral.sh/ruff/):

```bash
ruff check src tests
```

- Commit messages follow [Conventional Commits](https://www.conventionalcommits.org/):
  - `feat(scope): description` — new capability
  - `fix(scope): description` — bug fix
  - `refactor(scope): description` — no behavior change
  - `docs(scope): description` — documentation
  - `chore(scope): description` — housekeeping
  - `perf` / `test` / `style` / `build` / `revert` — also accepted by the `commit-msg` hook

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

  **One commit, one scope** — the subject must cover **everything** the commit touches.
  A semantic change that spans modules must be split into its own commit or named in the
  subject; otherwise an audit that reads only the subject will miss it.

- User-facing strings: bilingual via `locales` (see above). Code and CLI stay English.

## Code Duplication Check (jscpd)

Shepherd uses [jscpd](https://github.com/kucherenko/jscpd) (v5, Rust engine) as the
copy/paste detector — no Java required. CI runs it as an **incremental gate** on every PR
(`.github/workflows/dup-check.yml`): it compares against `origin/main` and fails only when
the PR introduces **more than 3 new clone groups** — historical duplication is not in scope.

Run the same check locally before committing changes under `src/`:

```bash
npx jscpd src --min-tokens 100 --baseline-from-ref origin/main --fail-on-new-clones 3
```

- `--min-tokens 100` matches the CI threshold (token-level duplicates)
- `--baseline-from-ref origin/main` ignores clones already on `main` (existing debt)
- `--fail-on-new-clones 3` exits non-zero only when >3 new clones appear
- Baseline snapshot (for the historical-debt cleanup effort): **5 clones / 102 lines /
  0.27% duplicated** at `cdcec80` (Sep 2026) — all same-file self-duplicates

> ⚠️ jscpd markdown quirk: the markdown tokenizer **self-matches** ```-fenced code blocks
> whose content looks like markdown (headings / bullet lines), reporting the same block
> twice as a clone — a false positive, not real duplication. Workaround used in repo docs:
> keep such templates as 4-space indented code blocks instead of ``` fences (renders
> identically, not double-tokenized). If you must use a ``` fence in a skill/markdown doc,
> expect 1-2 false-positive clones per fenced block and mention it in the PR.

---

## Security

Shepherd has two load-bearing security mechanisms — do not weaken them:

1. **SelfGuard** (`src/shepherd/security/self_guard.py`) — tool-level interception of self-restart / self-modification / protected-directory writes, gated by flow mode (`BUSINESS` / `DEVELOPMENT`).
2. **Approval engine** — P0/P1/P2 risk-graded approval cards for sensitive operations (e.g. story deletion) delivered through the Feishu approval adapter.

When adding a new tool or a new shell-capable path, route it through the same guardrails. See [SECURITY.md](SECURITY.md) for the vulnerability reporting policy.

---

## Documentation

Framework documentation lives in [`docs/`](docs/) and is **part of the codebase** — same PR, same review.

- **Index and editing rules** — [docs/README.md](docs/README.md). Read this before writing.
- **Design docs** (`docs/design/`) — what a mechanism is, why it is designed that way, how to verify it.
- **Contracts** (`docs/contracts/`) — interfaces to implement when extending the framework.
- **Decisions** — if your change affects architecture boundaries, contracts, or cross-module behavior, add an entry to [docs/ADR.md](docs/ADR.md).
- **Postmortems** (`docs/postmortem/`) — incidents: impact, root cause, fix, and what prevents recurrence.

Rules that come up in review:

1. **Same-PR rule** — changing a mechanism means updating its design doc in the same PR.
2. **Citations must resolve inside the repo** — use relative links (for example `../design/gateway.md`). Never reference private/internal documents, absolute paths, or links to internal systems.
3. **Every doc states how to verify it** — a test path or a reproducible manual check.
4. **No secrets, no environment-specific paths, no internal instance names.**
5. Code references use repo-relative paths, for example `src/shepherd/gateway/adapter_base.py`.

Before pushing, run the leak scanner over your unpushed commits — it checks for credentials, real platform IDs, internal references and absolute paths:

```bash
bash scripts/prepush-redline-check.sh
```

Configuration (private word lists, inline exemptions) is documented in [scripts/README.md](scripts/README.md).

---

## Pull Request Workflow

1. **Fork & branch** — work on a feature branch, keep PRs focused on one change.
2. **Test** — run the full suite before pushing.
3. **Locales** — run `python -m shepherd.locales check`; update both `en.yaml` and `zh.yaml`.
4. **Lint** — `ruff check src tests`.
5. **Open the PR** — fill out [PULL_REQUEST_TEMPLATE.md](.github/PULL_REQUEST_TEMPLATE.md). Reference the issue it fixes.
6. **CI** — tests, locales check, and lint run automatically. All must pass.
7. **Never rewrite shared history** — `main` is **append-only**: no force-push, no rebase, no amending already-pushed commits. Rewriting is allowed only for **your own unpushed commits** and **your own unmerged branches**. Fix anything already published with a **new commit**, never by rewriting.
8. **Automated workspaces do not push** — work executed inside an automated or card-scoped workspace stays local: it commits locally and **never pushes to `main`**. The push to `main` happens only after a human maintainer's explicit approval, and the maintainer runs it. Hand such work off as local commits (or a branch) instead of pushing it yourself.

### Checklist before requesting review

- [ ] I've read [AGENTS.md](AGENTS.md) and the [Contributing Guide](CONTRIBUTING.md)
- [ ] Commit messages follow Conventional Commits
- [ ] `python -m pytest tests/ -q` passes
- [ ] `python -m shepherd.locales check` passes (both locale files updated)
- [ ] `ruff check src tests` passes
- [ ] New user-facing strings go through `LocaleManager`
- [ ] Security-sensitive changes route through SelfGuard / approval engine
- [ ] Docs updated in the same PR if a mechanism changed (see [Documentation](#documentation))
- [ ] No rewrite of shared history (append-only `main`; my branch only)
- [ ] Tests added for new behavior (required for bug fixes, encouraged for features)

---

## License

By contributing, you agree that your contributions are licensed under the [MIT License](LICENSE).
