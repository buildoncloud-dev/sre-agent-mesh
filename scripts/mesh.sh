#!/usr/bin/env bash
# Start the two MCP servers and the three A2A agents as host processes.
# Idempotent: previous pids from out/pids are stopped first.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p out/logs out/pids

if [ -f .env ]; then
  set -a
  # shellcheck disable=SC1091
  . ./.env
  set +a
fi
PY="${PY:-python3}"

for pidfile in out/pids/*.pid; do
  [ -e "$pidfile" ] || continue
  case "$pidfile" in
    *pf-prom.pid) continue ;;
  esac
  kill "$(cat "$pidfile")" 2>/dev/null || true
  rm -f "$pidfile"
done

# Wait for the previous processes to release their ports. Without this, a new
# agent can win the race for the socket while the old one is still shutting
# down, and the health check passes against a process that is about to exit.
for port in 8081 8082 8083 9101 9102; do
  for _ in $(seq 1 40); do
    if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
      sleep 0.25
    else
      break
    fi
  done
done

# A fresh copy of the repo has no pid files, so processes started from an older
# copy cannot be stopped above. Refuse to start rather than let the health check
# pass against stale code that happens to hold the port.
for port in 8081 8082 8083 9101 9102; do
  if (exec 3<>"/dev/tcp/127.0.0.1/$port") 2>/dev/null; then
    echo "!! port $port is still in use by another process; refusing to start" >&2
    echo "   stop those processes first, e.g.:" >&2
    echo "   pkill -f 'python3 -m (agents|mcp_servers)\\.'" >&2
    exit 1
  fi
done

start() {
  local name="$1"
  shift
  nohup "$@" >"out/logs/$name.log" 2>&1 &
  echo $! > "out/pids/$name.pid"
  echo "==> started $name (pid $(cat "out/pids/$name.pid"))"
}

wait_port() {
  local host="$1" port="$2" name="$3" pidfile="out/pids/$3.pid"
  for _ in $(seq 1 80); do
    if [ -f "$pidfile" ] && ! kill -0 "$(cat "$pidfile")" 2>/dev/null; then
      echo "!! $name exited during startup" >&2
      tail -n 30 "out/logs/$name.log" >&2 || true
      exit 1
    fi
    if (exec 3<>"/dev/tcp/$host/$port") 2>/dev/null; then
      exec 3<&- 3>&-
      return 0
    fi
    sleep 0.5
  done
  echo "!! $name never opened $host:$port" >&2
  tail -n 30 "out/logs/$name.log" >&2 || true
  exit 1
}

wait_http() {
  local url="$1" name="$2" pidfile="out/pids/$2.pid"
  for _ in $(seq 1 80); do
    if [ -f "$pidfile" ] && ! kill -0 "$(cat "$pidfile")" 2>/dev/null; then
      echo "!! $name exited during startup" >&2
      tail -n 30 "out/logs/$name.log" >&2 || true
      exit 1
    fi
    curl -sf "$url" >/dev/null 2>&1 && return 0
    sleep 0.5
  done
  echo "!! $name never answered $url" >&2
  tail -n 30 "out/logs/$name.log" >&2 || true
  exit 1
}

start k8s-mcp "$PY" -m mcp_servers.k8s_readonly
start prom-mcp "$PY" -m mcp_servers.prometheus
wait_port 127.0.0.1 9101 k8s-mcp
wait_port 127.0.0.1 9102 prom-mcp

start k8s-specialist "$PY" -m agents.k8s_specialist
start metrics-specialist "$PY" -m agents.metrics_specialist
wait_http http://127.0.0.1:8082/healthz k8s-specialist
wait_http http://127.0.0.1:8083/healthz metrics-specialist

start commander "$PY" -m agents.commander
wait_http http://127.0.0.1:8081/healthz commander

echo "==> mesh up: commander :8081, specialists :8082/:8083, MCP :9101/:9102"
