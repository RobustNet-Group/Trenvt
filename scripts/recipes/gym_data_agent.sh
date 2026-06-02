#!/usr/bin/env bash
# Recipe — GB-class data-analysis agent + PER-TURN time breakdown.
#
# Gym shape: a heavy, restore-friendly env — an in-memory SQLite of ~10M
# orders + indexes (~GB resident; building+indexing it is the expensive init
# TreeEnv amortizes). Each turn runs a real JOIN+SUM aggregate (the "tool call").
# Drives G rollouts x T turns through /v1/pool_step and splits each turn into
#   activate_ms : warm route (~0) or cold restore (~RSS-bound)  <- TreeEnv cost
#   exec_ms     : the query itself (the tool call)              <- must be invariant
# Point: in real RL the model generates for seconds between tool calls, so what
# matters is per-TOOL-CALL latency, not wall. This shows TreeEnv never touches
# the tool path (exec identical warm vs cold) and the switch hides in the gap.
#
# Expect (doc/smoke_progress.md M30): exec ~equal warm vs cold (~640 vs ~684 ms);
#   activate ~0 ms warm / ~0.9 s cold restore (paid between turns, << gen gap).
#
# Args: --orders 10000000  --users 500000  --g 4  --t 3  --gen-s 8
# Prereqs: bash scripts/recipes/00_setup.sh   (needs libsqlite3 in the bundle)
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
exec python controller/tests/eval_per_turn.py "$@"
