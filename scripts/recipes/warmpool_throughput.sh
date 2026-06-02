#!/usr/bin/env bash
# Recipe — warm-pool end-to-end throughput vs warm_slots M and schedule locality.
#
# G rollouts each take T tool calls, interleaved by a schedule:
#   round_robin — r0..r(G-1) cycled  -> working set = G (LRU-pessimal when M<G)
#   hot_set     — a small hot subset gets most calls -> warm pool wins at small M
# For each (schedule, M) it resets the controller with TREEENV_WARM_SLOTS=M,
# drives the schedule through /v1/pool_step, and reports warm-hit rate, wall,
# and throughput (calls/s). A warm hit skips the RSS-bound restore (~1 ms route).
# Honest by design: round_robin with M<G thrashes -> ~no benefit; the win shows
# where locality exists. (See M31/M32/M33 for what real access patterns look like.)
#
# Expect (doc/smoke_progress.md M28): hot_set hit-rate climbs with M; round_robin
#   stays near zero until M>=G.
#
# Args: --g 6  --t 6
# Prereqs: bash scripts/recipes/00_setup.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
exec python controller/tests/eval_warmpool.py "$@"
