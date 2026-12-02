# Changelog

All notable changes to Shepherd are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Open-source repository infrastructure: LICENSE (MIT), CONTRIBUTING.md, SECURITY.md, CHANGELOG.md, GitHub issue/PR templates, CI workflows (tests / locales check / lint).
- Bilingual README (`README.md` + `README.zh-CN.md`).
- **Conditional tool `write_doc`** — Markdown-only writer sandboxed to a fixed doc root
  (`SHEPHERD_DOC_ROOT`, required; no built-in deployment path). Registered
  only when `capabilities.allowed_tools` names it, so other profiles' tool surface is
  unchanged. Refuses `..`, out-of-root absolute paths, symlinks, non-`.md` suffixes,
  directory targets, empty content and >2 MiB payloads; writes atomically
  (temp file + `os.replace`).
- **Feishu tool-output display modes** (`gateway.feishu.tool_display.mode = txt | cot`,
  default `txt`) — one switch, two mutually exclusive rendering modes for tool progress.
  `txt` keeps the existing editable tool-group message in private chat and the
  `chat.group.show_tool_progress` gate in groups, byte-for-byte unchanged.
  `cot` renders the same activity into a single native Feishu "thinking process"
  bubble (`im/v1/message_cot` + AG-UI event stream) in private chat **and** group
  halls (not gated by `show_tool_progress`; heartbeats stay gated as before).
  Failure only degrades (create failure ⇒ private chat falls back to the text tool
  group, groups stay silent; append/complete failure ⇒ log only) and never affects
  tool execution or the final reply. Topic-anchored turns emit nothing at all.
  No tool arguments or reasoning are ever sent; result previews are ANSI-stripped,
  truncated to 1500 chars, masked, and omitted entirely in group chats.
  Bubbles are closed on response delivery, on error, after 15 minutes of idle time,
  or by orphan recovery at startup. Rollback = set the key back to `txt`.
  *(Default stays `txt` in this release; the switch to `cot` ships as its own
  commit after on-device smoke.)*

### Changed

- **Context window is a model property, not a global default.** `model.context_length`
  now defaults to `null`; the effective window is resolved by
  `src/shepherd/context/window.py` in one order — explicit declaration → verified
  `model_catalog` entry → model-family prefix table → `256_000` fallback with a single
  warning per `model+provider` (never silent). Source is always reported
  (`explicit | catalog | family | fallback`), so nobody has to guess which number won.
  Verified windows carry the vendor-doc date (`WINDOW_VERIFIED_AT`), unverified models
  simply have none instead of a made-up number.
- **Compression settings collapsed into `context.compression.*`** with three queryable
  numbers: `threshold` (declared), `effective_threshold` (raise-only: windows below
  512,000 are lifted to at least 0.75), and `threshold_tokens` (`(context_length −
  max_tokens) × effective_threshold`, floor 64,000, capped at 85% when the floor binds).
  `enabled: false` now means *really no compression* (previously it stayed on and only
  the threshold moved); `protect_last_n` defaults to 20 and drives the head/tail keep
  list. `model.compress_threshold` is a read-only alias — `profile validate` reports
  `DEPRECATED_KEY`, `profile set` refuses it, and `scripts/migrate-config-v2.py`
  (`--dry-run` / `--apply`, per-profile, text-level minimal diff, backup) moves the value;
  conflicting old/new values are reported as `CONFLICT` and skipped instead of guessed.
- **Derived facts are visible** — `profile get <key>` / `profile get --all` (human and
  JSON) now show the resolved window source and the compression trigger point, and
  `install.sh doctor` gained two lines (C9 window source, C10 compression trigger point).
  `TokenBudget` no longer has a built-in window: constructing it without
  `context_limit` is a `TypeError`.

- **Approval cards are now three-section** — header state / body kept verbatim / footer
  approver + decision time. Deciding no longer rewrites the card body: the request body is
  split into `body_main` + a trailing status sentence when the card is sent, and only that
  sentence is swapped after a decision — `body_main` is byte-identical before and after.
  The body is cached in-process by `approval_id` (LRU 256) once the send succeeds; a restart
  or LRU eviction rebuilds it from the request and logs
  `[approval] body_main cache miss — rebuilt from request: <id>` (never silent).
  The footer note (`Approver: X · Decided at: YYYY-MM-DD HH:MM`) appears only on decided
  cards and uses the **card-callback arrival time**, not the DB `resolved_at`; buttons are
  removed once decided and the rest of the layout is untouched. See
  `docs/design/gateway.md` §8.4.

## [0.1.0] - 2026-07-01

Initial release — the core framework skeleton.

### Added

- **Core agent loop** — `core/loop.py` agent loop with tool execution, turn pairing, and context compression.
- **Provider layer** — LLM provider registry (`providers.py`), Anthropic / OpenAI-compatible adapters, config merging from `defaults.yaml` + `profile.yaml`.
- **Gateway** — Feishu WebSocket gateway (`gateway/run_feishu.py`) with 6-step pipeline (verify → extract → session → route → agent_loop → deliver).
- **Session management** — TTL session reuse, save/load history, compression with head/tail protection.
- **Memory engine** — three-tier memory (short / decay / long) with engraving (刻印) extraction and Gate feedback.
- **Skill system** — three-tier contracts (knowledge / capability / process), contract validator, flow validator, ProcessEngine.
- **Flow Enforcer** — intent-based workflow triggering with domain checklists.
- **CLI** — `python -m shepherd.cli` interactive chat.
- **Multi-agent profiles** — per-profile identity (SOUL.md), toolsets, deployment config, shared SQLite substrate.

### Security

- **SelfGuard** — tool-level interception of self-restart / self-modification / protected-directory writes, with `BUSINESS` / `DEVELOPMENT` flow modes.
- **Approval engine** — P0/P1/P2 risk-graded approval cards through the Feishu approval adapter.
- **Audit logging** — tool calls and guard events recorded in SQLite.

### i18n

- **Bilingual locales** — `locales/en.yaml` + `locales/zh.yaml` as dual source of truth, `python -m shepherd.locales check` sync verification.

### Fixed

- Gateway message deduplication and fire-and-forget message worker (WS event loop non-blocking).
- Session save/load ordering (current message injected twice).
- History load ordering (`ORDER BY id LIMIT` → recent-N).
- Empty LLM response retry-once fallback.

## Notes

- Commit history before 0.1.0 was squashed into the initial commit `c363a4c`.
- The project was renamed from the working directory name to `shepherd-flow` in the initial commits; the Python package name is `shepherd`.

[Unreleased]: https://github.com/shepherd-io/shepherd-flow/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/shepherd-io/shepherd-flow/releases/tag/v0.1.0
