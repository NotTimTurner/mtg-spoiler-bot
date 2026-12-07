#!/usr/bin/env bash
# Bot state lives on the bot-state branch, so main only holds real changes (Tim's #11).
#
#   bash state_branch.sh load FILE...   copy FILEs from the bot-state branch into this checkout
#                                       (no branch yet: start fresh; branch there but
#                                       unreadable: fail, so a run never starts from empty state)
#   bash state_branch.sh save FILE...   commit FILEs to the bot-state branch and push it
#   bash state_branch.sh trim            keep only the newest STATE_KEEP snapshots (default 300, about
#                                       3 days at one save per 15 minutes) so the branch doesn't grow
#                                       by ~35,000 commits a year. Rebuilds those commits on a new root
#                                       (same files, dates and messages) and force-pushes bot-state,
#                                       but only if nobody saved in between. Does nothing until the
#                                       branch is STATE_SLACK (default 50) commits over. Never fails
#                                       the run: a trim that can't finish is tried again next time.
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

trim() {
  local keep="${STATE_KEEP:-300}" slack="${STATE_SLACK:-50}" tip n c new parent=""
  case "$keep$slack" in *[!0-9]*|"") echo "STATE_KEEP and STATE_SLACK must be whole numbers; not trimming"; return 0 ;; esac
  [ "$keep" -ge 1 ] || { echo "STATE_KEEP must be at least 1; not trimming"; return 0; }
  if ! git fetch --quiet --depth=$((keep + slack + 1)) "$REMOTE" "refs/heads/$BRANCH" 2>/dev/null; then
    echo "Couldn't fetch $BRANCH; not trimming this run"
    return 0
  fi
  tip="$(git rev-parse FETCH_HEAD)"
  n="$(git rev-list --count --first-parent "$tip")"
  if [ "$n" -le $((keep + slack)) ]; then
    echo "$BRANCH has $n snapshot(s) here (trims above $((keep + slack))); nothing to trim"
    return 0
  fi
  for c in $(git rev-list --reverse --first-parent -n "$keep" "$tip"); do
    new="$(GIT_AUTHOR_NAME="$(git log -1 --format=%an "$c")" GIT_AUTHOR_EMAIL="$(git log -1 --format=%ae "$c")"            GIT_AUTHOR_DATE="$(git log -1 --format=%aI "$c")"            GIT_COMMITTER_NAME="$(git log -1 --format=%cn "$c")" GIT_COMMITTER_EMAIL="$(git log -1 --format=%ce "$c")"            GIT_COMMITTER_DATE="$(git log -1 --format=%cI "$c")"            git commit-tree "$c^{tree}" ${parent:+-p "$parent"} -m "$(git log -1 --format=%B "$c")")" || {
      echo "Couldn't rebuild $BRANCH; not trimming this run"; return 0; }
    parent="$new"
  done
  if [ "$(git rev-parse "$parent^{tree}")" != "$(git rev-parse "$tip^{tree}")" ]; then
    echo "Rebuilt $BRANCH doesn't match the newest state; not trimming"
    return 0
  fi
  # The lease makes the push fail, changing nothing, if anyone saved after the fetch above.
  if git push --quiet "--force-with-lease=refs/heads/$BRANCH:$tip" "$REMOTE" "$parent:refs/heads/$BRANCH"; then
    echo "Trimmed $BRANCH to its newest $keep snapshot(s)"
  else
    echo "Couldn't push the trimmed $BRANCH (it changed, or force-push isn't allowed); it stays as it was"
  fi
  return 0
}

cmd="${1:-}"
shift || true
case "$cmd" in
  load) load "$@" ;;
  save) save "$@" ;;
  trim) trim ;;
  *) echo "usage: bash state_branch.sh load|save FILE... | trim" >&2; exit 2 ;;
esac
