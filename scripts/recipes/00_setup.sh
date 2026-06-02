#!/usr/bin/env bash
# Recipe 0 — one-time prerequisites for every gym recipe.
#
# Builds the two things the evals assume already exist:
#   1. patched CRIU 4.0 (--trust-parent)  — see criu-patches/README.md
#   2. the OCI bundle (busybox + Python 3.12 + sentinel + example env)
#
# The gym recipes themselves relaunch the root-owned controller on their own
# (each eval has reset_controller()), so you do NOT start the controller here.
set -uo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/../.."            # -> repo root

echo "== 1. patched CRIU =="
if command -v criu >/dev/null && criu --version 2>/dev/null | grep -q '4\.'; then
    echo "   criu 4.x already on PATH: $(criu --version 2>/dev/null | head -1)"
else
    echo "   build it: bash criu-patches/apply.sh  (or follow criu-patches/README.md)"
fi

echo "== 2. OCI bundle =="
if [ -d /var/lib/treeenv/bundles/test/rootfs ]; then
    echo "   bundle present at /var/lib/treeenv/bundles/test"
else
    echo "   building bundle ..."
    bash scripts/setup_bundle.sh
fi

echo "== done. now run any gym recipe, e.g.: bash scripts/recipes/benchmark_aenv.sh =="
