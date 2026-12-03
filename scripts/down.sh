#!/usr/bin/env bash
# Stop the mesh processes and delete the kind cluster (KEEP_CLUSTER=1 to keep it).
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER="${CLUSTER:-sre-mesh}"

for pidfile in out/pids/*.pid; do
  [ -e "$pidfile" ] || continue
  kill "$(cat "$pidfile")" 2>/dev/null || true
  rm -f "$pidfile"
done
echo "==> mesh processes stopped"

if [ "${KEEP_CLUSTER:-0}" = "1" ]; then
  echo "==> keeping kind cluster '$CLUSTER'"
  exit 0
fi
kind delete cluster --name "$CLUSTER" || true
echo "==> kind cluster '$CLUSTER' deleted"
