#!/usr/bin/env bash
# End-to-end proof for t_389e37b1. One phase per process, so the reviewer half
# really is a fresh interpreter with a fresh environment, and the board is a
# COPY of the live one (never the live board).
#
#   ./proof.sh all
#
# Needs HERMES_HOME/HERMES_KANBAN_DB pinned to the proof home so no dispatch
# write can reach the operator's board, and the delegation markers removed so
# the fenced-worker refusal does not fire.
set -u

HERE="$(cd "$(dirname "$0")" && pwd -W 2>/dev/null || pwd)"
ROOT="$(cd "$HERE/.." && pwd -W 2>/dev/null || pwd)"
cd "$ROOT" || exit 1
PY="${PY:-C:/Users/Andrew/AppData/Local/hermes/hermes-agent/.venv/Scripts/python.exe}"
export PYTHONPATH="$ROOT${PYTHONPATH:+;$PYTHONPATH}"
export HERMES_HOME="$HERE/.proof/home"
export HERMES_KANBAN_DB="$HERMES_HOME/kanban.db"
unset HERMES_DELEGATED_CHILD_CONTEXT HERMES_KANBAN_TASK

phases="${1:-all}"
if [ "$phases" = "all" ]; then
  phases="setup dev review flip"
fi

rc=0
for phase in $phases; do
  echo "=== $phase ==="
  "$PY" "$HERE/proof_end_to_end.py" "$phase" || rc=1
done
exit $rc
