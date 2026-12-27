#!/bin/bash
# One short part of a full update, for machines that can't run a command for hours.
# Usage: run_part.sh STATE_DIR [extra options for update_lineup.py]
# Run it again until it prints DONE. STATE_DIR keeps what was checked, and may be a network folder.
set -euo pipefail
repo=$(cd "$(dirname "$0")" && pwd)
kept=$1; shift
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$kept"
if [ -f "$kept/state.json" ]; then cp "$kept/state.json" "$work/"; fi
status=0
python3 "$repo/update_lineup.py" "$repo" --state "$work" --max-minutes 6 --max-searches 2000 --max-rechecks 0 "$@" || status=$?
if [ -f "$work/state.json" ]; then
  cp "$work/state.json" "$kept/state.json.new"
  mv "$kept/state.json.new" "$kept/state.json"
fi
[ "$status" = 0 ] || exit "$status"
if grep -q '"leftToday": 0,' "$repo/status.json"; then echo DONE; else echo "MORE TO DO"; fi
