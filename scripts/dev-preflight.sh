#!/usr/bin/env bash
# dev-preflight.sh — one gate for agent and human contributors.
#
# The rules live in CONTRIBUTING.md ("Commit messages" + "Preflight") and
# AGENTS.md. This script is the single executable form of those rules so that
# every agent vendor (Hermes hooks, Codex wrappers, CI) calls the same thing.
#
# Modes:
#   start           check the checkout is ready to contribute (read order, gate scripts)
#   commit          scan the staged diff (redline --staged) + an optional message file
#   push            scan the unpushed range (redline) + every unpushed commit message
#   ci              same checks as push, for CI (BASE..HEAD)
#   check-message   validate one commit message file
#
# Exit codes: 0 = pass, 1 = rule violation, 2 = usage / environment error /
# empty scan (an empty scan is NOT a pass).
#
# Usage:
#   bash scripts/dev-preflight.sh start
#   bash scripts/dev-preflight.sh commit [--message FILE]
#   bash scripts/dev-preflight.sh push  [--base origin/main]
#   bash scripts/dev-preflight.sh ci    --base origin/main
#   bash scripts/dev-preflight.sh check-message --message FILE
#   --root DIR   run against another checkout (default: .)
#
# Private redline lexicon: same as prepush-redline-check.sh —
#   REDLINE_PRIVATE_PATTERNS=/path/to/redline-private.patterns
# It never lives in this repository; public CI runs the generic layer only.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REDLINE="$SCRIPT_DIR/prepush-redline-check.sh"

ROOT="."
BASE="origin/main"
MSG_FILE=""
MODE=""
FAILED=0

usage() {
  sed -n '2,32p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

die() {
  echo "[preflight] ERROR: $*" >&2
  exit 2
}

fail() {
  echo "[preflight] RED: $*" >&2
  FAILED=1
}

note() {
  echo "[preflight] $*"
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    start|commit|push|ci|check-message)
      [ -z "$MODE" ] || die "only one mode at a time"
      MODE="$1"
      shift
      ;;
    --root)
      [ "$#" -ge 2 ] || die "--root needs a value"
      ROOT="$2"
      shift 2
      ;;
    --base)
      [ "$#" -ge 2 ] || die "--base needs a value"
      BASE="$2"
      shift 2
      ;;
    --message)
      [ "$#" -ge 2 ] || die "--message needs a value"
      MSG_FILE="$2"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "unknown argument: $1"
      ;;
  esac
done

[ -n "$MODE" ] || die "missing mode (start|commit|push|ci|check-message)"
[ -f "$REDLINE" ] || die "redline script not found: $REDLINE"
[ -d "$ROOT" ] || die "root not found: $ROOT"
ROOT="$(cd "$ROOT" && git rev-parse --show-toplevel 2>/dev/null)" || die "not a git checkout: $ROOT"
cd "$ROOT" || die "cannot cd to $ROOT"

# ── commit message rules ────────────────────────────────────────────────────
# Public record only:
#   - Conventional Commits subject;
#   - no internal identifiers (task/card/story ids);
#   - a new capability (feat) must point at a public GitHub issue.
# Generated merge/revert commits are exempt: we did not author their subject.

check_message_file() {
  local file="$1" label="${2:-$1}" subject type bad
  [ -f "$file" ] || { fail "$label: message file not found"; return; }
  subject="$(head -n 1 "$file" | tr -d '\r')"

  if [ -z "$subject" ]; then
    fail "$label: empty subject"
    return
  fi

  case "$subject" in
    Merge\ *|Revert\ \"*)
      return
      ;;
  esac

  if [ "${#subject}" -gt 100 ]; then
    fail "$label: subject is ${#subject} chars (max 100)"
  fi

  if ! printf '%s' "$subject" | grep -Eq \
    '^(feat|fix|refactor|docs|chore|ci|perf|test|style|build|revert)(\([a-z0-9][a-z0-9._/-]*\))?!?: .+'; then
    fail "$label: subject must be Conventional Commits, e.g. 'fix(gateway): drop duplicate rows'"
    return
  fi

  type="$(printf '%s' "$subject" | sed -E 's/^([a-z]+).*/\1/')"
  if [ "$type" = "feat" ] && ! grep -Eq '(^|[^A-Za-z])(Closes|Fixes|Refs) #[0-9]+' "$file"; then
    fail "$label: 'feat' needs a public issue reference ('Refs #N' / 'Closes #N')"
  fi

  bad="$(grep -nE '(^|[^a-z0-9_])(t_[a-z0-9]{6,}|card_[a-z0-9]{4,}|story_[a-z0-9]{4,}|task_[a-z0-9]{6,})([^a-z0-9_]|$)' "$file" || true)"
  if [ -n "$bad" ]; then
    fail "$label: internal identifier found — use a public GitHub issue number instead:"
    printf '%s\n' "$bad" >&2
  fi

  # Body wrap: CONTRIBUTING asks for 72 columns. Long URLs / single tokens are
  # exempt; everything else with spaces must fit.
  local lineno=0 line
  while IFS= read -r line; do
    lineno=$((lineno + 1))
    [ "$lineno" -eq 1 ] && continue
    [ -z "$line" ] && continue
    case "$line" in \#*) continue ;; esac
    [ "${#line}" -le 72 ] && continue
    case "$line" in http://*|https://*) continue ;; esac
    case "$line" in
      *" "*) fail "$label: body line $lineno is ${#line} chars (max 72)" ;;
    esac
  done <"$file"
}

