#!/usr/bin/env bash
# One-click install for TreeEnv (Python / pip).
#
#   ./install.sh
#
# Creates/uses a venv, installs the `treeenv` package + its console commands,
# and points you at the two root-only prerequisites. Override the venv path
# with TREEENV_VENV=/path ./install.sh  (default matches the recipes).
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

VENV="${TREEENV_VENV:-$HOME/.venv}"
PY="${PYTHON:-python3}"

if [ ! -d "$VENV" ]; then
    echo "== creating venv at $VENV =="
    "$PY" -m venv "$VENV"
fi
# shellcheck disable=SC1091
source "$VENV/bin/activate"
# self-heal a venv created without pip (e.g. python -m venv --without-pip)
python -m pip --version >/dev/null 2>&1 || python -m ensurepip --upgrade
python -m pip install --upgrade pip >/dev/null
echo "== installing treeenv (editable) into $VENV =="
python -m pip install -e .

cat <<EOF

✓ TreeEnv installed. Console commands (active in: $VENV):
    treeenv             CLI — new / exec / py / snap / restore / attach / switch / ls / tree
    treeenv-controller  run the HTTP controller  (same as: python -m treeenv.main)

Two one-time, root-only prerequisites before running envs:
    1) patched CRIU 4.0   ->  bash criu-patches/apply.sh        (see criu-patches/README.md)
    2) the OCI bundle      ->  bash scripts/setup_bundle.sh

Then start the controller and try a gym:
    bash scripts/run_controller.sh
    bash scripts/recipes/00_setup.sh          # verifies prereqs
    bash scripts/recipes/gym_searchr1.sh      # or any recipe in scripts/recipes/
EOF
