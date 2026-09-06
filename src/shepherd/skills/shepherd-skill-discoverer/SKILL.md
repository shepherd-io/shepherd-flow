---
name: shepherd-skill-discoverer
description: >
  Meta-skill for discovering skills from the external ecosystem
  (ClawHub, Anthropics skills repo, Cursor/Copilot community,
  other Shepherd agents) and importing or adapting them into
  the Shepherd skill library. Use when the agent needs a new
  capability that may already exist externally — scan first,
  create only if nothing suitable is found. Covers source
  scanning, format detection, review criteria, adapter rules,
  duplication detection, and the import workflow.
metadata:
  shepherd_category: meta
---

# Shepherd Skill Discoverer

## What This Skill Does

Discovers existing skills from the external agentskills.io ecosystem
and imports them into Shepherd's three-layer skill architecture,
avoiding redundant creation.

## When to Use

- User asks "find me a skill for X" or "check ClawHub for Y"
- An agent identifies a capability gap and wants to check external sources first
- Periodic scan of ClawHub for new skills that may be useful
- User provides a URL to an external skill and wants it reviewed

## Discovery Sources

- **ClawHub**: Web search / direct URL, agentskills.io format
- **Anthropic skills**: github.com/anthropics/skills, agentskills.io format
- **Cursor community**: .cursor/skills/, agentskills.io format
- **Other Shepherd agents**: ~/.shepherd/profiles/*/skills/, agentskills.io format
- **User-provided**: URL or local path, any format

## Workflow

### Step 1: Scan

For ClawHub and GitHub sources, use `web_search` to find candidate skills.
For local Shepherd profiles, scan the filesystem.

Search with keywords matching the target domain (e.g., "clawhub deployment skill",
"agentskills.io docker skill").

### Step 2: Retrieve

For each candidate, use `web_extract` to read the SKILL.md content.
For local sources, use `read_file`.

### Step 3: Format Check

Determine the format quality:

- **Standard agentskills.io**: Has frontmatter with `name` + `description`, directory structure → ready for review
- **Partial**: Has frontmatter but missing fields (no description, bad naming) → adaptable
- **Legacy**: Old format with `triggers`, `type`, `version` → needs conversion
- **None**: No frontmatter, raw markdown → needs generation

### Step 4: Review

Check each candidate against these criteria:

**Name Validation**:
- Lowercase, hyphens only, 1-64 chars
- Must match directory name (for directory-structured skills)
- Pattern: `^[a-z0-9][a-z0-9-]*[a-z0-9]$`

**Three-Layer Conflict Check**:
- Same name already in L1 (engine)? → reject, cannot override
- Same name in L2 or L3? → flag as conflict

**Description Quality**:
- Is the description specific enough for LLM to activate correctly?
- Does it include domain keywords and trigger scenarios?
- If too vague (e.g., "helps with code"), mark for enhancement

**Duplication Detection**:
- Compare with all existing skills by semantic similarity
- If similarity > 0.8 with an existing skill → flag as duplicate
- If similarity 0.5-0.8 → note as "may overlap" for human review

### Step 5: Adapt (if needed)

Fix common issues before import:

- **Uppercase/underscore name**: Convert `My_Skill` → `my-skill`
- **Flat file (no directory)**: Create `name/` directory, move SKILL.md in
- **Missing frontmatter**: LLM-generate `name` + `description` from body content
- **Weak description**: LLM-enhance with domain keywords and trigger scenarios
- **Has triggers field**: Drop `triggers`, merge keywords into `description`
- **Chinese name**: Transliterate to pinyin or translate to English

### Step 6: Recommend Target Layer

- **L1 (engine built-in)**: Only for framework-core capabilities. Rare — requires explicit approval.
- **L2 (shared instance)**: For skills useful to multiple agents. Default recommendation for general-purpose skills.
- **L3 (agent-specific)**: For skills relevant to a single agent's domain.

### Step 7: Present to User

Format the review result:

    ## Skill Discovery Report
    
    ### Candidate: <skill-name>
    - **Source**: <url>
    - **Format**: standard | adapted
    - **Review**:
      - Naming: ✅ / ❌ <issue>
      - Conflict: ✅ none / ❌ conflicts with <existing>
      - Description: ✅ clear / ⚠️ needs enhancement
      - Duplication: ✅ unique / ⚠️ similar to <existing>
    - **Recommended action**: import / adapt / reject
    - **Target layer**: L2 shared / L3 profile
    
    ### Changes needed (if adapt):
    - <change 1>
    - <change 2>
    
    Proceed with import?

### Step 8: Import

After user approval:

1. Create the skill directory under the target layer
2. Write the (adapted) SKILL.md
3. Add `metadata.source` and `metadata.source_type` to frontmatter
4. Record in the skill discoveries log
5. Trigger SkillLoader.discover() to reload

## Metadata Annotation

Every imported skill must carry source metadata:

    # Direct import (no changes)
    metadata:
      source: "clawhub.io/skills/code-review"
      source_type: imported
    
    # Adapted import (modified)
    metadata:
      source: "https://github.com/anthropics/skills"
      source_type: adapted
      adapt_notes: "Renamed from Code_Review, enhanced description"

## Duplication Detection

When comparing a candidate against existing skills:

1. **Exact name match** → immediate duplicate, reject
2. **Semantic similarity**: ask LLM to rate similarity (0-1) between candidate description and each existing skill's description
3. Thresholds:
   - > 0.8 → duplicate, reject
   - 0.5-0.8 → flag "may overlap", let user decide
   - < 0.5 → unique, proceed

## Prohibited

- Never import without user review and approval
- Never override L1 engine skills
- Never import without adding `metadata.source` annotation
- Never skip the duplication check
- Never import skills with broken or misleading descriptions