# ── modes ───────────────────────────────────────────────────────────────────

run_redline() {
  local rc
  bash "$REDLINE" "$@"
  rc=$?
  case "$rc" in
    0) ;;
    1) FAILED=1 ;;
    *) exit "$rc" ;;
  esac
}

# Linked worktrees share objects but not gitignored files: the private lexicon
# stays in the main checkout. Find it there instead of silently dropping to the
# generic layer. Public clones have no lexicon and keep the generic behaviour.
resolve_private_patterns() {
  [ -n "${REDLINE_PRIVATE_PATTERNS:-}" ] && return 0
  [ -f "$SCRIPT_DIR/redline-private.patterns" ] && return 0
  local common main_root candidate
  common="$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || return 0
  [ -n "$common" ] || return 0
  main_root="$(dirname "$common")"
  candidate="$main_root/scripts/redline-private.patterns"
  if [ -f "$candidate" ]; then
    export REDLINE_PRIVATE_PATTERNS="$candidate"
    note "private redline layer: inherited from $candidate"
  fi
}

mode_start() {
  local f priv
  for f in AGENTS.md CONTRIBUTING.md docs/README.md; do
    [ -f "$f" ] || fail "missing $f — this is not a Shepherd contribution checkout"
  done
  [ -f "$REDLINE" ] || fail "missing scripts/prepush-redline-check.sh"

  note "read order: AGENTS.md → CONTRIBUTING.md → docs/README.md"
  note "repo: $ROOT"

  priv="${REDLINE_PRIVATE_PATTERNS:-$SCRIPT_DIR/redline-private.patterns}"
  if [ -f "$priv" ]; then
    note "private redline layer: configured"
  else
    note "private redline layer: not configured (generic layer only)"
  fi
}

mode_commit() {
  run_redline --staged "$ROOT"
  if [ -n "$MSG_FILE" ]; then
    check_message_file "$MSG_FILE"
  else
    note "no --message file given; commit-message rules are checked at push/CI"
  fi
}

mode_range() {
  local commits c tmp subject
  git rev-parse --verify "$BASE" >/dev/null 2>&1 || die "base ref not found: $BASE"

  run_redline "$ROOT" "$BASE"

  commits="$(git rev-list "$BASE..HEAD" 2>/dev/null)" || die "cannot list $BASE..HEAD"
  if [ -z "$commits" ]; then
    die "no commits in $BASE..HEAD — nothing to check (empty scan is not a pass)"
  fi

  tmp="$(mktemp)" || die "mktemp failed"
  # shellcheck disable=SC2064
  trap "rm -f '$tmp'" EXIT

  for c in $commits; do
    git log -1 --format=%B "$c" >"$tmp" || die "cannot read commit $c"
    subject="$(head -n 1 "$tmp" | tr -d '\r')"
    case "$subject" in
      Merge\ *) continue ;;
    esac
    check_message_file "$tmp" "$(printf '%s' "$c" | cut -c1-12)"
  done
}

resolve_private_patterns

case "$MODE" in
  start) mode_start ;;
  commit) mode_commit ;;
  push|ci) mode_range ;;
  check-message)
    [ -n "$MSG_FILE" ] || die "check-message needs --message FILE"
    check_message_file "$MSG_FILE"
    ;;
esac

if [ "$FAILED" -ne 0 ]; then
  echo "[preflight] FAILED — fix the items above before commit/push." >&2
  exit 1
fi

echo "[preflight] OK"
