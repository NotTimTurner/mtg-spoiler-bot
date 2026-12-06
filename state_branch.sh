#!/usr/bin/env bash
# Bot state lives on the bot-state branch, so main only holds real changes (Tim's #11).
#
#   bash state_branch.sh load FILE...   copy FILEs from the bot-state branch into this checkout
#                                       (no branch yet: start fresh; branch there but
#                                       unreadable: fail, so a run never starts from empty state)
#   bash state_branch.sh save FILE...   commit FILEs to the bot-state branch and push it
#
# The branch holds only the state files (plus a README); it starts as an orphan branch
# the first time it's saved, seeded with whatever this checkout has. Each run saves a
# full snapshot, so if a push loses a race it starts over from the newest bot-state
# and pushes again (the workflow's concurrency group makes that rare).
# Env: STATE_BRANCH (default bot-state), STATE_REMOTE (default origin). Never touches main.
set -euo pipefail
BRANCH="${STATE_BRANCH:-bot-state}"
REMOTE="${STATE_REMOTE:-origin}"

fetch() {
  git fetch --quiet --depth=1 "$REMOTE" "refs/heads/$BRANCH" 2>/dev/null
}

load() {
  local rc=0 try
  git ls-remote --exit-code --heads "$REMOTE" "refs/heads/$BRANCH" >/dev/null 2>&1 || rc=$?
  if [ "$rc" -eq 2 ]; then
    echo "No $BRANCH branch yet; starting with the state files in this checkout (if any)"
    return 0
  elif [ "$rc" -ne 0 ]; then
    echo "Couldn't reach $REMOTE to look for the $BRANCH branch; stopping so no bot starts from empty state" >&2
    return 1
  fi
  for try in 1 2 3; do
    if fetch; then break; fi
    if [ "$try" -eq 3 ]; then
      echo "The $BRANCH branch exists but couldn't be fetched; stopping so no bot starts from empty state" >&2
      return 1
    fi
    sleep 5
  done
  local n=0 f
  for f in "$@"; do
    if git cat-file -e "FETCH_HEAD:$f" 2>/dev/null; then
      git show "FETCH_HEAD:$f" > "$f"
      n=$((n + 1))
    fi
  done
  echo "Loaded $n state file(s) from $BRANCH"
}

save() {
  local dir attempt f
  dir="$(mktemp -d)"
  for attempt in 1 2 3; do
    git worktree remove --force "$dir" >/dev/null 2>&1 || true
    rm -rf "$dir"
    git worktree prune
    if fetch; then
      git worktree add --quiet --detach "$dir" FETCH_HEAD
    else
      echo "Starting the $BRANCH branch"
      git worktree add --quiet --detach "$dir" HEAD
      git -C "$dir" checkout --quiet --orphan "new-$BRANCH-$$-$attempt"
      git -C "$dir" rm -rqf --cached .
      git -C "$dir" clean -fdxq
      printf '%s\n' "# Bot state" "" \
        "Written by the MTG Spoilers workflow every run (see state_branch.sh on main)." \
        "Don't edit by hand: the next run overwrites it. Code and missing_shinies.json live on main." \
        > "$dir/README.md"
    fi
    for f in "$@"; do
      cp "$f" "$dir/$f"
    done
    git -C "$dir" add -A
    if git -C "$dir" diff --cached --quiet; then
      echo "Bot state unchanged"
      git worktree remove --force "$dir" >/dev/null 2>&1 || true
      return 0
    fi
    git -C "$dir" commit --quiet -m "Update seen cards"
    if git -C "$dir" push --quiet "$REMOTE" "HEAD:refs/heads/$BRANCH"; then
      echo "Saved $# state file(s) to $BRANCH"
      git worktree remove --force "$dir" >/dev/null 2>&1 || true
      return 0
    fi
    echo "Push to $BRANCH failed (try $attempt of 3); starting over from the newest $BRANCH"
    sleep 5
  done
  git worktree remove --force "$dir" >/dev/null 2>&1 || true
  echo "Couldn't save the bot state after 3 tries"
  return 1
}

cmd="${1:-}"
shift || true
case "$cmd" in
  load) load "$@" ;;
  save) save "$@" ;;
  *) echo "usage: bash state_branch.sh load|save FILE..." >&2; exit 2 ;;
esac
