---
name: agent-migration-to-shepherd
description: >
  Standard operating procedure for migrating an existing sub-agent (built on
  Hermes or another agent framework) into the Shepherd agent framework as a
  full migration — old-system gateway shut down afterwards, not dual-running.
  Covers asset inventory (SOUL/persona, memory, skills, cron), Shepherd profile
  creation, Feishu/Lark app reuse switching, kanban dispatcher handover,
  infrastructure cron takeover, per-agent systemd cutover with user
  verification, and watchdog/monitoring updates. Load this skill whenever an
  agent needs to move into the Shepherd ecosystem, or when reviewing a past
  migration.
shepherd_category: capability
capability_contract: {}
---

# Agent Migration to Shepherd

> This skill distills the lessons from a real full-migration exercise of three
> production agents (an orchestrator/manager, a game designer, a content
> creator) from a Hermes-based setup into Shepherd.
> "Full migration" = new system runs, old-system gateway is disabled and never
> restarted. For a dual-run / shadow pilot, skip the systemd cutover section.

---

## 1. Decide the Migration Type First

- **Full migration (real)**: new system runs + old gateway shut down
  (`disable --now` to survive `Restart=always`). This document's main scenario.
- **Dual-run / shadow pilot**: old and new coexist for a window. Only create the
  profile and migrate assets — do NOT touch systemd.

> ⚠️ If reusing the same messaging app (e.g. Feishu/Lark long-connection app):
> old and new gateways must NEVER connect simultaneously (they kick each other).
> Shadow pilots require a different app; app reuse only allows a
> "stop old → start new" cutover window.

---

## 2. Asset Inventory (Mandatory Before Touching Anything)

Go item by item for each agent:

1. **Persona/identity**: SOUL.md or equivalent persona file — usually at the
   profile root or the framework home root.
2. **Memory**: MEMORY.md / USER.md — the orchestrator's memory is often the
   highest-value asset (team operations knowledge). Preserve every section.
3. **Memory store**: vector/embedding DB (optional — evaluate migration format).
4. **Skills**: custom skills vs platform-integration skills. Platform skills
   usually map to Shepherd's equivalent guides/tools rather than being copied.
5. **Working docs**: loose `.md` files at the profile root (research, diaries,
   analysis) → archive into a knowledge base (e.g. Obsidian vault) instead.
6. **Cron**: jobs.json + scripts. Watch for absolute-path dependencies inside
   scripts that break after HOME changes — rewrite to absolute paths.
7. **Credentials**: .env entries (APP_ID/SECRET, channel tokens).
8. **Config**: key settings (disabled toolsets, busy mode, gateway timeout,
   context compression parameters).

> 📌 Memory dirs may look empty (only `.lock` files present) — the persona may
> live entirely in SOUL.md. Confirm before assuming there is nothing to migrate.

---

## 3. Preparation (Two Parallel Workstreams)

### Prep-1: Create Shepherd Profile + Migrate Assets

Model the structure on an existing Shepherd profile:

```
<shepherd-home>/profiles/<pinyin-name>/
├── profile.yaml      # agent / capabilities / context / deployment
├── profile.env       # APP_ID/SECRET + channel credentials
├── soul.md           # migrated persona content
├── skills/           # custom skills
└── home/
```

