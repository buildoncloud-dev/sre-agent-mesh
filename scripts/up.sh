#!/usr/bin/env bash
# Create the kind cluster, build and load the app images, apply manifests,
# and forward Prometheus to the host so the prometheus MCP server can reach it.
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER="${CLUSTER:-sre-mesh}"

for bin in docker kind kubectl curl; do
  command -v "$bin" >/dev/null 2>&1 || { echo "missing dependency: $bin" >&2; exit 1; }
done
docker info >/dev/null 2>&1 || { echo "docker daemon is not running" >&2; exit 1; }
mkdir -p out/logs out/pids

if kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  echo "==> kind cluster '$CLUSTER' already exists"
else
  echo "==> creating kind cluster '$CLUSTER'"
  kind create cluster --name "$CLUSTER" --config kind/cluster.yaml --wait 120s
fi

echo "==> building images"
docker build -q -t sre-mesh/checkout-api:poc services/checkout-api
docker build -q -t sre-mesh/payments-api:poc services/payments-api
kind load docker-image --name "$CLUSTER" sre-mesh/checkout-api:poc sre-mesh/payments-api:poc

echo "==> applying manifests"
kubectl apply -f deploy/00-namespace.yaml
kubectl apply -f deploy/20-prometheus.yaml
# The config is a mounted ConfigMap: applying it does not reload Prometheus, so
# restart explicitly or a changed scrape config silently never takes effect.
kubectl -n shop rollout restart deployment/prometheus
kubectl -n shop rollout status deployment/prometheus --timeout=180s
kubectl apply -f deploy/10-apps.yaml
for deployment in payments-api checkout-api loadgen; do
  kubectl -n shop rollout status "deployment/$deployment" --timeout=180s
done

echo "==> port-forwarding prometheus to 127.0.0.1:9090"
if [ -f out/pids/pf-prom.pid ]; then
  kill "$(cat out/pids/pf-prom.pid)" 2>/dev/null || true
  rm -f out/pids/pf-prom.pid
fi
nohup kubectl -n shop port-forward svc/prometheus 9090:9090 >out/logs/pf-prom.log 2>&1 &
echo $! > out/pids/pf-prom.pid
for _ in $(seq 1 40); do
  curl -sf http://127.0.0.1:9090/-/ready >/dev/null 2>&1 && break
  sleep 1
done
if ! curl -sf http://127.0.0.1:9090/-/ready >/dev/null 2>&1; then
  echo "prometheus port-forward failed:" >&2
  cat out/logs/pf-prom.log >&2 || true
  exit 1
fi

echo "==> cluster ready: namespace=shop, prometheus=http://127.0.0.1:9090"
