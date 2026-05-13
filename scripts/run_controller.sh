#!/usr/bin/env bash
# Launch the TreeEnv controller as root.
#
# Why root: as uid 0 the controller can call criu/runc directly, signal
# restored host PIDs via os.kill, write to /proc/<pid>/clear_refs, and
# connect straight to /proc/<host_pid>/root/tmp/{repl,attach}.sock from
# its own address space — no sudo, no helper scripts. See
# doc/smoke_progress.md M12 for the measurement.

set -euo pipefail
WORKSPACE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

sudo pkill -9 -f 'python -m treeenv.main' 2>/dev/null || true
sleep 0.5
sudo rm -f /tmp/treeenv-server.log
sudo mkdir -p /var/lib/treeenv/nodes
sudo bash -c "
    source /home/ubuntu/.venv/bin/activate &&
    cd '$WORKSPACE/controller' &&
    nohup python -m treeenv.main > /tmp/treeenv-server.log 2>&1 < /dev/null &
"
sleep 1.5
if pgrep -fa 'python -m treeenv.main' | grep -v 'bash -c' >/dev/null; then
    echo "controller started:"
    pgrep -fa 'python -m treeenv.main' | grep -v 'bash -c'
else
    echo "controller failed to start. log:"
    tail -20 /tmp/treeenv-server.log
    exit 1
fi
