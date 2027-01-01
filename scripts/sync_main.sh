#!/usr/bin/env bash
# sync_main.sh — keep the operator-facing `main` branch in sync with `dev`.
#
# Model
# -----
#   dev  : source of truth — all code, the full test suite, dev material.
#   main : operator release — merged from dev, then dev-only paths stripped.
#          Operators run main; they never need the test suite.
#
# Each run produces ONE merge commit on main ("Merge dev into main (operator
# release from <dev-sha>") whose tree is dev's tree minus EXCLUDED_PATHS.
# main's history stays append-only: no rewrites, no force-pushes.
#
# Usage
# -----
#   scripts/sync_main.sh           # local only: merge + strip + commit
#   scripts/sync_main.sh --push    # additionally push main to origin
#
#   DEV_BRANCH=next scripts/sync_main.sh   # sync from a different dev branch
#
# Conflicts
# ---------
#   - Conflicts on excluded paths (expected: dev modifies a test file while
#     main has it stripped) resolve deterministically to "deleted on main".
#   - Any other conflict aborts the sync for manual resolution.
#
# Excluded paths: dev-only material that must never reach the operator
# branch. Extend this list as the repo grows (CI configs, dev scripts, ...).
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_ROOT"

DEV_BRANCH="${DEV_BRANCH:-dev}"
MAIN_BRANCH="${MAIN_BRANCH:-main}"

EXCLUDED_PATHS=(
    tests        # pytest suite (unit + security regressions)
    tests_l4     # L4 docker containment harness (usually uncommitted)
)

PUSH=0
case "${1:-}" in
    "") ;;
    --push) PUSH=1 ;;
    *) echo "usage: $0 [--push]" >&2; exit 2 ;;
esac

die() { echo "sync_main: $*" >&2; exit 1; }

is_excluded() {
    local p="$1" x
    for x in "${EXCLUDED_PATHS[@]}"; do
        [[ "$p" == "$x" || "$p" == "$x"/* ]] && return 0
    done
    return 1
}

# --- preflight -------------------------------------------------------------
[[ -z "$(git status --porcelain)" ]] || die "working tree not clean; commit or stash first"
git fetch --quiet origin 2>/dev/null || true

SRC="$DEV_BRANCH"
git rev-parse --verify --quiet "$DEV_BRANCH" >/dev/null || SRC="origin/$DEV_BRANCH"
git rev-parse --verify --quiet "$SRC" >/dev/null || die "no $DEV_BRANCH branch found (local or origin/$DEV_BRANCH)"
DEV_SHA="$(git rev-parse "$SRC")"

ORIG_REF="$(git symbolic-ref --quiet --short HEAD || echo DETACHED)"

# --- ensure a local main ----------------------------------------------------
if ! git rev-parse --verify --quiet "$MAIN_BRANCH" >/dev/null; then
    git rev-parse --verify --quiet "origin/$MAIN_BRANCH" >/dev/null || die "no $MAIN_BRANCH branch found"
    git checkout -q -b "$MAIN_BRANCH" "origin/$MAIN_BRANCH"
else
    git checkout -q "$MAIN_BRANCH"
fi

# --- merge dev (no commit yet; strip runs before committing) ----------------
merge_rc=0
git merge --no-commit --no-ff "$SRC" || merge_rc=$?
if [[ "$merge_rc" -ne 0 ]]; then
    bad=""
    while read -r p; do
        if is_excluded "$p"; then
            git rm -q -f -- "$p"          # dev touched a dev-only path: keep it deleted on main
        else
            bad="$bad $p"
        fi
    done < <(git diff --name-only --diff-filter=U)
    [[ -z "$bad" ]] || { git merge --abort || true; die "non-excluded merge conflicts:$bad — resolve manually, then re-run"; }
    [[ -e "$(git rev-parse --git-dir)/MERGE_HEAD" ]] || die "merge failed for an unexpected reason"
fi

# --- strip dev-only paths (idempotent) --------------------------------------
stripped=""
for p in "${EXCLUDED_PATHS[@]}"; do
    if [[ -n "$(git ls-files -- "$p")" ]]; then
        git rm -q -r -- "$p"
        stripped="$stripped $p"
    fi
done

# --- commit the sync ----------------------------------------------------------
# Commit whenever a merge happened (MERGE_HEAD — even when the resolved tree
# happens to equal main's current tree, e.g. a dev-only test change resolving
# to a deletion) or dev-only paths were stripped. "Already up to date" merges
# leave no MERGE_HEAD, so idempotent re-runs stay no-ops.
if git rev-parse -q --verify MERGE_HEAD >/dev/null 2>&1 || [[ -n "$stripped" ]]; then
    git commit -q -m "Merge $SRC into $MAIN_BRANCH (operator release from $DEV_SHA)" \
        -m "Operator release tree = $SRC@$DEV_SHA minus dev-only paths:${stripped:- (none)}." \
        -m "Test suites and dev-only material live on $SRC; run them there, not on $MAIN_BRANCH."
    echo "sync_main: $MAIN_BRANCH updated -> $(git rev-parse --short HEAD)"
else
    echo "sync_main: $MAIN_BRANCH already in sync with $SRC ($DEV_SHA); nothing to do"
fi

# --- invariant report: what main is missing relative to dev ------------------
echo "sync_main: differences between $SRC and $MAIN_BRANCH (must be excluded paths only):"
leaks=0
while read -r p; do
    is_excluded "$p" || { echo "  WARNING: $p differs outside excluded paths"; leaks=1; }
done < <(git diff --name-only "$SRC" "$MAIN_BRANCH")
[[ "$leaks" == 0 ]] && echo "  (clean: only excluded paths differ)"

# --- restore the original checkout -------------------------------------------
if [[ "$ORIG_REF" != DETACHED ]]; then
    git checkout -q "$ORIG_REF"
fi

# --- optional push ------------------------------------------------------------
if [[ "$PUSH" == 1 ]]; then
    git push origin "$MAIN_BRANCH"
    echo "sync_main: pushed $MAIN_BRANCH to origin"
fi