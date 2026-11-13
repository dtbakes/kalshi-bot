#!/bin/bash
# Keeps Choppa's memory (the output/ folder: paper trades, the scoreboard, held trades,
# one-slip-per-day, odds credits) between cloud runs. GitHub starts every run on a blank
# computer, so the files live on a branch of this repo called "choppa-state":
#   bash scripts/cloud_state.sh load    # before a run: copy the saved files into output/
#   bash scripts/cloud_state.sh save    # after a run: save output/ back to the branch
# Each save is one commit, so the branch is also a history of every run. The branch only
# holds output/, never code or keys. The odds cache and half-written files are left out.
# Used by .github/workflows/choppa.yml; you never need to run it yourself.
set -euo pipefail
cd "$(dirname "$0")/.."
BRANCH="${STATE_BRANCH:-choppa-state}"
mkdir -p output

case "${1:-}" in
  load)
    if git ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1; then
      git fetch -q --depth=1 origin "$BRANCH:refs/remotes/origin/$BRANCH"
      git archive "origin/$BRANCH" | tar -x -C output
      echo "Loaded Choppa's saved files from the $BRANCH branch:"
      ls output
    else
      echo "No $BRANCH branch yet, so this run starts with no paper-trade history."
    fi
    ;;
  save)
    git config user.name "${GIT_AUTHOR_NAME:-Choppa}"
    git config user.email "${GIT_AUTHOR_EMAIL:-choppa@users.noreply.github.com}"
    index="$(mktemp -u)"
    export GIT_INDEX_FILE="$index"
    # -f: output/ is in .gitignore (it must never land on main), but this branch is its home.
    git --work-tree=output add -A -f -- . ':(exclude)odds_cache' ':(exclude)*.tmp'
    tree="$(git write-tree)"
    unset GIT_INDEX_FILE
    rm -f "$index"
    for attempt in 1 2 3 4; do
      parent="$(git rev-parse -q --verify "refs/remotes/origin/$BRANCH" || true)"
      if [ -n "$parent" ] && [ "$(git rev-parse "$parent^{tree}")" = "$tree" ]; then
        echo "Nothing changed in output/, nothing to save."
        exit 0
      fi
      commit="$(git commit-tree "$tree" ${parent:+-p "$parent"} -m "${SAVE_MESSAGE:-Choppa run $(date -u +%Y-%m-%dT%H:%MZ)}")"
      if git push -q origin "$commit:refs/heads/$BRANCH"; then
        echo "Saved output/ to the $BRANCH branch."
        exit 0
      fi
      # Someone else saved first (shouldn't happen: runs take turns). Get their commit and retry.
      sleep $((attempt * 5))
      git fetch -q --depth=1 origin "$BRANCH:refs/remotes/origin/$BRANCH" || true
    done
    echo "Couldn't save output/ to the $BRANCH branch." >&2
    exit 1
    ;;
  *)
    echo "usage: bash scripts/cloud_state.sh load|save" >&2
    exit 2
    ;;
esac
