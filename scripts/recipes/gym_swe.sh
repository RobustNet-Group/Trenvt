#!/usr/bin/env bash
# Recipe — SWE / coding gym (edit files + run tests).
#
# Gym shape (different from Search-R1): the agent reads/edits source files and
# runs the test suite; reward = tests pass (SWE-bench-style execution reward).
# Tools: read_file(path) / edit_file(path, content) / run_tests() -> bool.
# Exercises what retrieval/QA didn't:
#   - expensive init = repo checkout + warming the import graph (amortized);
#   - turns MUTATE the filesystem -> depends on per-branch btrfs FS isolation
#     (M21): two rollouts editing the same file must not collide.
# Pure stdlib + offline (unittest; no pip / no network).
#
# Expect: TreeEnv several-x faster + correct per-branch isolation
#   (doc/smoke_progress.md M26 ~4.60x).
#
# Args: --modules 4000  --k 8   (import-graph size / samples)
# Prereqs: bash scripts/recipes/00_setup.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
exec python controller/tests/eval_swe.py "$@"
