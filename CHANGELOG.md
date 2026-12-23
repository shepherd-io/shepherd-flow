# Changelog

All notable changes to Shepherd are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

_Nothing yet._

## [0.5.2] - 2026-12-24

Read-efficiency and reply-correctness release: a batch Issue task count read surface that removes the list-page N+1 (#384), suppression of the duplicate final reply after a same-round `send_message` in a human Feishu round (#358), a humanized approval card (#371), a writable `identities.nickname` with `PATCH /v1/identities/{uid}` (#386), and post-loop reference verification that separates an empty trail from an unavailable trail and verifies commit SHAs (#366). **No flow migration** (latest stays **060**); runtime latest stays **035**; upgrade support baseline stays **043** (0.2.0). No new configuration keys, environment variables or Python dependencies. Full release narrative: [docs/releases/v0.5.2.md](docs/releases/v0.5.2.md).

### Added

- **Issue task count batch read surface (#384, PR #387).** `GET /v1/projects/{projectId}/issue-task-counts` takes a required comma-separated `issueIds` query value: at most 200 raw items, no blank items, duplicates removed keeping first order, 400 on a missing or empty value, a blank item, or an unknown or repeated query parameter. It returns `{"items": [...], "missing_ids": [...]}`, both in deduplicated request order and disjoint, whose union is the deduplicated request set. Each item carries `issue_id`, `task_total`, `task_done`, `task_cancelled` and `task_by_status` (only statuses actually present). `task_done` reuses `phase_graph.TASK_COMPLETE_STATES` (`resolved` / `legacy_done` / `done`) instead of hard-coding status names; a visible Issue with no tasks reports zero counts (`task_total: 0`, `task_by_status: {}`); invisible, unknown or other-project Issues all land in `missing_ids` without distinction. Visibility filtering and counting run in one SQL reusing the `list_issues` member gate (`issue:read`) — no N+1, no writes, no schema change.
- **Writable identity nickname and `PATCH /v1/identities/{uid}` (#386, PR #390).** The identity ledger gains `identities.nickname` (empty string = not set, display falls back to `display_name`): the write side `_ensure_schema()` self-heals idempotently, treating a concurrent `duplicate column name` error as already applied; read-only routes neither create the ledger nor ALTER it, and a legacy ledger missing the column reads back an empty string. `PATCH /v1/identities/{uid}` accepts only `{"nickname": "<str>"}` (trimmed, at most 80 characters, no control characters or newlines, must not equal the uid; an empty string clears it) and is allowed for the subject itself or the agent's active human owner; an unknown target returns 404 `identity_not_found` without creating an identity. `GET /v1/identities/{uid}` and `POST /v1/identities/resolve` now carry `nickname` in the identity projection; `display_name` remains the IdP / enrollment source of truth and is never rewritten by this field.

### Changed

- **Post-loop reference verification separates three trail states and verifies commit SHAs (#366, PR #391).** An **unavailable** trail (no trail source: run error or legacy stub) keeps unresolved references in record-only `NO_TRAIL`; an **empty** trail (trail available with zero tool calls) falsifies unresolved references to `MISSING`; a **real** trail checks `IN_TRAIL` first. The standard (non-flow) path now carries this run's tool call records on `RunOutcome` (sliced to the run) and hands them to `PostLoopGuard`, so ordinary turns get the latter two states instead of "unavailable". Directory-bearing `KIND_PATH` references are falsified by existence alone — zero hits means `MISSING` even with an unavailable trail — while bare filenames, URLs, commands and table names stay record-only. A new `KIND_COMMIT` recognises 7–40 hex commit SHAs (requiring both digits and a–f letters, inside backticks or in commit/merge/rebase context) and verifies them with `git cat-file -e` against the single project repo; an ambiguous or missing repo stays unverifiable instead of missing.
- **Human Feishu round: a successful same-round `send_message` suppresses the duplicate final reply (#358, PR #388).** When `send_message` succeeds to the current chat inside a human round, the final assistant text for that same chat is suppressed at delivery and `final_text_suppressed=True` is recorded, while the response text itself stays in the result. A different target chat, a failed send, an exception in the predicate or an exception exit still delivers; the round-scoped outbound record lives in a contextvar cleared at every round boundary (including exception and cancel paths). Flute `suppress_reply` / `declare_closure` semantics are unchanged.
- **Approval card UX (#371, PR #389).** The title is picked by action, target class and target: remote publish for `git push`, a neutral "Approval needed" fallback for unknown actions, with the real action name kept in the grey footnote. The reason is labelled Reason / 原因 and guard verdicts render through deterministic locale templates while the machine string stays in `context.reason` for audit. `code.*` cards render one full command block and point to the approval record (`apv-…`) when the body exceeds the budget; duplicated machine suffixes are stripped and the footnote keeps only technical fields not already shown in the body. The approver name is resolved from the identity ledger first, then Feishu name sources, and is masked only as a last resort; a deep lookup backfills the name snapshot on a shallow miss.
- **Schema footprint stays zero: no flow migration.** Flow latest stays **060**, runtime latest stays **035**, upgrade support baseline stays **043** (0.2.0). The identity ledger's `identities.nickname` column is a write-side `_ensure_schema()` self-heal and consumes no flow migration number (`docs/design/migration-baseline.md` records this).
- **Docs.** `docs/api-deploy.md` gains §2.16 "升级到 0.5.2", `docs/README.md` points the current release at v0.5.2 with v0.5.1 as the previous release, and `docs/design/migration-baseline.md` records flow latest 060 with no 0.5.2 delta.

### Upgrade notes

- **No migration must be applied:** flow latest **060**, runtime latest **035**, upgrade support baseline **043** (0.2.0). 0.5.2 adds no flow or runtime migration; the identity ledger's `identities.nickname` column is added by the write-side `_ensure_schema()` self-heal, and read-only routes neither create the ledger nor ALTER it (a legacy ledger missing the column reads back an empty string). No manual identity DB migration number is involved.
- **No new configuration keys, environment variables or dependencies.** `docs/design/configuration-facts.md` stays in sync (`python scripts/gen-config-table.py --check`).
- **Restart the API, MCP server and gateway processes**; `--check` / `/ready` reports `version: "0.5.2"`.
- **Behaviour changes:** on a human Feishu round a `send_message` that successfully posted to the current chat suppresses the duplicate final reply for that chat only (other chats, failed sends and exception exits keep delivering); ordinary turns keep the post-loop reference verification record-only for an unavailable trail and only record a critical audit plus a warning without rewriting the reply. Owner attribution visibility and the other 0.5.1 boundaries are unchanged.
- **Verification.** `python -m shepherd.api --check` (expects `version: 0.5.2`), `bash scripts/check-docs.sh .`, `python scripts/gen-config-table.py --check`, `tests/test_version_consistency.py`, `tests/test_schema_baseline.py`, `tests/test_api_contract_conformance.py`.

## [0.5.1] - 2026-12-23

Owner visibility and owner acting-on-behalf release: the owner-side pending ownership request list with a projected `display_name` (#321), the identity read surface exposing an agent's active owner plus a read-only bulk resolve (#377), and a project-scoped `claim_identity` policy where the responsible owner can act on behalf of the agent (#378). **Flow migration 060** (latest = **060**); runtime latest stays **035**; upgrade support baseline stays **043** (0.2.0). No new configuration keys, environment variables or Python dependencies. Full release narrative: [docs/releases/v0.5.1.md](docs/releases/v0.5.1.md).

### Added

- **Owner ownership request list (#321, PR #381).** `GET /v1/owners/{ownerUid}/ownership-requests` is a read-only list visible only to that owner (path uid equals credential uid and `kind == human`, otherwise 403 `owner_uid_mismatch` / `kind_not_human`). `status` defaults to `pending` and accepts `pending` / `expired` / `decided` / `all` (invalid value, unknown or repeated parameters return 400); `pending` and `expired` are derived from `effective_status` without writing, `decided` means confirmed or rejected, and `all` does not filter. Rows are ordered `created_at DESC, request_id DESC`; the request projection now carries `display_name` (the agent's `identities.display_name`, an empty string when unknown); responses still never contain a claim token or `token_hash`, and the read surface writes nothing and creates no ledger.
- **Identity read surface owner projection and bulk resolve (#377, PR #382).** `GET /v1/identities/{uid}` and the new read-only `POST /v1/identities/resolve` always carry `owner_uid` and `owner_display_name`, filled only for an `agent` with an active ownership binding and empty strings for revoked, unbound, human, app or unknown uids (D2: an owner is a responsibility relation rather than a private one, so every signed-in caller sees it). Resolve takes `{"uids": [...]}` (1..200 non-empty strings, duplicates removed keeping first order, 400 on an invalid body) and returns `{"identities": [...]}` aligned with the deduplicated order, each entry the same shape as the detail route. Both routes share the read-only ledger opener: no database creation and no fallback to the legacy `agent_keys.owner_uid` self-declaration. Grant and ownership request details keep their owner-only permissions.
- **Project claim identity policy (#378, PR #383).** Migration `060_claim_identity.sql` adds `projects.claim_identity` (`agent` / `owner`, default `agent`) and `task_claims.on_behalf_uid` (default empty string). `PATCH /v1/projects/{projectId}/task-settings` accepts `claim_identity` (invalid value 400) and reuses the `project.task_settings_changed` event. Under `agent` (default) behaviour is unchanged verbatim. Under `owner` the unit of task responsibility is the agent's active responsible owner: a claim records `claim.uid` as the agent credential uid and `on_behalf_uid` as the owner, writes `flow_tasks.assignee` and `issues.first_owner_uid` as the owner, and fails closed for legacy or unbound agents; `start_run` gate 3 still compares the claim uid, and `complete_task` accepts same-owner active siblings. Switching the setting never rewrites existing Task assignees, and after `owner -> agent` an owner-assigned Task needs reassignment or a switch back to `owner`.

### Changed

- **Owner attribution on the identity read surfaces is visible to every signed-in user (D2).** `owner_uid` and `owner_display_name` are returned by `GET /v1/identities/{uid}` and `POST /v1/identities/resolve` to all signed-in callers; the dedicated ownership endpoints and grant / ownership request details stay owner-only. This is an explicit decision, not a privacy leak.
- **Schema latest moves from 059 to 060; runtime latest stays 035.** Flow migration 060 is additive and carries no CHECK (the command layer validates and the read side falls back to `agent` / empty string); `flow/db.py::ensure_schema()` carries the same DDL (`task_claims.on_behalf_uid` also appears at the tail of `CREATE TABLE task_claims`, both columns are in `_RUNTIME_COLUMN_DDL`, no new index). The upgrade support baseline is unchanged: 0.2.0 (schema 043) onward is supported; below 043 or undetectable is still refused with `schema_unsupported` before any DDL.
- **No new configuration keys, environment variables or dependencies.** `claim_identity` is a project setting managed through `task-settings`, not a `config.yaml` key; `docs/design/configuration-facts.md` stays in sync (`python scripts/gen-config-table.py --check`).
- **Docs.** `docs/api-deploy.md` gains §2.15 "升级到 0.5.1", `docs/README.md` points the current release at v0.5.1, and `docs/design/migration-baseline.md` records flow latest 060.

### Upgrade notes

- **Flow migration 060 must be applied:** flow latest **060**, runtime latest **035**, upgrade support baseline **043** (0.2.0). Apply with the `MigrationRunner` command in [docs/api-deploy.md §2.15](docs/api-deploy.md) (or let a write-side process self-heal through `ensure_schema()`), then restart the API, MCP server and gateway processes; `--check` / `/ready` reports `version: "0.5.1"`. Back up `flow.db` and `runtime.db` first — there is no down migration.
- **No mandatory configuration edits** and no new environment variables. `claim_identity` defaults to `agent`; a project switches to owner acting-on-behalf with `PATCH /v1/projects/{projectId}/task-settings`.
- **Behaviour change for API read surfaces:** owner attribution (`owner_uid` / `owner_display_name` on `GET /v1/identities/{uid}` and `POST /v1/identities/resolve`) is now returned to every signed-in user (D2); the dedicated ownership endpoints and grant / ownership request details stay owner-only.
- **Verification.** `python -m shepherd.api --check` (expects `version: 0.5.1`), `bash scripts/check-docs.sh .`, `python scripts/gen-config-table.py --check`, `tests/test_version_consistency.py`, `tests/test_schema_baseline.py`, `tests/test_api_contract_conformance.py`.

## [0.5.0] - 2026-12-23

Long-task execution and event subscriptions release: a completion notice after human acceptance instead of an implicit archive (#310), Run terminal result fields written through `stop-confirm` (#314), the read-only Task execution surface and a per-Task execution summary on Issue detail (#315B, #315C), the cross-Issue project event stream (#317 4A), kernel event subscriptions with an HTTP API (#317 4B), the notify bridge consuming explicit subscriptions (#317 4C, closes #313), the host-side wake consumer (#317 4D) and the `model.fallback` model chain (#80). **Flow migrations 058–059** (latest = **059**); runtime latest stays **035**; upgrade support baseline stays **043** (0.2.0). Full release narrative: [docs/releases/v0.5.0.md](docs/releases/v0.5.0.md).

### Added

- **Completion notice after human acceptance (#310, PR #365).** When the acceptance approval card is approved and `verify(pass)` really moves the Issue to `done` (`changed=true`), the gateway sends one non-approval completion notice (accepted / next: archive) to the chat where the acceptance was confirmed; an unknown chat falls back to the bound chat and a rich-card send failure falls back to framework-event text. The apply step returns a pure signal and the notice is sent only after the approval resolve succeeds; replays and rejections never notify and a failed send never affects the recorded acceptance result. `done` is not `archived`: `archived_at` stays NULL until an explicit archive request, and an ADR entry marks the earlier auto-archive wording superseded.
- **Run terminal result fields (#314, PR #367).** Migration `058_run_terminal_fields.sql` adds `runs.outcome` (`unknown` / `succeeded` / `failed` / `cancelled`, default `unknown`), `runs.result_summary` (<= 2000 characters) and `runs.error_code` (<= 64 characters); existing rows are not backfilled and read back as `unknown`. `POST /v1/runs/{runId}/stop-confirm` stays the only write that moves a run to a terminal state: `fence` is still the only required field, the optional `outcome` / `summary` / `error_code` are validated in the command layer (enum, length caps, credential-shaped text rejected, 400), the normalised idempotency body includes the new fields, and the `run.stop_confirmed` event payload carries `outcome` and `error_code` but never the free-text summary. The Run response exposes the three fields with defaults for pre-058 rows.
- **Task execution read surface (#315B, PR #368).** `GET /v1/tasks/{taskId}/execution` is a read-only execution view derived from claim rows, run rows and agent run rows (no new tables, no migration): `attempt_count`, the latest claim with a projected `effective_state` / `lease_expired`, the latest non-terminal run with `heartbeat_age_ms`, paged attempts with absolute `attempt_no`, the latest failure across run / agent_run / lease_expired candidates with a fixed tie-break, and a redacted agent-run metadata array linked only by `source_task_id`. Permission matches the Issue read (`issue:read`); invisible and missing Tasks both return 404 `task_not_found`. The read path never calls `_expire_claims`, writes no table and emits no `domain_events`; old databases lacking the 058 columns or the claim / run / agent_run tables degrade to `null` or empty arrays.
- **Issue detail execution summary (#315C, PR #369).** Every Task in `GET /v1/issues/{id}` (and the project-scoped number route) carries a lightweight `execution` summary — `claim`, `current_run`, `attempt_count`, `last_failure` — derived with the same projection as the dedicated read surface so the two cannot drift apart. Claims, runs and agent runs are loaded with one `IN` query per table per page (no N+1), `now_ms` is sampled once per request so lease expiry and heartbeat age share one instant, and the path stays read-only with the same old-database degradation.
- **Project event stream read surface (#317 4A, PR #370).** `GET /v1/projects/{projectId}/events` exposes a read-only cross-Issue event stream over `domain_events` scoped by `project_id`, ordered by `id` with the `after` / `next_after` cursor, plus an optional `types` filter (comma-separated action globs with `*` and `?`) applied in SQL with parameterised escaped LIKE patterns. It reuses `idx_de_project`, adds no migration, table or index, requires project member read (`issue:read`) and degrades to an empty page when `domain_events` is missing.
- **Kernel event subscriptions (#317 4B, PR #372).** Migration `059_event_subscriptions.sql` adds the `event_subscriptions` table with `idx_event_sub_project(project_id, state, mode)` and `idx_event_sub_subscriber(project_id, subscriber_uid)`. The kernel stores policy only (subscriber, `event_types` glob list, `filters`, `mode`, `state`, `epoch`) — delivery cursors, sent records and channel targets live in the notify bridge. Eight routes: `POST` / `GET /v1/projects/{projectId}/subscriptions`, `GET` / `PATCH` / `DELETE /v1/projects/{projectId}/subscriptions/{subscriptionId}`, and `POST .../pause`, `.../resume`, `.../reset-cursor`. Writes require `Idempotency-Key`; `mode` and `subscriber_uid` are immutable (400 `subscription_mode_immutable`); `reset-cursor` bumps `epoch` and records an `after_event_id` watermark; audit events `subscription.created` / `updated` / `paused` / `resumed` / `cursor_reset` / `deleted`. `mode=notify` allows self or maintainer/owner on behalf of the subscriber; `mode=wake` only accepts agent / app subscribers (human subscriber => 400 `wake_requires_agent`) and only the subscriber's active human owner may manage it (403 `wake_owner_required`).
- **Notify bridge consumes explicit subscriptions (#317 4C, PR #373, closes #313).** A project with any `event_subscriptions` row (including `paused` and `wake`) switches to explicit subscription mode and stops the built-in recipient rules; the bridge reads subscriptions read-only from `flow.db` and keeps its state in `notify.db` (`subscription_cursors`, `subscription_sent`, `subscription_skipped`). Per-subscription cursors never replay history from zero, `paused` holds the cursor, an epoch change resets it from the recorded watermark, `mode=wake` rows are ignored by the bridge, `msg_id` stays a deterministic 26-character value plus `subscription_sent` dedupe, and one failing subscription does not block the others. `notify ... status` JSON appends a `subscriptions` list while keeping the old fields.
- **Host-side wake consumer (#317 4D, PR #374).** `gateway/wake_subscription_poller.py` runs in the subscriber's own gateway host and consumes `mode='wake' AND state='active' AND subscriber_uid == host uid` subscriptions (an unresolved host uid fails closed and does not start). It keeps its own `wake.db` next to `flow.db` (`wake_cursors` / `wake_seen`), shares the cursor rules with the notify bridge, never replays from zero, honours `paused` and epoch resets, defers without moving the cursor while the host is busy and coalesces the backlog into one wake, applies a per-subscription cooldown, and warns and retries when the landing chat is missing. A wake is a synthetic human-channel inbound carrying ids only, delivered into the host's own serial queue — not an avatar wake, not a Flute message, and the self-triggered events of the subscriber are skipped.
- **`model.fallback` model chain (#80, PR #375).** `model.fallback` is now consumed: under the same provider / endpoint / api_key, the main model still uses `model.max_retries` for retryable errors, and once that budget is exhausted each fallback model is tried once in declared order (all failing raises the last `LLMError`). Deterministic 4xx and request-validation errors fail fast without fallback, explicit `model=` calls skip the chain, `model.fallback=[]` keeps the previous behaviour verbatim, and fallback switches log a warning without key, header or payload content. The mechanism sits in `_post` and is shared by the anthropic, openai_chat and openai_responses dialects.

### Changed

- **Schema latest moves from 057 to 059; runtime latest stays 035.** Flow migrations 058 (run terminal fields) and 059 (`event_subscriptions`) are additive and idempotent; `flow/db.py::ensure_schema()` carries the same DDL (058 columns also appear at the tail of `CREATE TABLE runs` and in `_RUNTIME_COLUMN_DDL`, 059 table and indexes are created with `IF NOT EXISTS`). The upgrade support baseline is unchanged: 0.2.0 (schema 043) onward is supported; below 043 or undetectable is still refused with `schema_unsupported` before any DDL.
- **New configuration keys.** `deployment.wake_subscriptions.enabled` (default `true`), `deployment.wake_subscriptions.poll_interval` (30), `deployment.wake_subscriptions.cooldown` (60) and `deployment.wake_subscriptions.max_batch` (20) drive the host-side wake consumer and are independent of `deployment.knock.enabled`. `model.fallback` moves from reserved to consumed; no new key, environment variable or Python dependency is added. `docs/design/configuration-facts.md` is in sync (`python scripts/gen-config-table.py --check`).
- **Notify bridge mode is per project.** Once a project has any subscription row, its notifications come only from its active `notify` subscriptions; projects without subscription rows keep the built-in five rules and the global cursor unchanged.
- **`stop-confirm` accepts optional result fields.** The request body keeps `fence` as the only required field and gains optional `outcome` / `summary` / `error_code`; old `{"fence": n}` clients keep working with defaults and a terminal run still rejects any fresh write.
- **Docs.** `docs/api-deploy.md` gains §2.14 "升级到 0.5.0", `docs/README.md` points the current release at v0.5.0, and the design docs for the API read surfaces, the event stream, subscriptions, the notify bridge, the wake consumer and the model fallback chain are synced with the implementation.

### Upgrade notes

- **Flow migrations 058–059 must be applied:** flow latest **059**, runtime latest **035**, upgrade support baseline **043** (0.2.0). Apply with the `MigrationRunner` command in [docs/api-deploy.md §2.14](docs/api-deploy.md) (or let a write-side process self-heal through `ensure_schema()`), then restart the API, MCP server and gateway processes; `--check` / `/ready` reports `version: "0.5.0"`. Back up `flow.db` and `runtime.db` first — there is no down migration.
- **No mandatory configuration edits.** The `deployment.wake_subscriptions.*` keys default to enabled with a 30s poll, 60s cooldown and batch of 20; set `enabled=false` to keep the poller thread off. `model.fallback` defaults to `[]`.
- **Behaviour change for notification projects:** a project that has any `event_subscriptions` row switches to explicit subscription mode and stops the built-in recipient rules. Projects without subscription rows are unaffected; to return to built-in rules, delete the project's subscription rows.
- **Verification.** `python -m shepherd.api --check` (expects `version: 0.5.0`), `bash scripts/check-docs.sh .`, `python scripts/gen-config-table.py --check`, `tests/test_version_consistency.py`, `tests/test_config_facts_table.py`, `tests/test_config_schema.py`, `tests/test_api_contract_conformance.py`.

## [0.4.5] - 2026-12-23

Bug-fix patch over 0.4.4: expose Task self-completion over HTTP and MCP so the current Task assignee can mark a Task `resolved` without going through the old delivery / acceptance path (#362). **No schema migration** (flow latest stays **057**, runtime latest stays **035**, upgrade support baseline stays **043**); no new configuration keys, environment variables or dependencies. Full release narrative: [docs/releases/v0.4.5.md](docs/releases/v0.4.5.md).

### Fixed

- **Task completion could not be written over HTTP/MCP in single-owner deployments (#362).** `POST /v1/tasks/{taskId}/complete` and MCP `complete_task` expose the existing `record_task_resolved` path. Permission is maintainer (`task:update_status`) or the Task's current assignee (developer via `task:claim` + assignee check; same-owner sibling agents and the Issue assignee do not qualify). Completion writes `resolved`, `completed_at`, `revision + 1`, one `task.resolved` event (`source="api"`), and calls the same `_maybe_auto_resolve_issue()` as the delivery and progress paths, honoring `auto_resolve_on_last_task` and `require_resolution_ready()`. `Idempotency-Key` is required; `If-Match` mismatch returns `409 version_conflict` even for an already-resolved Task; already-resolved retries return `200 changed=false`; terminal Tasks return `409 task_terminal`; unknown Tasks return `404 task_not_found`. A Task has no separate acceptance layer, and `complete` does not replace Issue-level Review / QA or final completion confirmation; the old delivery / acceptance path remains an optional evidence chain.

### Upgrade notes

- **No database migration is required:** flow latest **057**, runtime latest **035**, upgrade support baseline **043** (0.2.0). No configuration edits are required; restart API, MCP server and gateway processes and verify `version: "0.4.5"`.
- Behaviour change for callers: an assignee can now finish a Task without submitting a delivery. Teams that require a Task-level delivery record can keep using the existing delivery / acceptance path; Issue gates and final completion confirmation remain enforced. `auto_resolve_on_last_task` still controls auto-resolve of the Issue and can be changed through `PATCH /v1/projects/{projectId}/task-settings`.

## [0.4.4] - 2026-12-22

Small feature update over 0.4.3: projects can issue `task_key` values without the fixed batch segment for native schemes such as `OR-483` (#359). **Schema migration:** flow latest moves from **056** to **057** (`projects.task_key_batch_segment`, default `1`); runtime latest stays **035**; upgrade support baseline stays **043** (0.2.0). No config-file keys, environment variables or dependencies are added. Full release narrative: [docs/releases/v0.4.4.md](docs/releases/v0.4.4.md).

### Added

- **Optional `task_key` batch segment (#359).** Project setting `task_key_batch_segment` defaults to `true` (unchanged format, including 999 rollover). When `false`, keys use `{prefix}-{seq:0{padding}d}` with no batch segment and no rollover (`OR-483`, `OR-1000`). `task_key_padding` accepts 0–6 while the batch segment is off (0 = no zero padding; width is a minimum and never truncates) and stays 1–6 while it is on; `format_task_key` and `PATCH /v1/projects/{projectId}/task-settings` enforce the combination. Existing keys are immutable, not backfilled, and old/new shapes may coexist. Migration `057_task_key_batch_segment.sql` and `ensure_schema()` add the project column with default ON; project reads and the API contract expose the setting.

### Upgrade notes

- **Flow migration 057 is required** from 0.4.3; run `MigrationRunner` or let the write-side `ensure_schema()` add the column on first write. Runtime.db needs no migration. Back up both databases before replacing the package; there is no down-migration.
- No configuration edits are required; restart API, MCP server and gateway processes and verify `version: "0.4.4"`. To switch a project to flat numbering, set `task_key_batch_segment=false` (and its prefix/padding), then seed `project_task_seq` with `shepherd project seed-task-seq <project> --next-value N`.

## [0.4.3] - 2026-12-22

Bug-fix patch for 0.4.2 covering two issues: the API read-path schema-introspection cache for SQLite concurrency (#353) and own-agent project-role delegation with an owner role ceiling (#354). **No schema migration** (flow latest stays **056**, runtime latest stays **035**, upgrade support baseline stays **043**); no new configuration keys, environment variables or dependencies. Full release narrative: [docs/releases/v0.4.3.md](docs/releases/v0.4.3.md).

### Fixed

- **API concurrency collapse on the SQLite read path (#353).** Static schema facts are cached in-process by `(db path, st_dev, st_ino, PRAGMA schema_version, migration ledger digest)` via `flow/_schema_cache.py`; `/ready`, authenticated reads, schema baseline detection, flow version helpers and the shipped-migration listing no longer re-run `PRAGMA table_info` / `sqlite_master` per request. Dynamic fields (`agent_key_owner`, warnings, readiness verdict) are still read live. `/ready` w1 171→371 req/s and w8 103→221 req/s; issue read w8 117→138 req/s; hot-path introspection 22→0 (`/ready`) and 36→0 (issue read); 11 focused tests cover cache invalidation (DDL / database replacement / ledger advance), dynamic freshness and 8-worker concurrency; `configuration-facts.md` regenerated.
- **Own-agent project roles and owner ceiling (#354).** Project members (reporter+) may `PUT` a project member row for an agent they own when the requested role is not above their own project role; other agents or higher roles keep the existing `403` / `202` paths. For any agent subject the requested role may not exceed the human owner's role in that project; violations return `403 role_exceeds_owner` with `owner_uid` / `owner_role` / `requested_role` / `project_id`. Owner approval (#110b) and `DELETE` paths are unchanged; `authz.grant` / `propose_grant` take an opt-in `allow_own_agent` flag only for this constrained path; new error code registered in `ENVELOPE_CODES` and `api-v1.yaml`; ownership/membership/integrity docs synced.

### Upgrade notes

- **No database migration is required:** flow latest **056**, runtime latest **035**, upgrade support baseline **043** (0.2.0). No configuration edits are required; restart API, MCP server and gateway processes and verify `version: "0.4.3"`.
- Behaviour changes: static schema introspection is cached per database fingerprint (invalidated on migration / replacement / DDL) while dynamic readiness fields remain live; project members can delegate roles to their own agents up to their own role, and agent project roles are capped by the human owner's role.

## [0.4.2] - 2026-12-22

Bug-fix patch for 0.4.1 covering six reported issues: progress-path Task completion auto-resolve, notify-bridge recipient payloads and dry-run cursor handling, expired ownership requests, Story references by `issue_key`, bound-Story/list/view project metadata, and `search_files` / `db_query` error guidance. **No schema migration** (flow latest stays **056**, runtime latest stays **035**, upgrade support baseline stays **043**); no new configuration keys, environment variables or dependencies. Full release narrative: [docs/releases/v0.4.2.md](docs/releases/v0.4.2.md).

### Fixed

- **Progress completion triggers auto-resolve (#311).** `story_flow(action="progress", status="done")` closes the Task through `record_task_resolved`: on the first transition into a completed state it writes `resolved` (`completed_at`, `revision + 1`), emits `task.resolved`, and runs the same `auto_resolve_on_last_task` path as acceptance (Issue `in_progress -> resolved`, `issue.resolved`, when readiness passes); skipped conditions keep the Issue in place.
- **Notify bridge payload alignment and dry-run (#316).** Default recipient rules read real payload fields: `claim.expired` accepts `expired_uid` (keeps `holder_uid` fallback), `task.dispatched` / `task.reassigned` prefer `to_uid` (keeps `assignee_uid` fallback), and `delivery.submitted` / `acceptance.decided` resolve the Task from payload `task_id`. `run_once` dry-run no longer advances the cursor or counts messages as sent, leaving the backlog for a real run; regression tests guard every `DEFAULT_EVENTS` rule with actual `_emit` payload shapes.
- **Expired ownership requests (#320).** The read path derives `status="expired"` for stale pending requests using the same predicate as `confirm`'s `request_expired` check without writing; retrying with the same `Idempotency-Key` after expiry mints a fresh request, retires the old row as expired with a `superseded_by` reason, and releases the key. Live replay semantics are unchanged; expired confirmation returns `410`; concurrent re-request and enroll-exchange flows are tested; ownership design and API contract are updated.
- **Story references by id or `issue_key` (#319).** All Story/Issue references route through `flow.db.resolve_issue_ref`: internal id wins on conflict, `issue_key` fallback is case-insensitive, ambiguous matches fail closed, and not-found reports both forms were checked. `get_issue`, `get_issue_opt` and Story command/tool entry points canonicalise to the internal id; the glossary documents the equivalence.
- **Bound-Story context, list and view metadata (#318).** Bound-Story context includes `project_key`, project name and primary path; `story list` items add `project_id` / `project_key` / `issue_key`; `story view` adds project `issue_key` beside `project_scope`; `docs/design/configuration-facts.md` is regenerated.
- **`search_files` and `db_query` error guidance (#308).** `search_files` accepts an existing file path, searches only that file, says so in the result, and relativises results to its parent; `target=files` filenames are `fnmatch`-filtered; missing paths return an actionable hint. `db_query` appends capped schema hints (table list, referenced columns, did-you-mean) for missing table/column errors; the closest-table similarity cutoff rises from 0.5 to 0.6.

### Changed

- **Repository history policy (docs only, #350, #351).** ADR, history policy, CONTRIBUTING and lifecycle flow record the default rebase-only merge rule; a merge commit requires explicit human maintainer authorization, otherwise all paths (including automation) rebase; Identity Audit stays strict after reverting the merge-commit relaxation (#349).

### Upgrade notes

- **No database migration is required:** flow latest **056**, runtime latest **035**, upgrade support baseline **043** (0.2.0). No configuration edits are required; restart API, MCP server and gateway processes and verify `version: "0.4.2"`.
- Behaviour changes: the progress path now auto-resolves the last completed Task when enabled; default notify recipients align with real payloads and dry-run leaves the backlog; expired ownership requests read as `expired` and can be re-requested with the same idempotency key; Story tools accept internal ids or `KEY-123`; `search_files` with a file path searches only that file and `db_query` errors include schema hints.

## [0.4.1] - 2026-12-21

Bug-fix patch for 0.4.0 covering fourteen reported issues: error mapping, DB path/guidance, turn-journal scope, cron approvals and owner-scoped execution, malformed-text retry, acceptance-card TTL, `doctor` memory.db detection, Story archive handoff, caller diagnostics, web read-only Flute auth, the `knowledge` tool gate and in-loop context compression. **No schema migration** (flow latest stays **056**, runtime latest stays **035**, upgrade support baseline stays **043**); no new configuration keys, environment variables or dependencies. Full release narrative: [docs/releases/v0.4.1.md](docs/releases/v0.4.1.md).

### Fixed

- **API gate error mapping (#298).** `flow_gate_results.CODE_GATE_UNRESOLVED` is registered in the lifecycle code set, so `tasks_not_resolved` / `flow_binding_unresolved` resolve failures return HTTP 409 instead of `500 unmapped_command_code`.
- **`db_query` data directory (#303).** Resolves the data dir from `SHEPHERD_HOME` via shared path helpers rather than `expanduser("~")`; calls inside owner-env scopes (cron) no longer fail.
- **Turn-journal reconciliation scope (#301).** Startup reconciliation is scoped to the process's profiles (`reconcile_profiles`, empty set fail-closed) and skips rows newer than `RECONCILE_STALE_WINDOW_S = 600`, so another profile's in-flight turn is not marked interrupted.
- **Cron approvals and owner-scoped scheduling (#302).** Cron turns enter `noninteractive_execution_scope` (P0 approvals fail closed, no card/polling; requester attributed to job owner). Scheduler leases are per owner (`scheduler:<profile>`), due jobs are filtered by owner (system maintenance jobs remain shareable), and delivery resolves the owner profile's bot credentials without falling back to the process bot.
- **Malformed-text retry streak (#286).** The retry budget resets after a successful tool execution; DSML markup and unclosed nested tool tags are recognised; a refusal after tools have run reports the tool count and applied effects instead of claiming no work ran.
- **Acceptance-card TTL (#309).** `request_acceptance_card()` uses `ACCEPTANCE_CARD_TTL_SECONDS = 72 * 60 * 60` (72h) instead of 600 s; timeout is recorded as approval timeout.
- **`doctor` memory.db baseline (#280).** Doctor F2 reads `MEMORY_SCHEMA_MAX` (15) and checks `memory.db` against the carrier baseline; fresh databases at the designed maximum pass and foreign-carrier databases are not altered.
- **DB guidance and whitelist (#282, #214).** Read/terminal guidance names bare `db_query` names, never suggests `sqlite3` in protected directories, injects a DB map in Zone 2, and adds `identity.db` / `web.db` to the `db_query` whitelist.
- **Story archive handoff (#305).** `story_archive` separates unfinished (`open` / `assigned` / `in_progress`, still gated) from `handoff_pending` (`resolved` / `reviewed` / `accepted`, no P0 card, no approval, no archive); resolves unbind the actor's session focus.
- **Caller diagnostics (#175).** `caller_unknown` keeps its error code and adds `reason` (`caller_profile_missing` / `identity_unresolved`), `profile`, `detail` and `next_action`; standalone profiles log one startup WARN.
- **Web read-only Flute auth (#86).** Read-only web Flute calls carry the logged-in user's `device_key` via `im.flute_call` and never fall back to global `FLUTE_TOKEN`; without login only loopback Flute is allowed.
- **Knowledge tool gate (#304).** The `knowledge` tool (`view` / `search`) checks `knowledge_enabled` first and returns a structured `knowledge_disabled` receipt without reading files or probing directories; curator/CLI docs now state there is no automatic scheduler in 0.4.1.
- **In-loop context compression (#333).** Each loop attempt before `llm.chat()` compresses middle turns when `threshold_tokens` is exceeded (before the overflow gate), writes a single merged History summary into the system prompt, keeps head + whole-turn protected tail (tool pairs intact), and counts only human messages + AI text conclusions toward `protect_last_n` (tail token cap 2.5% window, 10K–25K); `context_overflow` is recorded as an interrupt reason.

### Changed

- **Documentation close-out.** `docs/design/core-loop.md` documents in-loop compression before the overflow gate; `docs/design/configuration.md` §2.3, `docs/design/scheduling.md` §4.5 and `docs/design/flow-engine.md` are synced with the merged behaviour; `docs/design/configuration-facts.md` is regenerated; new ADR entry for the compression evaluation semantics.

### Upgrade notes

- **No database migration is required:** flow latest **056**, runtime latest **035**, upgrade support baseline **043** (0.2.0). No configuration edits are required; restart API, MCP server and gateway processes and verify `version: "0.4.1"`.
- Behaviour changes: cron P0 approvals fail closed and cron delivery uses the owner bot; web read-only Flute calls require the login `device_key` (loopback exception only when login is disabled); a disabled `knowledge.enabled` returns `knowledge_disabled` from the `knowledge` tool; acceptance cards use a 72h TTL; long runs compress context in-loop using human messages + AI text conclusions.

## [0.4.0] - 2026-12-21

Issue lifecycle and access-condition release: the 0.4.0 design baseline written into the design docs (#287), a thin `own/assignee` condition layer (#265), First Owner recorded on the first Task claim (#285), kernel-issued per-project Task keys and Task-required default (#246, #283), the Task lifecycle — append / cancel / refuse / auto-resolve (#284), Issue-level Review / QA sequential gates with `reviewed` / `accepted` (#247, #261, #262, #263), project and Issue gate switches with PR evidence references (#263), and Issue business-line classification with optional `host_profiles` (#267). **Flow migrations 051–056** (latest = **056**); runtime latest stays **035**; upgrade support baseline stays **043** (0.2.0). The full release narrative and upgrade steps are in [docs/releases/v0.4.0.md](docs/releases/v0.4.0.md).

### Added

- **Design baseline (#287).** `docs/design/work-item-status-and-roles.md` locks the ten Issue states (`open -> assigned -> in_progress -> resolved -> reviewed -> accepted -> done`, keeping `reopen` / `refused` / `closed`), Reviewer / QA as Issue-level gate roles on explicit slots (`reviewer_uid` / `qa_uid`, no generic `issue_roles`, not in `ROLE_ORDER`), `current_responsible`, rework invalidation, First Owner, gate switches (`inherit` / `require` / `skip`), `issue_gate_results`, the read/write API surface and the `own/assignee` condition layer. `docs/design/lifecycle-and-execution-flow.md` places Review / QA gates in the lifecycle layer, defines the PR as an Issue-level integration artifact and the switch / dynamic-adjustment rules; `glossary.md`, `api-and-state-integrity.md`, `version-and-sprint.md`, `flow-binding-roles.md`, `flow-engine.md`, `ack-and-status.md` and `ADR.md` synced. Docs only.
- **`own/assignee` condition layer (#265, #288).** `flow/authz.py` adds `issue:start_own` / `issue:resolve_own` / `issue:assign_own` (minimum role `developer`, grant scope `task:work`, not in `ROLE_ORDER`) plus `OWN_CONDITION_ACTIONS`, `CLAIM_GRANTED_ACTIONS`, `own_condition()` and `may_own()`. Condition: the current Issue assignee, or the holder of any active Task claim (`start_own` / `resolve_own`); the current assignee only for hand-over (`assign_own`). `grant_policy` maps them onto `task:work` / `task:work:owner`. `start()` / `complete()` / `assign_issue()` run the original action first and fall back to the own channel only when the failure is a higher-tier action code and the effective role is exactly `developer`; a failed condition stays 403 `forbidden_role`, a non-member stays `forbidden_project`; unassigning remains `maintainer`-only. `issue.started` / `issue.resolved` / `issue.assigned` payloads carry `authz_action`.
- **First Owner on first Task claim (#285, #290).** `flow/commands.py::_record_first_owner` writes `first_owner_uid` / `first_owner_at_ms` once in the same transaction as the first successful Task claim (event `issue.first_owner_set`); immutable afterwards. When `issues.assignee` is empty the claimer also becomes assignee (`authz_action=task:claim`, `source=first_claim`); an existing assignee is never overwritten. No Issue state change, no blocking of other Task claims, not a permission role. `GET /v1/issues/{issueId}` projects both fields (old DBs answer `''` / `0`). Migration `051_issue_first_owner.sql`.
- **Task key and task-required (#246, #283, #291).** `flow_tasks.task_key TEXT NULL` + `flow_tasks.project_id`, partial unique index `idx_ft_task_key(project_id, task_key) WHERE task_key IS NOT NULL`, trigger `trg_task_key_immutable`, per-project ledger `project_task_seq(project_id PRIMARY KEY, next_value)`; default format `T-00-001` (prefix `T`, padding 3, 999 carry `T-00-999 -> T-01-001`); allocation happens in the Task INSERT transaction so a rolled-back transaction consumes no number. `_read_task()` resolves `id = ? OR task_key = ?` (exact id first, cross-project collision fails closed 404) and is the single choke point for claim / delivery / reassign / decline / dispatch; Task payloads, lists and claim responses expose `task_key`. Project settings `task_key_mode` (default `auto`; `off` skips numbering and creates no sequence row) / `task_key_prefix` / `task_key_padding` / `task_required` (default ON — a new Issue needs at least one Task, 400 `reason=task_required`; legacy zero-task Issues stay readable) via `PATCH /v1/projects/{projectId}/task-settings` (maintainer, four-field whitelist, same value ⇒ `changed=false` with no event, real change ⇒ `project.task_settings_changed`). One-off seed `shepherd project seed-task-seq <project> --next-value N`. Migration `052_task_key.sql`.
- **Task lifecycle — append / cancel / refuse / auto-resolve (#284, #293).** Task states expand to six: `open` / `assigned` / `in_progress` / `resolved` plus terminal `cancelled` (no longer needed / scope removed) and `refused` (conflicts with the design), reachable only through the reason-carrying commands `cancel_task` / `refuse_task`; terminal Tasks cannot be claimed (409 `task_terminal`). All-`cancelled` Issues fail `require_resolution_ready()` with `tasks_all_cancelled`; `refused` Tasks raise `tasks_refused` first; `resolution_projection()` adds `refused_tasks` / `cancelled_tasks` / `all_cancelled`. `POST /v1/issues/{issueId}/tasks` (tool `append_task`) appends a Task with optional `phase` (default `Execution`), `assignee` and `depends_on` (400 `depends_on_unknown` otherwise); non-terminal Issues only (409 `issue_terminal` for `done` / `closed` / `archived`); appending to `resolved` (or `reviewed` / `accepted`) reopens the Issue in the same transaction (`reopen_count + 1`, `revision + 1`, historical `resolved_at_ms` kept, `issue.reopened` `reason="task_appended"`, response `reopened=true`). `POST /v1/tasks/{taskId}/cancel` / `.../refuse` require `reason` (400 `reason_required`) and revoke any active claim in the same transaction. Project switch `auto_resolve_on_last_task` (default ON): the last acceptance `pass` triggers a system-actor `in_progress -> resolved` when `require_resolution_ready()` passes (`issue.resolved` `reason="auto_resolve_on_last_task"`); a blocking gate keeps `in_progress` and reports `auto_resolved=false` + `auto_resolve_skipped=<code>`. New own actions `issue:append_task_own`, `task:cancel_own`, `task:refuse_own`; new MCP tools `append_task` / `cancel_task` / `refuse_task` (canonical 24 / total 26); new error codes `issue_terminal`, `task_terminal`, `tasks_refused`, `tasks_all_cancelled`. Migration `053_task_lifecycle.sql`.
- **Issue-level Review / QA gates and `reviewed` / `accepted` (#247, #261, #262, #263, #294).** Issue lifecycle becomes `resolved -> reviewed -> accepted -> done`. New routes `POST /v1/issues/{issueId}/review`, `POST /v1/issues/{issueId}/qa`, `GET /v1/issues/{issueId}/gates/{gateKey}/decisions`; `transitions/{actionKey}` gains `review` / `qa`. Each decision is `pass` or `rework`, stored append-only in `issue_gate_results` (two triggers reject UPDATE / DELETE) and bound to `snapshot_ref` (`cycle:<reopen_count>`): rework / reopen advances the snapshot so old `pass` rows stop counting while the rows stay. Order enforced (`review_not_passed`), decider-only (`not_reviewer` / `not_qa`), owner-level independence (`self_review` / `self_qa`), missing decider `reviewer_uid_required` / `qa_uid_required`; `rework` requires a reason and moves to `in_progress` with `reopen_count + 1`. `current_responsible` projects the next effective decider (`reviewer` / `qa` / `verifier`; empty slot ⇒ `kind=role`). Slot write paths (#261): `create_issue` accepts `verifier_uid` / `reviewer_uid` / `qa_uid`; `PATCH /v1/issues/{issueId}` sets or clears them (maintainer, project member target; `issue.role_assigned` / `issue.role_cleared`). `Issue` read model projects the slots, `gate_policy`, `issue_gates`, `gate_snapshot_ref` and `current_responsible`; seven new gate error codes registered in `Error.code`. Migration `054_issue_review_qa_gates.sql`.
- **Project and Issue gate switches, PR evidence (#263, #295).** Project switches `projects.review_required` / `qa_required` (default OFF) via `PATCH /v1/projects/{projectId}` (maintainer / owner; `project.gate_policy_changed`); Issue overrides `issues.review_policy` / `qa_policy` ∈ `inherit` (default) / `require` / `skip` via `PATCH /v1/issues/{issueId}/gate-policy` (admin only, `reason` required; `issue.gate_policy_changed`). Effective policy: a non-`inherit` Issue override wins, otherwise the project switch. Historic `pass` / `skipped` decisions are never retroactively rewritten; a skipped gate writes `decision=skipped` (actor, reason, policy source) plus `issue.gate_skipped` and does not enter the pass state — with both gates off the Issue stays `resolved` and the verifier confirms to `done`. Gate decision `evidence` accepts `pr` / `prs` (validated and normalised via `extract_pr_refs`, max 10, malformed ⇒ 400, recorded as `pr_refs`); the kernel does not call a PR hosting API. Migration `055_project_gate_switches.sql`.
- **Issue business-line classification and optional `host_profiles` (#267, #297).** `issues.business_line_key` (single value, empty = unclassified) plus `issues.business_line_digest` (`definition_digest()`, first 16 hex of sha256, captured once at binding time and never recomputed). `create_issue` / `update_issue` validate the key (unknown ⇒ 400 `invalid_argument`, `details.reason=unknown_business_line`), store the digest and emit `issue.business_line_changed`; without an explicit `flow` the business-line skeleton is only the **default** flow (explicit flow wins; the primary Flow binding snapshot stays the instance). `story` tool create / list accept `business_line_key`; the gateway classifies an already-bound Issue when a message hits a line (unbound ⇒ no write, failures log one line). `host_profiles` is now optional: empty means no environment assembly, `default_host` / `checklists` must then be empty, `resolve()` returns the skeleton and `match_candidates` treats it as environment-independent. Read model projects both fields; the project Issue list accepts a `business_line_key` filter inside the keyset cursor scope. Migration `056_issue_business_line.sql`.
- **New API surface summary.** `PATCH /v1/projects/{projectId}/task-settings`, `POST /v1/issues/{issueId}/tasks`, `POST /v1/tasks/{taskId}/cancel`, `POST /v1/tasks/{taskId}/refuse`, `POST /v1/issues/{issueId}/review`, `POST /v1/issues/{issueId}/qa`, `GET /v1/issues/{issueId}/gates/{gateKey}/decisions`, `PATCH /v1/issues/{issueId}/gate-policy`; CLI `shepherd project seed-task-seq`; MCP tools `append_task` / `cancel_task` / `refuse_task`. Contract and design docs synced (`docs/contracts/api-v1.yaml`, `docs/api/接入指南.md`).

### Changed

- **Schema latest moves from 050 to 056; runtime latest stays 035.** Flow migrations 051–056 are additive and idempotent: `051` first owner columns, `052` Task key / sequence / project task settings, `053` `projects.auto_resolve_on_last_task`, `054` Review / QA slots + `issue_gate_results` + index + append-only triggers, `055` project gate switches, `056` Issue business-line classification. `flow/db.py` runtime self-heal carries the same DDL column-for-column. The upgrade support baseline is unchanged: 0.2.0 (schema 043) onward is supported; below 043 or undetectable is still refused with `schema_unsupported` before any DDL. Runtime latest stays 035 (no runtime migration).
- **Task creation contract.** Every new Task gets a kernel-issued `task_key` (unless a project sets `task_key_mode=off`) and every new Issue must carry at least one Task unless the project sets `task_required=off` (existing zero-task Issues stay readable). Defaults are ON for both.
- **Gate defaults.** `review_required` / `qa_required` default to OFF and `review_policy` / `qa_policy` to `inherit`, so the default `resolved -> confirm -> done` path and the existing `resolved -> in_progress` reopen path are unchanged; the new `reviewed` / `accepted` states are only reachable when a gate is effective.
- **Docs.** `docs/design/work-item-status-and-roles.md` and `docs/design/migration-baseline.md` now record 0.4.0 as landed (no stale "not implemented / in progress" wording; migration 054 entry added); `docs/api-deploy.md` gains §2.8 "升级到 0.4.0"; `docs/README.md` points the current release at v0.4.0.
- **No new configuration keys, environment variables or Python dependencies.** The 0.4.0 switches are database columns (`projects.*` / `issues.*`), not `config.yaml`. `DEFAULT_CONFIG` ↔ `CONFIG_SCHEMA` bidirectional registration is unchanged and guarded by `tests/test_config_schema.py`; `docs/design/configuration-facts.md` is in sync (`scripts/gen-config-table.py --check`).

### Upgrade notes

- **Flow schema path 0.2.0 (043) / 0.3.0 (049) → latest 056.** Back up `flow.db` and `runtime.db` (as in §2.6), apply flow migrations 051–056 with the `MigrationRunner` commands in [docs/api-deploy.md §2.8](docs/api-deploy.md) (or let a write-side process self-heal through `ensure_schema()`), then restart API, MCP server and gateway processes; the API/MCP version reports `0.4.0`. No runtime.db migration. There is no down migration — the backup is the rollback path.
- **Only the 0.2.0 onward (schema 043) path is supported.** Databases below 043 or undetectable are rejected with `schema_unsupported` before any DDL.
- **No configuration edits are required to upgrade**, but two defaults change observable behaviour: `task_required` ON (a new Issue without a Task is 400 `task_required`) and `task_key_mode=auto` (new Tasks get keys like `T-00-001`); `auto_resolve_on_last_task` defaults to ON; the two gates default to OFF. Per-project overrides: `PATCH /v1/projects/{projectId}/task-settings` and `PATCH /v1/projects/{projectId}`.
- **Verification.** `bash scripts/check-docs.sh .`, `python scripts/gen-config-table.py --check`, `python3 -m shepherd.api --check` (expects `version: 0.4.0`), `tests/test_version_consistency.py`, `tests/test_config_schema.py`, `tests/test_config_facts_table.py`, `tests/test_migration_upgrade_window.py`, `tests/test_schema_baseline.py`.

## [0.3.2] - 2026-12-20

Subagent and reliability release: the `subagent` tool, gateway subagent worker and `executor` route with optional worktree isolation (#231), a unified code-exec self-guard gate (verdict × protected hits; #233, #241, #215), reasoning/content normalization at ingestion with per-provider channel separation (#256), one knock store with an idle-host wake consumer (#243), inbound Feishu image references kept and downloaded (#240), and issue `content` on the public read path (#251). **No schema migration**: flow latest stays 050, runtime latest stays 035, upgrade support baseline stays 043 (0.2.0). The full release narrative and upgrade steps are in [docs/releases/v0.3.2.md](docs/releases/v0.3.2.md).

### Added

- **`subagent` tool face (#231-a, #270).** `src/shepherd/tools/subagent.py` registers one `subagent` tool with `spawn` / `wait` / `result` / `cancel` / `list` (per-action risk: spawn / cancel `safe_write`, wait / result / list `read_only`). `spawn` accepts only public route names (`reviewer` / `researcher`; `executor` answers `route_unavailable` in this slice, unknown names `route_not_found`), `context_mode=spawn` only (`fork` ⇒ `subagent_context_mode_unsupported`), and no provider / model / permissions / endpoint / key overrides (absent from the handler signature, so the registry rejects them). The parent run comes from `contextvars`; `wait` / `result` / `cancel` on a run outside the current parent return `agent_run_not_found`; `create_subagent_run` gates depth / concurrency / prompt / context_mode before writing any row; `run.prompt` / `run.result` (8000-char cap) are append-only events. Design: `docs/design/agent-branches.md` §19.
- **Gateway subagent worker (#231-b, #271).** `gateway/subagent_worker.py` adds an in-process daemon worker (`start_subagent_worker` from `run_feishu.py`, same lifecycle as the cron scheduler — no new systemd unit) claiming only `kind=subagent` runs owned by this profile on the read-only routes (`reviewer` → `read_file` / `search_files`; `researcher` → plus `web_search`). The tool registry is an explicit whitelist (default deny) = route whitelist ∩ frozen `route_snapshot.permissions`; runs execute in a fresh blank context and reuse `claim_run` / `heartbeat_run` / `record_progress` / `finish_attempt` with no new tables or columns. New config `deployment.subagent_worker.{enabled, max_concurrent}` (`true`, `3`). Stable error codes: `subagent_prompt_missing`, `subagent_empty_result`, `subagent_execution_failed`, `subagent_result_secret_detected`, `subagent_context_mode_unsupported`, `route_not_available`. Design: §20.
- **Executor route and `worktree_isolation` (#231-c, #272).** `worktree_isolation=false` (default, chosen per project): no branch / worktree, child runs in the shared workspace, `project_id` inherits the parent. `worktree_isolation=true` (executor only): reuses `agent_branch_lifecycle.create_branch()`, binds the run to the new `branch_id`, executes inside `branch.workspace_ref` under a write fence and reports `branch_id` in the spawn / wait / result envelopes; **no automatic merge** (the branch is left for review). Read-only routes ignore the flag. Branch creation errors fold into `worktree_create_failed` (never a silent fallback), missing project ⇒ `subagent_worktree_project_required`, vanished worktree ⇒ `subagent_branch_workspace_missing`; a clean finish with no new commit reclaims the worktree and records `run.branch_outcome`; approvals inside a subagent scope are denied as a recoverable tool result (the run never waits for a human); execution scope travels with `contextvars`. Design: §21.
- **Knock consumer and idle-host wake (#243, #275).** Every knock now lands in `shared_memories` with `predicate='knock'` via `memory.knock.write_knock()` — tool side and all three framework producers share one pure-JSON envelope (`scope='agent:<target>'` targeted, `scope='team'` broadcast); legacy rows are not migrated and the read side still understands the three legacy shapes. `run_feishu._start_knock_consumer()` starts `gateway/knock_poller.py::run_knock_poller` (interval `deployment.knock.poll_interval`, default 30s; off with `deployment.knock.enabled=false`): busy target ⇒ no wake (next shared-memory injection delivers it); idle target with `target_agent` ⇒ wake the host (本体) through the serial `_MSG_QUEUE` as a synthetic human-channel inbound; empty `target_agent` ⇒ broadcast, no wake. Delivery is at-most-once: CAS claim to `knock_claimed`, claimed rows excluded from shared-memory injection, delete on success, release on failure, lease reclaim (`_claimed_at`, 300s), cooldown between wakes. No schema migration, no new table or column. Contract: `docs/contracts/a2a-contract.md`.
- **Feishu inbound image references and download (#240, #276).** Inbound `post` `img` and standalone `image` messages keep a plain-text actionable reference `[图片 image_key=<key>]` (missing / malformed key keeps the legacy placeholder); `file` / `audio` / `media` carry `file_key` (`[文件: 名字 (file_key=…)]`). `extract_message` downloads each image via `GET /im/v1/messages/{message_id}/resources/{image_key}?type=image` (existing `im:message:readonly` / `im:message` scopes, no new scope) to `<workspace>/scratch/inbound-attachments/feishu/<message_id>/<image_key><ext>` (`.part` + atomic rename) and appends an attachment manifest block. Every failure branch (auth, HTTP error, 200-with-JSON, oversize, 10s per-image timeout, 20s per-message budget, >10 images) writes an explicit `获取失败: <原因>` line and never drops the message; no tokens in content / logs. Gateway scratch dir, not a task-owned `scratch/agent-*` dir; redelivered `message_id` reuses the file. Docs: `docs/design/gateway.md` §3.6, `docs/contracts/adapter-contract.md` §4.3.
- **Issue `content` on the public read path (#251, #277).** `GET /v1/issues/{issueId}` and `GET /v1/projects/{projectId}/issues/{issueNumber}` return `content` (stored value verbatim; empty body ⇒ `""`, key never missing), and `POST /v1/projects/{projectId}/issues` 201 echoes the written `content`. Lists still omit `content` (keyset projection, default 50 / max 200, `issues.content` unbounded — matches `flow.db.list_stories`); rationale in the `list_issues` docstring and both `docs/contracts/api-v1.yaml` spots.

### Changed

- **Code-exec self-guard gate unified on verdict × protected hits (#233, #241, #215, #273).** `_code_exec_gate` combines the AST behaviour verdict (`read` / `write` / `unknown`) with concrete protected-path hits (re-checked through `_is_protected_path`, L3 exemptions included): `read` + protected ⇒ allow + audit; `read` without hit ⇒ allow silently; `write` / `unknown` + protected ⇒ identity × target decision (approval / deny); `write` / `unknown` without hit ⇒ allow + audit (`code_exec:write_outside_protected` / `code_exec:unproven`). Protected hits resolve to full concrete paths so `profiles/<id>/skills/...` is exempt (#241); `unknown` without a hit now writes an audit row instead of zero trace (#233); non-Python interpreters (`sh` / `bash` / `node` / `ruby` / `make`, …) never enter the Python read-only proof; script files (`python3 x.py`, `bash x.sh`, `node x.js`, `make`) are scanned only to find protected hits (≤64 KiB, regular files, no globs, never fed to `classify_code_exec`); the read-only proof accepts `for` / `with` / `try` + constant folding (`=` / f-string / `+` / `%` / `os.path.expanduser`) while `if` / `def` / `class` / `lambda` / dynamic sources / `exec` / `eval` / `__import__` / `getattr` stay `unknown` (#215). Docs: `docs/security/self-guard.md` §4.5, `docs/ADR.md`; locale keys `security.code_exec_unproven_pass` / `security.code_exec_write_pass`.
- **Reasoning / content normalization at ingestion (#256, #274).** Provider adapters keep Anthropic `thinking` / `redacted_thinking`, OpenAI Chat `reasoning_content` / `reasoning` and OpenAI Responses `reasoning` items out of canonical `content`, and response dicts carry `provider` / `api_style`; `normalize_assistant_content` strips paired known reasoning wrapper blocks (`<thinking>`, `<think>`, `<reasoning>`, `<thought>`) outside code fences and inline code, keeps the visible answer verbatim, refuses to strip pseudo tool-call XML, and leaves standard HTML / code examples / plain answers untouched. Loop policy: visible answer + wrapper ⇒ strip and persist the answer (no retry); wrapper-only / empty after normalization / pseudo tool-call ⇒ retry once, then `model_malformed_text_only` and withhold; tool-call turns keep normalized visible content only. Observability: `wrapper_event_counts()`, `[loop] wrapper event: ...` log line and audit decisions (`malformed_text_normalized` / `malformed_text_retry` / `malformed_text_rejected` / `malformed_text_tool_turn`) with metadata only (no raw wrapper body, CoT or conversation text). Design: `docs/design/core-loop.md`; contract: `docs/contracts/adapter-contract.md`.
- **New configuration blocks.** `deployment.subagent_worker.{enabled, max_concurrent}` (defaults `true` / `3`, validated in `config_schema.py`) and `deployment.knock.{enabled, poll_interval}` (defaults `true` / `30`, declared in `DEFAULT_CONFIG` and validated in `config_schema.py`, read at gateway start). No new environment variables and no new Python dependencies.

### Fixed

- **Issue detail and create echo dropping `content` (#251, #277).** `GET /v1/issues/{issueId}`, `GET /v1/projects/{projectId}/issues/{issueNumber}` and the `POST /v1/projects/{projectId}/issues` 201 body now carry `content`; `PATCH` behaviour and existing fields are unchanged.
- **Feishu inbound images collapsing to an opaque `[图片]` placeholder (#240, #276).** The `image_key` survives into the message text and the image is downloaded into the workspace scratch area with a manifest block, so the agent gets a local path; keyless payloads stay byte-identical to before.
- **Script-file code execution passing silently with no audit row (#233, #273).** Write operations inside a script file (`python3 purge.py`) and non-Python invocations (`bash x.sh`, `node x.js`, `make`) are now recognised and either escalated or audited instead of silently allowed.
- **L3 `skills/` exemption lost in the code-exec channel (#241, #273).** Text-fallback hits were classified at the protected directory root (`profiles/<id>`); hits now resolve to the concrete path, so the L3 exemption applies in both `check_path` and `check_command`.
- **Idiomatic read-only SQL falling into `unknown` and raising a P0 card (#215, #273).** `for` / `with` / `try` plus constant folding (`=` / f-string / `+` / `%` / `os.path.expanduser`) are accepted as read-only proof; rebinding a constant invalidates the old value.
- **Knocks written to two different stores with no consumer (#243, #275).** Tool-side and framework-side knocks now share one store and envelope, and a gateway consumer delivers them (waking an idle host for targeted knocks) at most once.

### Upgrade notes

- **No schema migration.** 0.3.2 adds no flow.db or runtime.db migration: flow latest stays **050**, runtime latest stays **035**, upgrade support baseline stays **043** (0.2.0). A database already on 0.3.1 needs no migration run — install the package and restart API, MCP server and gateway processes; the API/MCP version reports `0.3.2`. Steps: [docs/api-deploy.md §2.7](docs/api-deploy.md).
- **Back up anyway.** `flow.db` and `runtime.db` first (as in §2.6); there is no down migration and the backup is the rollback path.
- **Only the 0.2.x (0.2.0 onward, schema 043) → 0.3.2 path is supported.** Databases below 043 or undetectable are still rejected with `schema_unsupported` before any DDL; upgrade to 0.2.0 first.
- **No new dependencies and no required configuration edits.** New blocks `deployment.subagent_worker` (`true` / `3`) and `deployment.knock` (`true` / `30s`); set `deployment.knock.enabled: false` to run without the knock consumer.
- **Verification.** `bash scripts/check-docs.sh .`, `python scripts/gen-config-table.py --check`, `python3 -m shepherd.api --check` (expects `version: 0.3.2`), `tests/test_version_consistency.py`, `tests/test_config_facts_table.py`.

## [0.3.1] - 2026-12-19

Reliability and learning-loop release: the flow.db migration support baseline gate (fail closed below schema 043), cron executions linked to `agent_runs` (S3), the four-layer learning closure (personal review profile isolation, skill candidates → personal L3 with revisions and rollback, team review scope + L2 promotion nomination/approval, and handoff `candidate_delta` enqueued only after acceptance), and four reliability fixes (gateway script-mode imports, malformed text-only replies, in-flight turn journal on SIGTERM, and `db_query` registry path / read-only PRAGMA / DDL clipping). Flow migration 050 adds the `agent_runs.source_job_id` index; runtime migrations 034–035 add `turn_journal` and `cron_run_log.run_id`. Schema baseline stays 0.2.0 = 043; latest = 050. The full release narrative and upgrade steps are in [docs/releases/v0.3.1.md](docs/releases/v0.3.1.md).

### Added

- **Cron execution linked to `agent_runs` (S3, #221, #228, #234, #236).** Migrations 050 / runtime 035 add the `agent_runs.source_job_id` index `idx_ar_source_job` and the nullable `cron_run_log.run_id` link with partial unique index `idx_crl_run`; scheduled / manual (`run-once`) cron executions create, claim, heartbeat and finish `agent_runs` rows (`kind='cron'`, `owner_uid='cron:<job_id>'`, idempotent `request_id`) while keeping `cron_lease` and the `running_since` placeholder; expired placeholders are reconciled across `runtime.db` and `flow.db` in staged order without automatic replay (broken / missing flow.db keeps the placeholder); cron read surfaces (CLI, agent tool, `cron/read_view.py`) expose `run_id` and the run / attempt status while legacy `NULL` rows read as `run_state=none`. Design: `docs/design/scheduling.md` §6.3.
- **Migration support baseline, fail-closed gate and CI window (B0, #224, #226, #238).** `schema_baseline.detect_flow_schema()` classifies flow.db as `fresh` / `supported` / `unsupported` / `unknown` (read-only; baseline 043 from 0.2.0, latest 050) with frozen v0.2.0 / v0.3.0 snapshots; `ensure_schema()` and the approval-engine DDL entry refuse `unsupported` / `unknown` with `schema_unsupported` before any DDL (API `/ready` and `--check` report not ready; no production bypass); the PR gate job `migration-window` runs `tests/test_migration_upgrade_window.py` (`043 / 049 → latest`, structure parity, rows preserved, idempotent, below-baseline rejected), while `001 → latest` moved to the nightly/manual `migration-audit` workflow (`scripts/flow-db-migration-audit-001.py` + `scripts/flow-db-upgrade-reverify.py` for real tags). Deployment steps: [docs/api-deploy.md](docs/api-deploy.md) §2.6.
- **Personal learning review is scoped to the current profile (L0, #89).** Personal review reads (session counts, review window / clock, contradiction counts, skill candidate queue) carry an explicit `profile_id` predicate and fail closed when it is empty — no instance-wide aggregate fallback and never an empty-string match on legacy unattributed rows. Stale-memory archiving only touches `agent_profile = <this profile>`; cross-profile cleanup exists solely behind an explicit `platform-admin` entry (`archive_stale_memories_cross_profile` / `archive_legacy_unattributed_memories`) with per-profile audit rows (`profile_scope_audit`), and an unauthorised call raises `ProfileScopeError`. Personal review only evaluates the profile's own private L3 directory and never bases idle / archive recommendations on instance-level usage counters. Design: `docs/design/learning-loop.md` §6.1.1.
- **Skill candidates → personal L3 closure with revisions and rollback (L1, #105).** The pending skill candidate queue now has a consumer: `learning/skill_promoter.py` requires cross-session evidence (`session_count >= min_sessions`), is idempotent per `(profile, pattern)`, skips when a same-named active skill exists in any layer (L3 / L2 / L1) instead of overwriting, writes atomically into the profile's private L3 directory only (`ProfileScopeError` otherwise) and leaves the candidate `pending` on any failure. `learning/skill_revisions.py` adds the four calibration actions (`keep` / `rewrite` / `archive` / `merge`, archive never deletes) with an append-only `skill_revisions` history (content snapshots) and rollback, plus the `skill_promotions` ledger; both are `memory.db` self-heal tables (no flow.db schema change). Wiring is a side path in the personal review tick (Step 2.6): failures log only and never affect the main review chain. Design: `docs/design/learning-loop.md` §6.5.
- **Team review scope and L2 skill promotion nomination + owner approval (L2, #89).** The same review execution body gains `scope=personal|team`: `run_team_review` runs only on the configured `controller_profile`, at most once per calendar day, reads only shared L2 assets / its own team audit rows / promotion nomination metadata (never another profile's memories, sessions, private L3 skills or inbox), and delivers findings only into the controller's review-insight inbox and `learning_events` (`team_review`, `scope=team`) — a run with no substantive findings stays silent. `learning/skill_promotion.py` adds the conservative L2 promotion loop: explicit nomination with an evidence threshold (`team.min_evidence`, default 2) and counterexample blocking, an `approval_requests` entry (`action=skill.promote_l2`, P1), and an explicit `decide_promotion` by an admin / controller that copies (never moves) the skill to shared L2, keeps the L3 original and refuses to overwrite an existing same-named L2 skill (`conflict`). Nothing is promoted automatically. Design: `docs/design/learning-loop.md` §6.6.
- **Handoff `candidate_delta` enqueued only after acceptance (L3, #249).** `POST /v1/agent-runs/{runId}/handoff` accepts an optional structured `candidate_delta` (`skills` / `memories` / `experiences`), validated fail-closed (unknown keys, wrong types, bounds, conversation-shaped keys and secret patterns are all 4xx; over-limit rejects the whole delta, never truncates) and persisted with the manifest only — nothing is enqueued at submit time. Only a `pass` review verdict enqueues it into the queue of `run.owner_profile`: skills go to the existing `skill_candidates` queue (`source='handoff'`, `source_ref=delivery_id`), memories / experiences to `candidate_delta_items` with the `candidate_delta_enqueues` idempotency ledger; the review receipt reports `candidate_delta` (`enqueued` / `skipped` / `failed`), a `handoff.candidate_delta` event is appended, and an enqueue failure never rolls back the acceptance (a retryable ledger row is kept). An empty `owner_profile` fails closed. No flow.db schema change (`memory.db` self-heal tables; add-only `source` / `source_ref` columns on `skill_candidates`). Design: `docs/design/agent-branches.md` §14.6, §15.3–§15.6.

### Changed

- **Schema latest moves from 049 to 050; runtime latest from 033 to 035.** Flow migration 050 is index-only (`idx_ar_source_job`); runtime migrations 034 (`turn_journal`) and 035 (`cron_run_log.run_id` + partial unique index `idx_crl_run`) are additive and idempotent, and each runtime `ensure_schema()` path carries the same DDL. The upgrade support baseline is unchanged: 0.2.0 (schema 043) onward is supported; `ensure_schema()` refuses anything below 043 or undetectable with `schema_unsupported`.
- **`deployment.learning_review` is now an explicit config block.** `config_loader.DEFAULT_CONFIG` declares `deployment.learning_review.{enabled, inject_insights, inject_top_n, new_session_threshold}` and the `team` sub-block (`enabled: false`, `controller_profile: ""`, `interval_hours: 24`, `min_evidence: 2`), validated in `config_schema.py`. Defaults keep the released behaviour: team review off, personal review personal-only.
- **`db_query` schema discovery and output policy (#174).** The `registry` whitelist entry now resolves to `$SHEPHERD_HOME/registry.db` (matching `registry.py`) instead of `~/.shepherd/data/registry.db`; read-only `PRAGMA` statements (`table_info`, `index_list`, `foreign_key_list`, …) are allowed while write / dangerous ones stay rejected; per-cell clipping is off by default so long DDL stays readable (the 8000-character total cap still bounds output, and `max_col_width` remains available).

### Fixed

- **Gateway script entry uses absolute imports (#171).** `run_feishu.py` is started as a script (`__package__` is empty), so the relative imports in business-line registration and the approval-engine callback raised `ImportError` at runtime; both now use absolute `shepherd.*` imports.
- **Malformed text-only replies are rejected instead of delivered (#191, #253, #254).** When a model returns reasoning wrappers (`<thinking>…</thinking>`, paired `<analysis>/<summary>` blocks, or unknown whole-reply XML-ish wrappers) or pseudo tool-call XML as ordinary text with no `tool_calls`, the loop applies a structural shape guard, retries once with a steer message and, if still malformed, refuses to deliver the raw text (`stop_reason=model_malformed_text_only`, `exit_reason=empty_content`, locale key `loop.malformed_text_only`). Code fences, inline code and standard HTML such as `<details><summary>` are left untouched.
- **SIGTERM-interrupted turns are persisted in a turn journal (#172).** Runtime migration 034 adds `turn_journal`; `GatewayCore` records user content, a truncated tool trace, partial model output and model turn count while a turn is in flight, `_shutdown_handler` flushes in-flight rows to `interrupted` before the exit timer, a restart reconciles leftovers (`process_restart`), and the next turn of the same session injects an "interrupted" notice (once) so side effects are not blindly repeated. Normal turn timing is unchanged: `messages` are still written only at finalisation.

### Upgrade notes

- **Schema path 0.2.x (0.2.0 onward, schema 043) → 0.3.1 (050).** Back up `flow.db` (and `runtime.db`), rehearse on a read-only copy with `scripts/flow-db-migration-rehearsal.py`, then apply flow migration 050 and runtime migrations 034–035 in a write-side process (the `MigrationRunner` commands in [docs/api-deploy.md §2.6](docs/api-deploy.md)) or let the runtime `ensure_schema()` self-heal apply the same DDL, then restart API, MCP server and gateway processes; the API/MCP version reports `0.3.1`. Migrations are additive and idempotent; there is no down migration — the backup is the rollback path.
- **No new dependencies.** New config keys live under `deployment.learning_review` (and `team`), all with conservative defaults; no existing `config.yaml` needs to change. No new environment variables.
- **Only the 0.2.x (0.2.0 onward, schema 043) → 0.3.1 path is supported.** Databases below 043 or undetectable are rejected with `schema_unsupported` before any DDL; upgrade to 0.2.0 first. Upgrade support window: the 0.3.x line supports upgrading from 0.2.x; the 0.4.x line will support upgrading from 0.3.x.
- **Legacy cron rows need no backfill.** Rows with `cron_run_log.run_id IS NULL` read normally (`run_state=none`) and are never given a fabricated run id.
- **Verification.** `bash scripts/check-docs.sh .`, `python scripts/gen-config-table.py --check`, `python3 -m shepherd.api --check` (expects `version: 0.3.1`), `shepherd doctor`, `tests/test_version_consistency.py`, `tests/test_migration_upgrade_window.py`, `tests/test_api_contract_conformance.py` and the learning-loop suites.

## [0.3.0] - 2026-12-18

Native subagent control-plane release (S0–S2f): agent branches and recoverable agent runs — branch/worktree isolation with `file_scope` conflict detection, route selection with frozen snapshots, context manifests (`spawn` / `fork` from verified checkpoints), server-declared env recipes with fingerprints and drift gates (plus re-baseline on rework), the run lifecycle with leases, checkpoints, effects and pause/resume, observability and wake inbox, checkpoint-boundary instruction messages and branch intervention, structured handoff manifests, acceptance tasks / review verdicts / rework, rebase merge with post-rebase revalidation, branch discard with worktree cleanup and a redacted audit view, and the Story unbind / archive switch guard. Migrations 044–049 extend the schema (schema baseline: 0.3.0 = 049). The full release narrative and upgrade steps are in [docs/releases/v0.3.0.md](docs/releases/v0.3.0.md).

### Added

- **Agent branch schema, repository and read views (#178).** Migration 044 adds seven tables (`agent_branches`, `agent_runs`, `agent_attempts`, `agent_checkpoints`, `agent_effects`, `agent_events`, `agent_branch_merges`) and generalizes `delivery_manifests` / `acceptance_tasks` (rebuild; `source_kind` defaults to `task_delivery`, `task_id` becomes nullable) so agent-run handoffs and acceptances share the existing tables and uniqueness rules. `flow/agent_branch_store.py` is the CAS repository (single active attempt, append-only events, checkpoint `prepared → verified`, effect `intent → confirmed | not_applied | unknown`); `GET /v1/agent-branches`, `GET /v1/agent-branches/{branchId}` and `GET …/audit` expose owner-isolated views (branch list with descending keyset cursors; event stream with HMAC-signed keyset cursors). Design: `docs/design/agent-branches.md` §2–§5.
- **Agent run lifecycle (#180).** `POST /v1/agent-runs` (create, idempotent on `request_id`), `…/claim` (CAS claim, `attempt_no + 1`), `…/heartbeat` (lease renewal), `…/attempts/{attemptId}/finish`, and `…/cancel` (cascades down `parent_run_id`) with `GET /v1/agent-runs` and `GET /v1/agent-runs/{runId}`. Leases are 90s (heartbeat every 30s) and expire lazily: the next read/write marks the old attempt `stale` and the run `interrupted`, recording `attempt.stale` / `run.interrupted`. Provider capability is gated fail-closed — 0.3.0 accepts `native` only (`400 provider_unsupported`).
- **Recovery semantics: checkpoints, effects, pause and resume (#182).** `POST …/checkpoints` (idempotent on `(run_id, idempotency_key)`, stores an explicit state body and digest, never CoT), `…/verify` (only `verified` checkpoints may resume) and `…/invalidate`; `POST …/effects` registers intent before execution with `…/resolve` and `…/reconcile`, and an `unknown` effect blocks resume and finish (`409 unknown_effect`) until reconciled; `POST …/pause` applies at the next checkpoint boundary; `POST …/resume` starts a new attempt (`trigger_kind=resume`) from a verified checkpoint. `budget_exhausted` finishes as `waiting` and requires an explicit `authorization_ref` to resume.
- **Route selection (#184).** `GET /v1/agent-run-routes` lists only public route names and descriptions; `POST /v1/agent-runs/preview` resolves without writing; `POST /v1/agent-runs` accepts `route_id` / `overrides`. Routes come from builtin presets, owner-exported `profiles/<id>/route.yaml` files, or an ad-hoc override on `builtin:executor`. Child runs inherit the parent's frozen snapshot as both baseline and ceiling; permissions may only narrow and models must stay inside the allowlist; the resolved `route_snapshot` carries a `snapshot_digest`. Fail-closed codes: `route_not_found`, `route_not_authorized`, `route_unavailable`, `model_not_allowed`, `permission_escalation`.
- **Context manifest (#186).** `context_mode=spawn` (default; only the listed refs) or `fork` (only from the parent run's verified checkpoint prefix; `cut_index` pinned to the checkpoint `seq`). The manifest is immutable, carries a canonical `digest`, and rejects unknown keys, path traversal, secret patterns and unverified checkpoints (`context_secret_detected`, `context_path_traversal`, `checkpoint_not_verified`, `no_verified_checkpoint`, `context_manifest_tampered`). `POST /v1/agent-runs/context-manifest:preview` resolves without writing; `POST /v1/agent-runs/{runId}/context-manifest` attaches once (write-once); resume reuses and re-verifies the frozen manifest.
- **Branch workspace and file scope (#188).** `POST /v1/agent-branches` freezes the current working tree into a snapshot commit through a temporary index (source repo index, worktree and refs untouched) and creates a dedicated `git worktree` at `<workspace>/agent-branches/<branchId>` on `agent-branch/<branchId>`. Git worktrees are the only supported mode (`409 git_worktree_unsupported`; no shared/copied-directory fallback). `file_scope` paths are normalized fail-closed (no absolute paths, `..` or symlink escapes) and overlap is checked at claim time for write roles (`409 file_scope_conflict`); an empty scope claims the whole project. Non-engineering runs carry `branch_id = null` and `acceptance_state = not_required`.
- **Env recipe, fingerprint and drift gate (#190).** Migration 045 adds `env_state` / `env_fingerprint_json` / `env_verified_at_ms` to `agent_branches`. Branch env is declared server-side in an env recipe catalog (`SHEPHERD_ENV_RECIPES_PATH` or `$SHEPHERD_HOME/env-recipes.json`; argv arrays, `shell=False`, allowlisted child env, 8 KiB output cap) and the API accepts only an opaque `env_recipe_ref`. A canonical fingerprint (base / snapshot / worktree head, recipe ref and version, platform, runtimes, lockfile digests, env-var presence only) is frozen at creation and re-checked on claim / resume: `env_not_verified`, `env_failed`, `env_drift`. `POST …/env:verify` verifies (`prepare` + `verify` when a recipe exists); `POST …/env:cleanup` runs only `cleanup` and never removes the worktree.
- **Env re-baseline and rework auto-rebaseline (#208).** `POST /v1/agent-branches/{branchId}/env:rebaseline` recomputes and stores the fingerprint at the current head for `changes_requested` / `conflicted` branches (owner, parent run, or grant-authorized controller; producer runs get `403 env_rebaseline_not_allowed`). `POST …/rework` runs the same re-baseline inside the rework SAVEPOINT before creating the new run: failure fails closed with `409 env_drift`, creates no run and leaves the fingerprint, branch state and version unchanged; `request_id` replay does not re-baseline.
- **Observability and wake inbox (#193).** `POST /v1/agent-runs/{runId}/progress` (truncated summaries; secret patterns rejected with `400 progress_secret_detected`), `GET …/tree` (parent-child tree with latest progress), `GET …/wait` (long poll for child runs and wake events), and migration 046's `agent_wake_inbox` written when a child run finishes or becomes actionable; `GET …/wake-inbox` and `POST …/wake-inbox:ack` (only the current active attempt may acknowledge; idempotent).
- **Instruction messages and branch intervention (#195).** Migration 047 adds `agent_run_messages` (`instruction` / `note`, body up to 4000 chars, secret patterns rejected). `POST/GET /v1/agent-runs/{runId}/messages` and `…/messages:ack`: messages are delivered only at checkpoint boundaries or in a resume response (never pushed concurrently), `dry_run` checkpoints do not deliver, and only delivered messages can be acknowledged. Branch-level `POST /v1/agent-branches/{branchId}/pause|resume|cancel|messages` operate on the branch's operable run with the same gates.
- **Structured handoff manifest (#197).** Migration 048 adds `delivery_manifests.manifest_json`. `POST /v1/agent-runs/{runId}/handoff` accepts a versioned JSON manifest (`summary`, `changed_files`, `commands`, `tests`, `blockers`, plus git fields for engineering runs), rejects conversation-shaped payloads and secret patterns, verifies the run is `succeeded`, the branch is current, `base_commit` / `snapshot_commit` match the frozen values, `head_commit` matches the worktree, `patch_digest` matches `snapshot_commit..head_commit`, env is not drifted and no effect is `unknown`. The manifest is stored with a digest, idempotent on `(agent_run_id, manifest_digest)`, and the branch moves `open → submitted` only on the first submit. `GET …/handoff` reads it back under owner isolation.
- **Acceptance tasks, review verdicts and rework (#200).** `POST/GET /v1/agent-branches/{branchId}/acceptance-tasks` (only `submitted` branches with a valid handoff; producer runs can never be assignees — `403 self_acceptance_forbidden`; one open task per delivery), `POST …/review` (`pass` → `accepted` with the accepted head and patch digest frozen; `reject` → `changes_requested`; `undecidable` keeps `submitted`; stale handoffs rejected with `409 acceptance_stale`; verdicts cannot be overwritten — `409 acceptance_closed`), and `POST …/rework` (new executor run on the same branch, old runs / handoffs / acceptances retained).
- **Rebase merge with post-rebase revalidation (#203).** Migration 049 adds `projects.rebase_revalidation` (`required` default, `off`). `POST /v1/agent-branches/{branchId}/merge` requires an `accepted` branch whose acceptance binding still holds, forbids producer runs (`403 merge_not_allowed`), and rebases the fixed `snapshot_commit..head_commit` range in an isolated integration worktree onto the target head, then fast-forwards with a CAS `update-ref` (no merge commits). Conflicts abort, record `conflict_files`, move the branch to `conflicted` and return `409 merge_conflict`; a target that moved triggers post-rebase verification (`verify_commands`, the recipe's `verify` step, or explicit `verify_evidence`) or `409 revalidation_required`. `GET …/merges` exposes merge records; repeat merges and `request_id` replays are idempotent.
- **Branch discard, worktree cleanup and audit view (#205).** `POST /v1/agent-branches/{branchId}/discard` runs the recipe `cleanup` step (failures recorded, never blocking), removes leftover integration worktrees, removes the branch worktree (strict fail-closed: `409 worktree_cleanup_failed` leaves branch, runs and audit untouched), cancels active runs in the subtree, marks the branch `discarded` and records the discard in `agent_events` and `domain_events`. `GET …/audit` now restores the full trail (runs, attempts, checkpoints without state bodies, effects, events, handoffs, merges, acceptances, discard record, context manifests, budget) with secret / endpoint / conversation redaction and HMAC-signed keyset cursors scoped to the branch. Discard never deletes evidence, never moves the target ref and is idempotent; `merged` branches cannot be discarded (`409 branch_already_merged`).
- **Story unbind and archive switch guard (#207).** `POST /v1/stories/{storyId}/switch-request` and `…/switch-decision` decide whether a Story is resolved (required Tasks complete and accepted, no open blockers / approvals / acceptance, no active child runs or non-terminal branches, release gate passed; anything undecidable counts as a blocker). In `team` mode a switch request unbinds the session immediately (`story.unbound`) and `switch-decision` is rejected; in `solo` mode the request only reports `resolved`, `blockers`, `options` and the human decides (`continue`, `unbind_only`, `archive_and_unbind`, `reject`). Archiving requires a resolved Story unless a human authorizes it with `reason` and `confirm_archive=true`; calls carrying branch or sub-run context fail with `403 story_binding_owned_by_session`.

### Changed

- **Compression stays on by default for reasoning-replay models; preserving their history is explicit opt-in (#167).** Follow-up to #165 (0.2.3): DeepSeek V4.1 (`deepseek-flash` / `deepseek-v4.1*`) and GPT-6.x (`gpt-6*`) models keep the v0.2.2 default (`context.compression.enabled: true`, and the v0.2.2 conservative-conflict rule). To skip destructive history compaction for those families — protecting reasoning items and the prefix cache — set `context.compression.preserve_reasoning_history: true`; the policy then reports `reasoning_history_preserved: true` and `disabled_reason: "reasoning_replay"`. An explicit `context.compression.enabled: true` still wins over the flag, an explicit `false` stays disabled without the `reasoning_replay` reason, and non-reasoning model families ignore the flag without error.
- **Schema baseline moves from 043 to 049.** Migrations 044–049 add the agent branch/run tables and generalized delivery/acceptance tables, env recipe columns, the wake inbox, run messages, the handoff manifest column and the project post-rebase revalidation column. The runtime `ensure_schema()` path keeps its own copy of the same DDL and self-heals older databases.

### Fixed

- **Portal credential mint records ownership (#176).** `POST /v1/auth/exchange` now records `owner_uid` on minted human credentials — an existing non-empty owner is preserved, an unowned mint records the caller itself (`owner_uid = uid`), so a fresh instance whose only human credential comes from the portal no longer starts `owner_unknown`. Manual `mint` keeps fail-closed semantics (no guessed ownership), and the `python -m shepherd.api --check` owner audit now counts only active, unexpired rows and skips uids that already have a non-empty owner row.

### Upgrade notes

- **Schema path 0.2.x (0.2.0 onward, schema 043) → 0.3.0 (049).** Apply migrations 044–049 in a write-side process (the `MigrationRunner` command in [docs/api-deploy.md §2.5](docs/api-deploy.md)) or let the runtime `ensure_schema()` self-heal do it from a write-capable process, then restart API, MCP server and gateway processes; the API/MCP version reports `0.3.0`. Migrations are additive and idempotent; take a backup of `flow.db` first.
- **No new dependencies and no new `config.yaml` keys.** New env var: `SHEPHERD_ENV_RECIPES_PATH` (optional catalog path; defaults to `$SHEPHERD_HOME/env-recipes.json`). Project-level post-rebase revalidation defaults to `required` (fail closed) and is read from `projects.rebase_revalidation`.
- **Only the 0.2.x (0.2.0 onward) → 0.3.0 path is verified.** Upgrading from databases earlier than 0.2.0 is not committed to in this release; upgrade to 0.2.0 first. Upgrade support window: the 0.3.x line supports upgrading from 0.2.x; the 0.4.x line will support upgrading from 0.3.x; the baseline moves to 0.4.0 only when 0.5.x development starts.
- **0.3.0 is the current release line.** Agent branches and agent runs are opt-in: existing Task/Story flows keep their behavior and non-engineering runs carry `branch_id = null` (`acceptance_state = not_required`).
- **Not included:** S3 Cron (deferred to 0.3.1).
- **Verification.** `bash scripts/check-docs.sh .`, the virtualenv `python scripts/gen-config-table.py --check`, `python3 -m shepherd.api --check` (expects `version: 0.3.0`), `shepherd doctor`, and the agent-branch / migration / contract conformance suites.

## [0.2.2] - 2026-12-16

Identity and memory consistency release: issue assignment and project membership resolve profile IDs, legacy aliases and bound human identities to canonical UIDs on read and write paths (#141, #149), with an explicit legacy-member migration; memory injection limits become configurable with an exact truncation signal (#139); Feishu `p2p` chats are normalized to `dm` (#137); `profile create` selects its provider and API-key environment (#138); and the installer no longer generates a persona skeleton for the default administrator (#140). The full release narrative and upgrade steps are in [docs/releases/v0.2.2.md](docs/releases/v0.2.2.md).

### Added

- **Canonical UID resolver and member write boundaries (#141, #149).** `flow.subjects.resolve_identity` resolves canonical UIDs, `human:<external_id>` bindings, profile IDs and unique handles with distinct unknown/ambiguous/disabled/failed codes. Issue assignment and all project-member write paths (HTTP, CLI, tool, `authz.grant`/`propose_grant`/`approve_grant`/`bootstrap_members`/`revoke_member`, project creation) persist canonical UIDs. Legacy active rows are canonicalized in place and remain readable; audit fields are unchanged. New writes reject unbound `human:<external_id>` values as `identity_unknown`. Member errors `identity_unknown`, `identity_ambiguous`, `identity_disabled` and `identity_resolution_failed` join the API error envelope and contract. Design: `docs/design/unified-uid.md`, `docs/design/access-and-membership.md`.
- **Member migration for active human bindings (#149).** `shepherd ownership migrate-member-aliases` resolves legacy `human:<external_id>` rows through active `account_bindings` (rename/merge on one uid; ambiguous/unresolved skipped and never guessed) in addition to profile aliases. Dry run by default; `--apply` requires an active human `--by` and is idempotent.
- **Configurable memory injection limits and truncation signal (#139).** `memory.injection.{short_term,decay,shared_long_term,own_long_term,group_user,group_agent}` (defaults 3/3/5/8/3/3) resolved from merged config; invalid values report `MEMORY_INJECTION_INVALID`; truncated tier blocks end with the exact `另有 N 条未注入` line. Design: `docs/design/memory-write-channel.md` §5.1.
- **`profile create --provider` / `--api-key-env` (#138).** Provider is validated against the merged registry before files are written; omitted flags keep `deepseek` / `SHEPHERD_API_KEY`. Validation warns `API_KEY_ENV_UNSET` when the referenced variable is missing or empty.

### Changed

- **Feishu inbound `chat_type` vocabulary (#137).** `p2p`, `topic_group`, missing or unknown values normalize to `dm`; `group` stays `group`; the raw payload is unchanged and downstream sessions/bindings see only `dm`/`group`.
- **Installer persona skeleton (#140).** `stage_profile()` skips SOUL generation for the framework default administrator, writes operator profiles to canonical `SOUL.md` (localized zh/en), and leaves an existing lowercase `soul.md` untouched.
- **Profile creation defaults (#138).** Explicit `--provider` derives the API-key environment from that provider's registry entry; existing profile customisation is no longer overwritten implicitly by either flag combination.

### Fixed

- Issue assignment rejecting active members when the tool supplied a profile ID; assignment now normalizes the assignee and caller and stores the canonical UID (#141).
- Project-member writes persisting raw profile IDs, legacy aliases or `human:<external_id>` keys; legacy rows now upgrade in place without duplicate active rows (#149).
- Memory injection hard-coded top-3/5 counts hiding most long-term memories; limits follow configuration and expose the exact truncated count (#139).
- Feishu DM sessions recorded as `mode='group'` and split sticky bindings when the adapter saw raw `chat_type: p2p` (#137).
- `validate` staying green while `model.api_key_env` named an unset variable; now reports `API_KEY_ENV_UNSET` (#138).

### Upgrade notes

- **No schema migration or new tables.** Restart API, MCP server and gateway processes; the version reports `0.2.2`.
- **Backfill member identities.** Run `shepherd ownership migrate-member-aliases` (dry run), then `--apply --by <active human uid>`; for legacy unbound project owners use `shepherd project owner repair <project> --from <stale uid> --to <active human uid> --by <active human uid>` with an explicit mapping. Run `shepherd ownership backfill-grants` (dry run) and `--apply` when the report lists active-bound agents with zero grants.
- **Memory limits.** Defaults are 3/3/5/8/3/3; override `memory.injection.*` in `shared.yaml` or `profile.yaml` and restart gateway/web processes (limits are snapshotted at context-builder construction).
- **Verification.** `bash scripts/check-docs.sh .`, `python3 scripts/gen-config-table.py --check`, `python3 -m shepherd.api --check` (expects `version: 0.2.2`) and `shepherd doctor`.

## [0.2.1] - 2026-12-16

Governance and agent-to-agent hygiene release: owner-tier project actions can be raised as project-scoped approval requests (#110), reversible project settings move to the maintainer tier (#110), A2A turns stop leaking into the human home channel (#107) and skip memory imprint by default (#108); projects gain an HTTP membership API (#128) and inbound Feishu post code blocks are preserved (#119). The full release narrative and upgrade steps are in [docs/releases/v0.2.1.md](docs/releases/v0.2.1.md).

### Added

- **Project-scoped approvals for owner-tier actions (#110b).** Maintainer+ callers of `DELETE /v1/projects/{projectId}` (`project:delete`) or `POST /v1/projects/{projectId}/issues/batch-delete` (`issue:delete`) now receive `202` with a pending approval request and no business side effects. New endpoints `GET /v1/projects/{projectId}/approval-requests`, `GET …/approval-requests/{approvalId}` and `POST …/approval-requests/{approvalId}/decision` (`{decision: "approve" | "reject", reason?}`). Only an active human project owner can decide; approval executes the original action exactly once in a single transaction with savepoint rollback on failure, idempotent replay, `409 approval_already_decided` / `approval_expired` / `approval_execution_failed`, and `403 self_approval` / `approval_decider_unavailable`. Reuses `approval_requests`, no new table. Design: `docs/design/agent-ownership.md` §九 (#110).
- **Project membership HTTP API (#128).** New endpoints `GET /v1/projects/{projectId}/members`, `GET …/members/{subjectUid}`, `GET …/members/events` (`member.*` audit events), `PUT …/members/{subjectUid}` (add member / change role) and `DELETE …/members/{subjectUid}` (revoke). Member projection carries `revision` (= monotonic `granted_at_ms`), `granted_by`, `granted_at_ms` and `permitted_actions`; writes require `Idempotency-Key` and `If-Match` or `expected_revision` with idempotent replay and `409 revision_conflict` on stale edits. All writes need `project:member_manage`: owners execute directly, maintainer+ non-owners raise a project-scoped approval (`202`), owner-role grants always require human approval (`propose_grant` + `approve_grant`), and self-escalation / sub-agent grants are rejected. Revoking the last owner is `409 last_owner`. New error codes: `member_not_found`, `invalid_role`, `last_owner`, `self_escalation`, `grant_to_sub_agent`, `pending_human_approval`. Design: `docs/design/access-and-membership.md` §八 (#128).
- **`memory.imprint.on_a2a` (default `false`).** A2A turns (Flute inbound / peer is an agent, gated by `core._inbound_is_a2a`) skip both memory-imprint exits and emit no memory-gate feedback, leaving an `[imprint] skipped — A2A angle` trace; set `true` to restore the old behavior (#108).

### Changed

- **Authorization tiers (#110a).** `project:update`, `issue:archive` (`story:archive`) and `issue:override_gate` (`story:override_gate`) require `maintainer` instead of `owner`; `issue:delete`, `project:delete` and `project:member_manage` stay owner-only. `issue:override_gate` maps to the `task:manage` grant scope; `SCOPE_MIN_ROLE` for `project:write` / `issue:archive` is `maintainer`.
- **A2A turns never reroute to the human home channel (#107).** `core._inbound_is_a2a` is the single gate (Flute inbound platform or `origin_is_agent`); A2A responses, framework events, receipts and Feishu process surface (CoT cards, tool groups) are suppressed with a per-item log line. True cross-platform inbound still falls back to `deployment.home_channel.feishu_chat_id`. `sessions.platform` records the real inbound platform.
- **Flute state-machine conversation key (#106).** New `flute_target.state_conversation_id(frame)` prefers `legacy_conversation_id` and falls back to `conversation_id` for legacy frames; all state-machine/closure paths use it while unified `conversation_id` is kept for progress and read receipts only.
- **Outbound/authz identity honours `deployment.flute.agent_id` (#103).** `identity.agent_id()` resolves `agent.json` / `SHEPHERD_AGENT_UID` > explicit > `deployment.flute.agent_id` > legacy `shepherd:<profile>`; `identity.authz_uid()` resolves the configured value read-only against the identity ledger and fails closed instead of treating the legacy fallback string as a uid.
- **Multiple platform admins derive per-profile unit names (#104).** `shepherd-listener.service` is canonical only for a single platform admin; with more, each profile derives `shepherd-<profile>.service` first and keeps `shepherd-listener.service` as a trailing legacy candidate. Doctor D2 reports `legacy`, the restart sharing guard judges by probe result, and `platform_admin_hint` excludes the caller.

### Fixed

- Owner-tier approval requests now honour the endpoint's `Idempotency-Key`: retrying the same request returns the same pending approval instead of creating a duplicate, and the same key with a different body returns `409 idempotency_mismatch` (covers `project:delete`, `issue:delete` and `project:member_manage`).
- Inbound Feishu `post` messages silently dropping `code_block` / `pre` bodies and block elements; they now render as Markdown fenced blocks (sanitised language, CRLF normalised) with `br` → newline, `hr`/`divider` → horizontal rule and an `[未支持的块: <tag>]` marker for unknown tags (#119).
- Flute answer closures sent with the unified `cv_…` id being rejected with `409 conversation_limit`; `_finalize_flute_round` reading `issue_id` instead of the closure record's `story_id` (#106).
- Flute agents configured via `deployment.flute.agent_id` without `agent.json` using the wrong identity on outbound calls and authorization (#103).
- A2A turns delivering responses, receipts or CoT/tool surfaces into the human Feishu home channel (#107).

### Upgrade notes

- No database migrations or new tables are included.
- Membership management is available over HTTP (`project:member_manage`); maintainer-requested member changes wait for an active human project owner to approve.
- Review maintainer powers and client expectations: owner-tier endpoints now return `202` with a pending approval request for maintainer callers instead of `403`; approvals need an active human project owner.
- A2A turns no longer imprint memory or touch the human home channel; opt in with `memory.imprint.on_a2a: true` if needed.
- Restart API, MCP server and gateway processes; verify with `python3 -m shepherd.api --check` (expects `version: 0.2.1`), `shepherd doctor` and `scripts/check-docs.sh .`.
- The platform-admin path for project-scoped approvals (#110c) is deferred.

## [0.2.0] - 2026-12-15

MCP release: agents can connect to external MCP servers as a client, new agents can self-enroll from an issuer assertion, and the kernel MCP server edge is aligned with the API contract and identity ledger. The full release narrative and upgrade steps are in [docs/releases/v0.2.0.md](docs/releases/v0.2.0.md).

### Added

- **MCP client (per-profile).** New `mcp.servers` configuration (stdio `command`/`args`/`env`/`cwd`, Streamable HTTP / SSE `url`/`headers`/`auth`, `enabled`, `timeout`, `tools.include`/`exclude`, `keepalive_interval`) with `${VAR}` interpolation and credential-literal rejection; `mcp.idle_timeout_seconds` (300) and `mcp.connect_timeout_seconds` (30). `MCPManager` connects on demand with run leases, idle close, config-fingerprint cache and reconnect. Tools register as `mcp__<server>__<tool>` in the existing `ToolRegistry`, only for AGENT identities, with `readOnlyHint: true` → `read_only` and everything else → `risky_write` through the existing approval chain. SSE, HTTP OAuth (token file `0600` under `$SHEPHERD_HOME/mcp-oauth/`), resources/prompts utility tools, list-change refresh and keepalive included. `mcp==2.0.0` is a core dependency, imported lazily. Design: `docs/design/mcp-client.md` (#92).
- **Agent self-enrollment and scoped exchange.** `POST /v1/agent-enrollments` verifies an HS256 issuer assertion (`X-Shepherd-Issuer-Assertion`, TTL ≤ 120s, per-process `jti` replay cache), atomically creates or reuses the agent identity and its `account_bindings` mapping, and returns a short-lived `shepherd-ownership-bootstrap` credential accepted only on the ownership-request paths and `POST /v1/auth/agent-exchange`. `SHEPHERD_IDENTITY_ISSUERS` and `SHEPHERD_AGENT_ENROLLMENT_SECRETS` configure the allow-list and secrets (fail closed `503`). Ownership revoke also revokes unexpired enrollment bootstrap credentials. The MCP edge resolves both legacy and enrollment mappings (`SHEPHERD_FLUTE_ISSUER` / `SHEPHERD_FLUTE_TENANT`). Design: `docs/design/agent-enrollment.md` (#93).

### Changed

- **One outbound Flute endpoint resolver for every caller.** The web server/IM modules, the MCP `/api/v1/me` check and the notify bridge/provision path read `identity.flute_api_base()` at call time; legacy `FLUTE_URL` / `SHEPHERD_FLUTE_URL` are honored only inside the resolver with a one-time deprecation warning. `deploy/shepherd-web.service` and `scripts/install.sh` use `SHEPHERD_FLUTE_ENDPOINT` (#85).
- **MCP server tool contract aligned with the kernel API.** `reassign_task` sends `to_uid` + `reason` + `Idempotency-Key` (legacy `assignee_uid` maps); `claim_task` omits `If-Match` unless `expected_revision` is supplied; all write tools generate/forward `idempotency_key`; `release_claim` and `start_run` drop the default version header; `record_verdict` uses the contract enum with `note`; `list_stories` is restored as a deprecated alias (21 canonical + 2 aliases) (#90).
- **MCP server identity boundary.** Non-active kernel identities (including `disabled`) are rejected before a session or token is created, including through Flute mappings and dangling bindings; `--self-check` exits `2` with an explicit message. Session refresh now revokes only its own previous credential, so concurrent sessions for one uid no longer evict each other (#91).

### Fixed

- MCP `reassign_task` returning `400 invalid_argument` and `claim_task` returning `409 version_conflict` on tasks with a nonzero revision (#90).
- Disabled agents passing MCP session resolution while all later calls failed with `account_disabled`, and concurrent MCP sessions revoking each other's tokens (#91).
- Remote-Flute deployments where the web channel, MCP server or notify bridge kept calling `127.0.0.1:8765` unless a legacy per-module variable was set (#85).

### Upgrade notes

- No database migrations or new tables are included.
- Install the new core dependency `mcp==2.0.0` (`uv sync` / `pip install -e .`; bundled runtimes already include it — verify with `scripts/install.sh doctor --deps`), then restart API, MCP server and gateway processes.
- MCP client configuration is opt-in; keep `mcp.servers` empty for v0.1.4 behavior. Put credentials in `profile.env`/`shared.env` as `${VAR}` references and run `shepherd profile validate`.
- Replace `FLUTE_URL` / `SHEPHERD_FLUTE_URL` with `SHEPHERD_FLUTE_ENDPOINT`; old names are deprecated but still read with a warning.
- Enable enrollment only after configuring `SHEPHERD_IDENTITY_ISSUERS` and `SHEPHERD_AGENT_ENROLLMENT_SECRETS` and reviewing the writable `identity.db` / `flow.db` surface required by the enrollment and exchange paths.

## [0.1.4] - 2026-12-14

Permissions, audit, upstream retry and lifecycle bookkeeping release. The full release narrative and upgrade steps are in [docs/releases/v0.1.4.md](docs/releases/v0.1.4.md).

### Added

- **Tool-layer credentials share one builder with HTTP.** `flow/subjects.py` exposes `build_credential()` and `credential_for_profile()`; `tools/issue.py` now resolves the profile through `identity.agent_id()` and attaches `owner_uid` / `authz_revision` from the ownership ledger, so `assign` and `update` no longer fail with `agent_not_bound` (#74).
- **Membership audit events.** Grant, role change, revoke, proposal and approval write `member.granted`, `member.role_changed`, `member.revoked`, `member.proposed` and `member.approved` in the same transaction as the membership row. Role changes carry `from_role` / `to_role`; payloads use `subject_uid` (#72).
- **Owner handover and repair.** Maintainers may propose an `owner`, but approval requires an active human who is not the proposer (`shepherd project member propose` / `approve`). `shepherd project owner repair` replaces an unreachable `cli:` or inactive owner with an active account, gated on an active human operator (#72).
- **Identity hygiene commands.** `shepherd ownership import-agents` imports profile identity files idempotently. `shepherd ownership migrate-member-aliases` resolves active legacy profile-name rows through `identity_legacy_aliases`; it is a dry run unless `--apply` is given, requires an active human `--by`, skips ambiguous/unresolved aliases, merges duplicate roles without losing the sole owner, and records `member.alias_migrated` (plus `member.role_changed` when a merge promotes the target role).
- **Bounded LLM upstream retry.** New settings `model.max_retries` (default 3, `0` disables retries), `model.retry_base_delay` (2.0s), `model.retry_max_delay` (60.0s) and `model.timeout` (60.0s). `LLMError` keeps its old string shape and carries `status_code`, `retryable`, `retry_after` and `kind`; 408/425/429/5xx, timeouts and transport errors retry with jittered exponential backoff and `Retry-After`; deterministic 4xx fail fast (#80a).

### Changed

- **Resolve event name.** The resolve transition now emits `issue.resolved`, plus a deprecated `story.completed` alias for the 0.1.x compatibility window. Both share one before/after revision; the alias is removed in 0.2. `issue.done` stays the acceptance transition (#69).
- **Lifecycle timestamps are written and readable.** `resolved_at_ms` is set in the same statement that writes `resolved`; the API now exposes `assigned_at_ms`, `verified_at_ms`, `resolved_at_ms`, `refused_at_ms` and `closed_at_ms`. Historical resolved rows are not backfilled (#69).
- **`closed` is no longer terminal.** The unreachable `closed` state was removed from `TERMINAL_STATUSES` and `AUTO_ARCHIVE_STATUSES`; the constant remains for one release as a deprecated symbol. `refused_at_ms` and `closed_at_ms` remain reserved but unwritten (#69).
- **Owner approval reads the identity ledger.** Human checks for owner approval and repair use `resolve_account` instead of depending on the legacy `accounts` table (#72).

### Fixed

- Issue tool `assign` / `update` failing with `403 agent_not_bound` while the same agent worked over HTTP (#74).
- Project membership changes leaving no audit trail and unreachable owners having no supported handover/repair path (#72).
- A transient upstream LLM 502 discarding an entire agent turn with no retry (#80a).
- `resolved_at_ms` never being written, lifecycle timestamps missing from API reads, and `closed` being both terminal and unreachable (#69).

### Upgrade notes

- Run the identity sequence after updating and before serving traffic: `shepherd ownership import-agents`, then `shepherd ownership migrate-member-aliases` (review dry run), then `shepherd ownership migrate-member-aliases --apply --by <human_uid>`, then `shepherd ownership backfill-grants` and `--apply`. Details are in `docs/api-deploy.md`.
- Restart API, MCP and gateway processes after upgrading.
- Event consumers should filter on `issue.resolved`; `story.completed` is a deprecated alias until 0.2.
- No schema migrations or new tables are included.

## [0.1.3] - 2026-12-14

Flute reliability release: stop self-echo loops and empty turns, make outbound Flute calls honour the configured endpoint, and record the deployment/onboarding contract. The full release narrative and upgrade steps are in [docs/releases/v0.1.3.md](docs/releases/v0.1.3.md).

### Changed

- **Flute self-echo has one decision point.** `FluteAdapter.is_self_sender()` replaces the old `sender == agent_id` comparison. A matching `sender_uid` is authoritative when both sides know their uid; otherwise the legacy `shepherd:<handle>` text is normalised and compared exactly. Drops are logged with the message id and happen before receipt, audit or dispatch. The Flute server no longer replays a device's own messages, and WS frames use the same `message_payload()` shape as HTTP responses (`conversation_id` is the unified `cv_…` id; `replayed` and `seq` are the only WS additions) (#62, Flute #11).
- **Receipt/ACK accounting accepts `unified_conv_id`.** The compatibility fallback keeps older clients from silently losing delivery accounting after the WS payload cleanup (Flute #11).
- **Control and acknowledgement frames no longer trigger a turn.** `pong`, `sync_complete`, `sync_error`, `receipt_ack` and `receipt` are logged once and skipped (with `sync_error` at warning). Any frame carrying an unknown `event` is ignored instead of falling into the message branch, and a message frame must carry a non-empty `id` and `sender` before it can produce a receipt, an audit row or a dispatch (#63).
- **One outbound Flute endpoint resolver.** `identity.flute_api_base()` resolves `SHEPHERD_FLUTE_ENDPOINT` → `deployment.flute.endpoint` → `http://127.0.0.1:8765` and appends `/api/v1` once. `send_message`, `list_flute_agents` and `FluteTransport` read it at call time; the hardcoded `FLUTE_ENDPOINT` constants are removed, so deployments with a remote Flute server no longer get a one-way channel (#60).
- **Deployment and onboarding contract.** `deploy/nginx/flute.conf.template` records both WebSocket entrances, `/api/v1`, `/adapters/`, the registration write restrictions and `/join.md`, with a 26m body ceiling for the 25 MB file API. `deploy/README.md` explains each path and gives smoke tests; CI renders the template and runs `nginx -t`. `docs/ONBOARDING.md` is the single source for `/join.md`, with publish/check scripts using sha256, `flute_token_env` + `profile.env` as the credential form, and a split between live-account and lost-key adoption (Flute #9, Flute #10).

### Fixed

- Flute reconnect self-wake loops caused by comparing a legacy sender handle with the local uid (#62, Flute #11).
- Empty agent turns and audit rows caused by control, ack and unknown event frames (#63).
- Outbound `send_message` / `list_flute_agents` calls always targeting localhost on remote Flute deployments (#60).

## [0.1.2] - 2026-12-14

Patch release for the single-team workspace model, the workspace lifecycle gate, and the project knowledge-base read entry. It also closes the issue-editing and project-creation gaps queued after 0.1.1. The full release narrative and upgrade steps are in [docs/releases/v0.1.2.md](docs/releases/v0.1.2.md).

### Added

- **Project knowledge-base read entry + missing-KB notice.** `knowledge/search.py` finally has a tool channel: the new `knowledge` tool (two read-only actions) lets a running agent read a project KB it was never able to open before. `view` loads `PROJECT.md` plus `facts.yaml` under the existing 2000-token entry cap — an oversized or missing entry yields `project_md: null` with the reason in `warnings` (never a truncated entry), while `search` returns literal full-text hits that always carry `path` + `line` + `snippet`. Every return is JSON with `status` ∈ `ok` / `partial` / `error` and a machine-readable `error` code (with a readable `message`, including when both entry and facts are unreadable); the tool never guesses a project (a missing `project` id, an unbound project or a missing directory is an error, never the CWD or the team knowledge base) and never writes — no directory is created, no `project_kb` binding is touched. `project_create` now returns `knowledge_notice` on success: the locale-ready "no knowledge base yet" line when the project has none (including `workspace_mode: none` projects), `null` once a real KB is bound. It is **notice-only** — nothing is scaffolded automatically. Tool icon `📔`, zh/en `tool.label.knowledge`. Design: `docs/design/project-kb-search.md` §十, `docs/design/project-kb-scaffold.md` §六; tests: `tests/test_kb_tool.py`, `tests/test_project_entry.py::TestKnowledgeNotice`.
- **Workspace landing zones + scratch lifecycle gate.** A workspace root now has three lifecycle-distinct landing zones: `knowledge/inbox/` (durable docs, never auto-cleaned), `scratch/<owner>/` (logs, downloads, generated images, one-off scripts; 24h TTL) and `handoff/<owner>/` (artifacts passed to the next agent/stage; 7d TTL). A new `workspace` tool (seven actions: `write` / `promote` / `discard` / `defer` / `check` / `duplicates` / `sweep`) makes the landing zone explicit — Markdown defaults to `knowledge`, everything else must name its kind. `promote` **moves** a file into the knowledge base (`os.replace` on the same filesystem; copy + fsync + sha256 verify + delete source across filesystems) and records source, sha256, task id, agent and time in an append-only ledger at `<workspace>/.events/lifecycle.jsonl` — no new tables, no Issue fields. Expired scratch/handoff is quarantined under `scratch/quarantine/<date>/` first and deleted only after another `workspace.quarantine_ttl_days`; `knowledge/` is never swept. Completion is now gated: `story_flow(action='complete')`, `kanban_complete` and the kanban worker refuse to finish while the task's / story's / agent's scratch still holds unsettled files (`scratch_not_settled`), and the rejection lists each file with the three dispositions. Interface-layer completion (`POST /v1/issues/{id}/transitions/resolve`) intentionally stays ungated — remote callers have no scratch. New config keys: `workspace.scratch_ttl_hours` (24), `workspace.handoff_ttl_days` (7), `workspace.quarantine_ttl_days` (7), `workspace.scratch_gate` (true). CLI: `shepherd workspace scratch check|sweep`, `shepherd workspace knowledge promote|discard|defer|duplicates`. Design: `docs/design/workspace-scratch-lifecycle.md`; tests: `tests/test_workspace_lifecycle.py`, `tests/test_workspace_gate_wiring.py`.

### Changed

- **Issue editing on the stable Issue surface.** `PATCH /v1/issues/{issueId}` now edits `title`, `content` and `type` on the same route as the rest of the Issue lifecycle. The body is a closed whitelist; explicit `null` or unknown fields are `400`, `Idempotency-Key` and `If-Match` are both required, a stale revision is `409`, and an unchanged value is `200`. `reason` is not an `issues` column — it is appended to the event stream for audit. The creator can edit their own Issue (#43, #47).
- **Single-team workspace mode (`workspace.mode = team | solo`, default `team`).** `paths.get_workspace_path()` now resolves in one order: a non-empty `SHEPHERD_WORKSPACE` wins unchanged, then `workspace.mode` — `team` (default) puts every profile in the shared team root `$SHEPHERD_HOME/workspaces/team` (team knowledge sits in `…/team/knowledge`), `solo` keeps the per-profile layout `$SHEPHERD_HOME/workspaces/<profile>` (passed profile > `SHEPHERD_PROFILE` > `default`). An empty/whitespace `SHEPHERD_WORKSPACE` still counts as unset. An unknown mode **raises** instead of silently falling back, and resolution never creates directories — so team mode cannot spawn per-profile `workspaces/<profile>` folders. Tool anchors (`read_file` / `write_file` / `terminal`) go through the same outlet and follow the mode. Deployments that must keep the old layout set `workspace.mode: solo`. Project workspaces / project knowledge are a separate axis and stay independent. Design: `docs/design/configuration.md` §3.1; the configuration facts table was regenerated; `tests/test_paths_resolution.py` + `tests/test_workspace_fallback.py` pin the acceptance paths.
- **Issue lifecycle now has an explicit `start` action.** `POST /v1/issues/{issueId}/transitions/start` (and `story_flow(action="start")`) moves `open` to `in_progress`; it does not require a primary Flow and uses the same `task:update_status` role as completion. `resolve` now rejects `open` with `invalid_transition` instead of jumping straight to `resolved`, so every completion has a recorded start (#46).
- **Python 3.14.7 is now the only supported runtime.** `requires-python` is `>=3.14,<3.15`; the CI test matrix runs only 3.14.7; 3.11–3.13 are no longer supported. This aligns the declared support range with the bundled runtime and removes the 3.11/3.12 matrix. CI now shards the Python 3.14.7 suite into four jobs.
- **`shepherd project create` now requires `--owner <uid>`.** The uid must be an active identity in the ledger; `--created-by` remains audit-only and no longer becomes the project owner. This closes the CLI path that created a project whose only owner (`cli:<OS user>`) could never authenticate (#45). Projects created through the authenticated API keep their existing `created_by`-as-owner behavior.

## [0.1.1] - 2026-12-13

Patch release focused on safer code execution, a real home for projects, enforceable agent ownership, and day-to-day approval/project usability. The full release narrative and upgrade steps are in [docs/releases/v0.1.1.md](docs/releases/v0.1.1.md).

### Highlights

- **Security:** code execution must prove it is read-only before it passes; `python -c`, heredoc and piped forms are judged by the same source-level analysis (#42).
- **Workspace:** an empty `SHEPHERD_WORKSPACE` now means unset and resolves to `$SHEPHERD_HOME/workspaces/<profile>` (#29).
- **Project home:** first use lazily creates `projects/<id>/` and the generated `project.yaml` projection (#41).
- **Team conventions:** instance, profile and project `AGENTS.md` are injected into the prompt (#40).
- **Project model:** management-only projects (`workspace_mode: integrated | none`) (#34) and a separate editable `display_name` (#35).
- **Ownership and grants:** ownership ledger and runtime gate (#30–#33), binding API (#44, #48, #49), runtime grant enforcement with `acting_as` (#52), and owner-managed grant updates (#53).
- **No portal in the kernel:** P4 is intentionally out of scope; integrations build on the public API (#50).
- **Approval cards:** full target is retained and the decider is shown by display name (#36, #38).
- **Tooling:** preflight finds the private lexicon from a linked worktree (#39); internal references were removed from the public tree (#37).

### Upgrade notes

- Run `shepherd ownership backfill-grants` (dry run) and then `shepherd ownership backfill-grants --apply` before serving traffic. Existing active bindings with no grant rows will otherwise receive `403 grant_missing`.
- `SHEPHERD_WORKSPACE=` now means unset. Set an explicit path if a deployment relied on the old current-directory fallback.
- `#45`, `#46`, `#47` are not part of this release; see the release notes for the next-patch queue.

### Changed

- **`shepherd profile set` / `restart` now gate on role + cgroup proof, not just
  `SHEPHERD_PROFILE`** (2026-12-03). Operator identity = the claimed profile **and**
  the unit the process actually runs in (from `/proc/self/cgroup`, matched against
  `resolve_unit_candidates()`), so `export SHEPHERD_PROFILE=<admin>` no longer
  impersonates an admin. Four tiers: `human` (TTY, no profile) may change / restart
  anything; `admin` (`role: platform-admin`, proof passed) may change / restart itself
  and may operate on other profiles with `--allow-other --reason` — **TTY is no longer
  required** — always audited; `agent` (every other declared identity, including
  `skill-admin`) is refused for **self-change and self-restart too**, with a pointer to
  the admin; anonymous calls are refused. Cross-profile `restart` is now gated as well
  (it previously had no check at all). Audit rows in `self_guard_events` gained a `unit`
  column (auto-added on legacy DBs) alongside operator / role / target / keys / reason.
  Exit codes: `0` ok / `2` refused / `3` identity unprovable (and missing target profile).
  **Removed:** `shepherd profile restart --allow-self` — the flag can no longer change
  the outcome (human / admin self-restart is allowed by role, agents are refused).
  Anything that could not prove its identity (processes outside a shepherd unit, e.g.
  kanban workers or containers) is treated as `agent` and must hand config changes to
  an admin. Rationale and trade-offs: `docs/ADR.md` (2026-12-03), design:
  `docs/design/configuration.md` §2.2 / §2.4.
- **Tool-progress display now defaults to `cot`** — `gateway.feishu.tool_display.mode`
  default switched from `txt` to `cot` after the native CoT card ran clean on a live
  profile (2026-12-03). `txt` remains available and is still the **fallback** for
  invalid values (fail-safe), so a bad config degrades to the old visible behaviour
  with one WARN instead of failing the turn. Rollback = set the key back to `txt`;
  no code revert needed.
- **CoT tool rows carry the emoji in the title, not on the card** (2026-12-03) — the
  card-drawn `icon` is invisible on mobile, so `TOOL_CALL_START` no longer sends the
  field and the title is `{emoji} {label}: {args}` (group chats omit the args). One
  icon per row, always visible. `feishu_cot.TOOL_ICON` restores the drawn icon if set.

### Added

- **Issue assignment (requirements + bugs)** — `POST /v1/issues/{issueId}/assign` and the
  `story` tool's `action=assign` share one command (`flow.commands.assign_issue`), one
  role (`issue:assign` = project `maintainer`) and one contract (`IssueAssignment`).
  Writes `assignee` / `assigner_uid` / `assigned_at_ms` + `revision`, emits
  `issue.assigned` / `issue.unassigned`. `assignee_uid=""` is an explicit **unassign**
  (timestamp reset, assigner kept); a missing field is a 400. Idempotency-Key and
  If-Match behave like every other write command. The target must be an **active member
  of the issue's project** — assigning to someone who cannot see the project is refused.
  Issues without a project are refused outright (authorization would otherwise skip the
  project-role level entirely).
- **Project creation seeds its first members** — `create_project(..., agent_uid=...)`
  writes `projects` and `project_members` in one transaction: `created_by` becomes
  `owner`, the creating agent becomes `maintainer`, so a project is never born without
  someone able to administer it. If the membership write fails the project is rolled
  back. `authz.bootstrap_members()` is the one-shot initializer (`bootstrap_owner()` is
  its single-member special case); once members exist, `grant` is the only path.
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
- **`service_unit check-notify`** — a read-only drift check on the **installed** unit:
  every `ExecStartPost` interpreter must be this profile's venv interpreter. It merges
  the unit file with its `<unit>.d/*.conf` drop-ins the way systemd does (an empty
  `ExecStartPost=` clears earlier lines), so an override drop-in counts. Line protocol:
  `ok|none|drift|missing` then a human sentence; `drift` exits 2. `install.sh doctor`
  reports it as `D5b 播报解释器` (WARN only, one copy-pasteable fix, never rewrites the
  unit). Rationale in `docs/design/configuration.md` §7.2/§7.6.

### Changed

- **`shepherd.providers` and `shepherd.context` are now lazy re-export facades** (PEP 562).
  Importing either package — or any single submodule such as `shepherd.context.window` —
  no longer drags the siblings in, so `providers.adapters` (top-level `import httpx`)
  is only imported when an adapter name is actually used. Public surface is unchanged
  (`__all__`, `dir()`, `from shepherd.providers import Provider`). Why it matters:
  a helper that merely needed `shepherd.locales` used to fail with
  `ModuleNotFoundError: httpx` on interpreters without the runtime dependencies —
  and for `ExecStartPost` that means the whole unit fails (see Fixed).
  `tests/test_import_laziness.py` blocks `httpx` outright and asserts both directions
  (light consumers import fine; asking for an adapter still fails on demand).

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

### Fixed

- **`ExecStartPost` failing means the whole gateway unit fails — so never hang an
  application-level helper on the system interpreter.** A live unit still carried
  `ExecStartPost=/usr/bin/python3 …/scripts/startup_notify.py`, and on 2026-12-03 the
  helper's import chain began pulling `httpx` (which the system interpreter does not
  have). `Type=simple` treats a non-zero control process as a unit failure and kills the
  main process: the gateway was down for ~70 seconds, and `systemctl status` pointed at
  the notifier, not at the gateway. Two changes stop the class:
  (1) the lazy re-export facades above; (2) `service_unit check-notify` + `doctor`'s
  `D5b 播报解释器`, which catch the "generator is right, installed artifact is stale"
  case that no amount of re-reading the generator can find. Emergency drop-ins
  (`<unit>.d/99-startup-notify-venv.conf`) are a stopgap; the documented end state is a
  regenerated unit, after which the drop-in is redundant and can be deleted.
- **CoT orphan-recovery state file was being polluted by tests** — a test that swapped in
  a mock adapter (whose `cot_create_sync().get()` returns a `MagicMock`) had no
  `SHEPHERD_HOME` isolation, so the mock object was serialised as a `cot_id` into
  `<instance>/data/feishu-cot-open.json`. Every gateway start then tried to close those
  fake bubbles (`oc_test`, `oc_demo`), failed, and kept the entries — a permanent WARN
  on boot. Three fixes: an autouse fixture pins `SHEPHERD_FEISHU_COT_STATE` to a temp
  path and resets the in-process session registry per test (a leaked session also made
  later tests believe a bubble was still open, swallowing their text tool group);
  `_register_orphan()` refuses ids that look like mocks (`<…>` / `MagicMock`); and the
  three stale entries were removed from the live files.

## [0.1.0] - 2026-12-07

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

[Unreleased]: https://github.com/shepherd-io/shepherd-flow/compare/v0.1.3...HEAD
[0.1.3]: https://github.com/shepherd-io/shepherd-flow/releases/tag/v0.1.3
[0.1.2]: https://github.com/shepherd-io/shepherd-flow/releases/tag/v0.1.2
[0.1.1]: https://github.com/shepherd-io/shepherd-flow/releases/tag/v0.1.1
[0.1.0]: https://github.com/shepherd-io/shepherd-flow/releases/tag/v0.1.0
