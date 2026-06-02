#!/usr/bin/env bash
# Recipe — the honest baseline: TreeEnv vs N parallel containers.
#
# Not a gym; the apples-to-apples comparison. Each rollout holds R MB resident
# (a stand-in for a real heavy working set). Measures PEAK RESIDENT MEMORY:
#   parallel(N): N live envs at once          -> ~N.R   (the all-live cost)
#   treeenv(N,M): warm pool of <= M live       -> ~M.R   (rest as on-disk snaps)
# TreeEnv trades wall-clock for MEMORY: it serves N >> M rollouts in M.R bytes.
#
# Expect (doc/smoke_progress.md M29): for LIGHT R, N-parallel fits and is free
#   (TreeEnv only adds switch cost); for HEAVY R, N-parallel hits the RAM wall
#   and TreeEnv is the only way to serve N>>M (e.g. R=1000/N=8: 7.87 vs 1.98 GB).
#
# Args: --r-mb 400  --n 12  --m 3  --t 2  --budget-gb 14
# Prereqs: bash scripts/recipes/00_setup.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
exec python controller/tests/eval_parallel_vs_treeenv.py "$@"
