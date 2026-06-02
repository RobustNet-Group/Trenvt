#!/usr/bin/env bash
# Recipe — Benchmark of record: AEnv multi-sample random-walk.
#
# Gym shape: two AEnv-style tasks in one run —
#   'shell'  — mini-terminal; per-turn runs execute_command against a
#              persistent /bin/sh inside the env; per-sample state in shell
#              vars + log files (preserved because the shell is in the dumped
#              process tree).
#   'python' — in-memory Python state accumulated across turns.
# Compares cold-start whole-process create/restore vs TreeEnv's incremental
# snapshot+branch, with random branch-switching mid-trajectory and end-to-end
# state verification (every restored branch is checked).
#
# Expect (K=8 x T=4, all verifications PASS):
#   shell  ~4.4x faster, ~4.3x less disk ;  python ~3.2x faster, ~4.8x less disk
#   (see README "Headline result" and doc/smoke_progress.md).
#
# Prereqs: bash scripts/recipes/00_setup.sh
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."
VENV="${TREEENV_VENV:-/home/ubuntu/.venv}"
if [ -f "$VENV/bin/activate" ]; then source "$VENV/bin/activate"; fi
# defaults: --k 8 --t 4 --tasks shell,python ; pass extra args through ("$@")
exec python controller/tests/eval_aenv_multi.py "$@"
