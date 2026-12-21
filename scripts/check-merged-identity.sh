#!/usr/bin/env bash
# Audit commit identities on an already-merged range.
#
# Why this exists: the pre-push redline check sees commits before they reach
# GitHub. A GitHub-side squash merge then rewrites the committer to
# `GitHub <noreply@github.com>` while keeping the PR author. That is a platform
# identity, not a person, and a pre-push check cannot see it.
#
# This audit rejects any unknown committer, but accepts two platform forms:
#   author == committer                         (a human-created commit)
#   committer == GitHub <noreply@github.com>     AND the subject is either
#                                                 - a squash/rebase title ending
#                                                   with (#N), or
#                                                 - a merge-commit title starting
#                                                   with "Merge pull request #N from ..."
#
# Anything else is a real identity mismatch and must be fixed before the next
# release.
#
# Usage:
#   bash scripts/check-merged-identity.sh BASE..HEAD
#   bash scripts/check-merged-identity.sh --selftest
#
# Exit codes: 0 = pass, 1 = identity violation, 2 = usage error / empty range.

set -uo pipefail

PLATFORM_RE='^GitHub <noreply@github\.com>$'
PR_SUBJECT_RE='\(#[0-9]+\)$'
MERGE_SUBJECT_RE='^Merge pull request #[0-9]+ from [^[:space:]]+$'
SELFTEST_TMPD=''

usage() {
  sed -n '2,28p' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

selftest() {
  local tmpd rc script
  SELFTEST_TMPD=$(mktemp -d)
  tmpd=$SELFTEST_TMPD
  trap 'rm -rf "$SELFTEST_TMPD"' EXIT
  script=$(readlink -f "${BASH_SOURCE[0]}")
  git -C "$tmpd" init -q
  git -C "$tmpd" config user.name Tester
  git -C "$tmpd" config user.email tester@example.com
  printf 'one\n' > "$tmpd/f"
  git -C "$tmpd" add f
  git -C "$tmpd" commit -qm 'chore: human commit'
  git -C "$tmpd" tag base

  printf 'two\n' >> "$tmpd/f"
  git -C "$tmpd" commit -qam 'chore: another human commit'
  printf 'three\n' >> "$tmpd/f"
  git -C "$tmpd" add f
  GIT_COMMITTER_NAME=GitHub GIT_COMMITTER_EMAIL=noreply@github.com \
    git -C "$tmpd" commit -qm 'chore: platform merge (#1)'
  ( cd "$tmpd" && bash "$script" 'base..HEAD' >/dev/null 2>&1 ) \
    || { echo 'selftest: human + platform range should pass' >&2; return 1; }

  printf 'four\n' >> "$tmpd/f"
  git -C "$tmpd" add f
  GIT_COMMITTER_NAME=GitHub GIT_COMMITTER_EMAIL=noreply@github.com \
    git -C "$tmpd" commit -qm 'Merge pull request #2 from org/topic'
  ( cd "$tmpd" && bash "$script" 'base..HEAD' >/dev/null 2>&1 ) \
    || { echo 'selftest: GitHub merge commit should pass' >&2; return 1; }

  printf 'bad merge subject\n' >> "$tmpd/f"
  git -C "$tmpd" add f
  GIT_COMMITTER_NAME=GitHub GIT_COMMITTER_EMAIL=noreply@github.com \
    git -C "$tmpd" commit -qm 'merge something unrelated'
  if ( cd "$tmpd" && bash "$script" 'base..HEAD' >/dev/null 2>&1 ); then
    echo 'selftest: GitHub committer with unexpected subject should fail' >&2
    return 1
  fi
  git -C "$tmpd" reset --hard HEAD~1 -q

  printf 'five\n' >> "$tmpd/f"
  git -C "$tmpd" add f
  GIT_COMMITTER_NAME=Fake GIT_COMMITTER_EMAIL=fake@example.com \
    git -C "$tmpd" commit -qm 'chore: bad identity'
  if ( cd "$tmpd" && bash "$script" 'base..HEAD' >/dev/null 2>&1 ); then
    echo 'selftest: unknown committer should fail' >&2
    return 1
  fi
  echo 'selftest: OK'
}

RANGE="${1:-}"
case "$RANGE" in
  -h|--help) usage; exit 0 ;;
  --selftest) selftest; exit $? ;;
  "") echo "usage: $0 BASE..HEAD" >&2; exit 2 ;;
esac

if ! git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  echo "not a git checkout" >&2
  exit 2
fi

rows=$(git log --format='%H%x09%an <%ae>%x09%cn <%ce>%x09%s' "$RANGE" 2>/dev/null) || {
  echo "invalid range: $RANGE" >&2
  exit 2
}
if [ -z "$rows" ]; then
  echo "no commits in range: $RANGE" >&2
  exit 2
fi

total=0
platform=0
bad=0

while IFS=$'\t' read -r sha author committer subject; do
  [ -n "$sha" ] || continue
  total=$((total + 1))
  if [ "$author" = "$committer" ]; then
    continue
  fi
  if [[ "$committer" =~ $PLATFORM_RE && ( "$subject" =~ $PR_SUBJECT_RE || "$subject" =~ $MERGE_SUBJECT_RE ) ]]; then
    platform=$((platform + 1))
    printf '  [platform] %s  %s\n' "${sha:0:8}" "$subject"
    continue
  fi
  printf '  [BAD]      %s  author=%s committer=%s subject=%s\n' \
    "${sha:0:8}" "$author" "$committer" "$subject" >&2
  bad=1
done <<< "$rows"

printf '\ncommits: %d  platform merges: %d  violations: %d\n' "$total" "$platform" "$bad"
if [ "$bad" -ne 0 ]; then
  echo "unknown committer identity found; fix the commit before releasing" >&2
  exit 1
fi
