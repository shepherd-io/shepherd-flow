---
name: shepherd-skill-creator
description: >
  Meta-skill teaching Shepherd agents how to create new skills from
  execution traces. Covers when to create a skill (repeated patterns,
  accumulated pitfalls, user corrections, cross-agent reuse), the
  agentskills.io format specification, and the creation workflow.
  Use when the agent identifies a repeatable pattern worth capturing.
metadata:
  shepherd_category: meta
---

# Shepherd Skill Creator

## What Is a Skill

A skill is a folder containing a `SKILL.md` file that follows the
[agentskills.io](https://agentskills.io) standard. It packages
specialized knowledge and repeatable workflows for agents.

A skill is **knowledge and methodology**, not executable code.

## When to Create a Skill

- **Repeated patterns**: same tool combination used 3+ times with similar context
- **Accumulated pitfalls**: repeatedly encountering the same errors and fixes in a domain
- **User corrections**: user has corrected the agent multiple times in a domain
- **Cross-agent reuse**: multiple agents need the same domain knowledge

## Format (agentskills.io Standard)

```markdown
---
name: skill-name
description: >
  What the skill does and when to use it. Include keywords for
  agent matching. Max 1024 characters.
compatibility: Optional. Required environment (e.g., "Requires lark-cli >= 1.0.60")
metadata:
  key: value
---

# Skill Title

## Instructions

Step-by-step guidance for the agent.
```

Rules:
- `name` must match the parent directory name
- `name` must be lowercase, hyphens only, 1-64 chars
- `description` is how the LLM decides to activate this skill — be specific

## Creation Workflow

1. **Observe**: review 5-10 recent execution traces, identify repeatable patterns
2. **Abstract**: distill into "rules/methods + conditions + pitfalls"
3. **Write**: create the folder and `SKILL.md` following the format above
4. **Place**: 
   - Profile-specific → `~/.shepherd/profiles/<name>/skills/<skill-name>/`
   - Shareable across profiles → raise to shared layer
5. **Validate**: observe the next similar scenario for correct activation

## Prohibited

- Never create redundant skills: if an existing skill covers it, don't duplicate
- Never create overly specific skills: if usable in exactly one scenario, not worth it
- Never embed executable code in skills: skills are documentation, not scripts
- Never use uppercase or underscores in skill names: `my-skill` not `My_Skill`
