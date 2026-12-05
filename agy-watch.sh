#!/usr/bin/env bash
# agy-watch.sh [repo-dir] — follow the live trace of the newest agy-task run in a repo,
# switching automatically when a new run starts. Leave it open in a second terminal.
cd "${1:-.}" || exit 1
root="$(git rev-parse --show-toplevel 2>/dev/null)" || { echo "not a git repo: $(pwd)" >&2; exit 1; }
pid=""
trap '[ -n "$pid" ] && kill "$pid" 2>/dev/null; exit 0' INT TERM EXIT
echo "watching $root/.agy-runs (Ctrl+C to stop)"
last=""
while true; do
  cur="$(ls -td "$root"/.agy-runs/*/ 2>/dev/null | head -1)"
  if [ -n "$cur" ] && [ "$cur" != "$last" ]; then
    [ -n "$pid" ] && kill "$pid" 2>/dev/null
    printf '\n===== %s =====\n' "$(basename "$cur")"
    tail -n +1 -F "$cur/live.log" 2>/dev/null &
    pid=$!
    last="$cur"
  fi
  sleep 2
done
