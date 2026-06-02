#!/usr/bin/env bash
# Recipe — text2sql gym (a third gym shape).
#
# Gym shape: the agent emits <sql>...</sql>, the env runs it against an
# in-memory SQLite DB and returns rows; the final answer is scored by
# comparing its result set to the gold query's (frozenset compare, SkyRL-style).
# The DB is sqlite3 ':memory:' so it must be BUILT in each fresh process —
# building + indexing a large DB is the expensive init TreeEnv amortizes.
# Also stress-tests CRIU on a C-extension's heap: the whole in-memory SQLite
# (B-trees, page cache) lives in the sentinel's heap and must come back
# queryable after restore (verified).
#
# Expect: TreeEnv faster + DB queryable post-restore (doc/smoke_progress.md M27 ~2.44x).
#
# Args: --users 50000  --orders 600000  --k 8  --t 3
# Prereqs: bash scripts/recipes/00_setup.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
exec python controller/tests/eval_sql.py "$@"