**profile.yaml essentials**:
- `capabilities.toolsets`: orchestrators get file/terminal/web/messaging/kanban
  full set; restricted roles disable browser/code_execution/cronjob (mirror the
  source framework's disabled toolsets).
- `context.compression`: threshold ~0.5 / target_ratio ~0.2 / protect_last_n —
  reuse battle-tested compression parameters.
- `deployment.feishu.app_id_env / app_secret_env`: point at profile.env names.
- `deployment.platforms`: feishu + flute (or whatever channels are in use).

**Asset migration actions**:
- Persona/memory content → soul.md / memory DB entries (curator format).
- Custom skills → skills/ (or L2 shared skill dir).
- Working docs → knowledge-base archive location.
- Backup ALL source assets first (md5-verified) to a dated backup dir.

**⚠️ Red line: do NOT start the new gateway during prep** (app reuse kicks the
live one). Configuration and assets only.

### Prep-2: Infrastructure Handover (Required Before Shutting Down the Old Host)

If the old host is an orchestrator/manager, it typically holds team infra:

1. **kanban dispatcher handover**:
   - Successor profile sets `dispatch_in_gateway: true` in config.
   - Do NOT restart it yet — that would dual-run with the live dispatcher
     (DB CAS prevents double-spawn, but avoid the architecture smell).
   - Activation timing = inside the cutover task: restart successor gateway
     FIRST, then stop the old host.
2. **Cron takeover**:
   - Copy/register all jobs into the successor profile's cron.
   - Test each one (script-only jobs run directly; agent jobs confirm
     registration).
   - Pause ALL same-name jobs on the old host (prevent dual-run).
   - Judge obsolete jobs (script deleted / architecture replaced by a service)
     → disable with a stated reason.
3. **Watchdog / monitoring update**: SUB_AGENTS entries pointing at the old host
   → new Shepherd profile (engine=shepherd).

---

## 4. Cutover (One Agent at a Time, Verify Before Next)

**Principle: simple → complex, and each agent requires a real user message test
on the messaging platform before moving on.**

```
Step 1 simplest role (e.g. designer/creator) → verify
  → Step 2 next simplest → verify
  → Step 3 orchestrator/manager LAST
```

**Standard actions per agent**:
1. `systemctl --user start shepherd-<name>-gateway.service` (copy the template
   of an existing shepherd gateway: SHEPHERD_PROFILE + dual EnvironmentFile +
   startup_notify + restart backoff).
2. Stop old service: `systemctl --user disable --now <old>-gateway.service`
   (MUST be `disable --now` — `Restart=always` will pull it right back).
3. Verify: journal has no errors, messaging WS connected, auxiliary channel
   stream established, app held by exactly one gateway.
4. Update watchdog SUB_AGENTS (old name → new name, engine=shepherd).
5. **Ask the user to send a real message to the agent's original chat and
   confirm the reply** — only then move to the next agent.

**Orchestrator (cut over last) extra steps**:
- Restart successor gateway → confirm log line `kanban dispatcher: embedded in
  gateway`.
- Start new → stop old → user verifies message reply AND create a test kanban
  task to confirm dispatch still works.

> 🕳️ Pitfall: after stopping the old service, systemd may show `failed`
> (SIGTERM exit-code=1). That is a NORMAL leftover — as long as
> `is-enabled=disabled` and no process remains, it will not come back.

---

## 5. Wrap-up Checklist

- [ ] New gateways all active + user-confirmed message reachability.
- [ ] Old gateways all disabled + no leftover processes.
- [ ] Dispatcher held by successor (log confirmed).
- [ ] Watchdog SUB_AGENTS point at new profiles (else false alerts).
- [ ] Cron fully reconciled (migrated vs disabled list).
- [ ] Backup directory complete (md5).
- [ ] Team directory / naming registry updated with new identities.

---

## 6. Lessons from the Field

- **Cutover order**: simplest role → next → orchestrator last; user-verify each
  before the next.
- **Pitfall — false downtime alerts during migration**: a watchdog that judged
  liveness by "no message activity in 30 min" false-flagged an idle agent
  (missed the threshold by 2 seconds). Fix: use the gateway state file's WS
  connection state as the primary signal (connected = healthy, silent), plus a
  12h zombie fallback (connected but zero activity for very long → likely
  broken routing, escalate for manual check).
- **Pitfall — obsolete cron**: a 2-min polling bridge job was obsolete (script
  deleted + replaced by a persistent service). Evaluate each job for
  obsolescence during migration rather than blindly migrating.
- **Success — app reuse cutover**: "stop old → start new" window produced zero
  message loss across all agents.
- **Success — dispatcher handover**: "successor restart first → then stop old
  host" produced zero dispatch interruption.

---

## 7. Risk Checklist

- 🔴 Memory loss (MEMORY.md is the highest-value asset — back up before
  touching).
- 🔴 Cron/dispatcher gap (successor must be confirmed BEFORE old host shuts
  down).
- 🔴 App kick / message loss (minimize cutover window).
- 🟡 Platform-skill capability gaps (verify equivalents first).
- 🟡 Low-traffic agent false downtime alerts (WS-state-based watchdog signal).
