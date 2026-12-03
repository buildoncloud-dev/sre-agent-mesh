# sre-agent-mesh

An incident-commander agent that delegates to two specialist agents over **A2A**, which read the cluster
and its metrics through two **read-only MCP servers**, to diagnose a real fault on a local **kind** cluster
and write a timeline plus a blameless postmortem draft.

```
alert payload  ->  incident-commander  ->  kubernetes-specialist  ->  MCP k8s-readonly  ->  kubectl (read verbs only)
                                     \->  metrics-specialist     ->  MCP prometheus    ->  PromQL (GET only)
                                     \->  out/incidents/<id>/{timeline.md,postmortem.md}
```

## Status

Verified end to end on 2026-11-01 on Ubuntu 22.04 under WSL2 (Docker 29.9.2, kind v0.24.0, kubectl 1.31,
Python 3.10.12, `mcp` 1.30.0), from a clean copy of this directory with no edits, following only this file:

- `make demo` passes: injected `oom-kill`, diagnosed in **3.1 s** with **20** read-only MCP tool calls at
  confidence 0.85, writing a timeline and a 4.3 KB postmortem.
- `make eval` passes **3/3** scenarios with the correct root cause; `results.md` holds the measured table.

That run surfaced a set of real defects, all fixed: a Prometheus flag its argument parser rejects, missing
`namespace`/`pod` scrape labels, a changed scrape config that was never reloaded, a hard-coded `python`
binary, a startup race when the mesh restarts while old agents still hold their ports, and OOM detection
that assumed the kubelet always labels the kill `OOMKilled` - plus a `None` leak in the postmortem prose, a
local-time incident id, and an error-rate query that read `unknown` when there were zero errors.

## Architecture

```mermaid
flowchart LR
  subgraph Host["Host processes (Python 3.10+)"]
    A["incident-commander<br/>A2A :8081"]
    K["kubernetes-specialist<br/>A2A :8082"]
    M["metrics-specialist<br/>A2A :8083"]
    MK["MCP k8s-readonly<br/>:9101 /mcp"]
    MP["MCP prometheus<br/>:9102 /mcp"]
  end

  subgraph Cluster["kind cluster 'sre-mesh' / namespace shop"]
    CA["checkout-api<br/>:8000"]
    PA["payments-api<br/>:8000"]
    LG["loadgen<br/>4 rps"]
    PR["Prometheus<br/>scrape 5s"]
    K8["kube-apiserver + kubelet"]
  end

  ALERT["alert payload<br/>(Alertmanager-shaped JSON)"] --> A
  A -- "1. GET agent-card.json" --> K
  A -- "1. GET agent-card.json" --> M
  A -- "2. message/send (task)" --> K
  A -- "2. message/send (task)" --> M
  K -- "3. tools/call" --> MK
  M -- "3. tools/call" --> MP
  MK -- "kubectl get/describe/logs" --> K8
  MP -- "GET /api/v1/query" --> PR

  LG --> CA
  CA --> PA
  PR -- "annotated pods" --> CA
  PR -- "annotated pods" --> PA
  K8 -- "/metrics/cadvisor" --> PR

  A --> DOCS["out/incidents/&lt;id&gt;/<br/>timeline.md<br/>postmortem.md"]
  A --> AUDIT["out/audit.jsonl<br/>delegations + tool calls<br/>latency + tokens"]
  K --> AUDIT
  M --> AUDIT
```

Ports are host-side; the cluster only serves the apps, the load generator and Prometheus. Agents run on the
host deliberately: it keeps the demo to `make demo` with no image rebuild cycle for agent code, while the
faults are still injected into a real cluster with a real kubelet and a real kernel OOM killer.

### Protocol surface actually used

| Hop | Protocol | Shape |
|---|---|---|
| alert -> commander | HTTP JSON | `POST /` JSON-RPC `message/send` |
| commander -> specialists | A2A | `GET /.well-known/agent-card.json`, then `message/send` with a `data` part |
| specialist -> tools | MCP (streamable HTTP) | `initialize`, `tools/list`, `tools/call` |
| specialist -> tool backends | kubectl / Prometheus HTTP | read verbs and GET only |

A2A is implemented directly (`mesh/a2a.py`, ~150 lines) rather than pulled from an SDK: agent card, task
states (`working` -> `completed`/`failed`), artifacts with `text` and `data` parts, and `tasks/get`.
Streaming and push notifications are explicitly advertised as `false` in every agent card, because they are
not implemented.

## The three injected faults

| Scenario | Injection | Evidence shape | Expected root cause |
|---|---|---|---|
| `bad-config` | `CHECKOUT_DB_URL` -> `postgresql://` (no host), rollout restart | exit code 2, `ConfigError` in previous logs, `CrashLoopBackOff`, malformed ConfigMap | `bad_config_crashloop` |
| `oom-kill` | `CHECKOUT_WORKER_MEMORY_MB=512` against a 192Mi limit | exit code **137** (SIGKILL), restart count, the memory-hungry setting, the limit | `oom_kill` |
| `slow-dependency` | `extra_latency_ms=1800` in `payments-config` (hot reload, no restart) | p99 1.8s, error rate ~0, **zero restarts** | `slow_dependency` |

Two notes from the verification run:

- **OOM does not always say `OOMKilled`.** On kind with cgroup v2 the kubelet reported
  `lastState.terminated.reason=Error` with `exitCode=137`, and `container_oom_events_total` stayed at `0`.
  The rule engine therefore treats exit 137 with restarts as a SIGKILL at the memory limit, and the
  postmortem says so explicitly instead of pretending the label was there.
- The third fault is the interesting case: a restart-centric investigation finds nothing, so the commander
  can only get it right because the metrics specialist exists and the merge rule trusts dependency latency
  over "pods look fine".

## How one incident is handled

1. **Open.** The commander receives the alert as an A2A `message/send` data part, creates `inc-<utc>`, and
   records `incident.opened` in the JSONL audit log.
2. **Discover.** It fetches both specialists' agent cards and records the advertised skills. Skills are not
   hard-coded into the call path; the card is the contract.
3. **Delegate.** Both specialists get the same alert plus the incident id, concurrently (`asyncio.gather`).
   Each runs a fixed investigation plan over MCP and returns a `finding` artifact: raw facts, hypotheses
   with evidence, tool-call count and token usage.
4. **Merge.** `mesh/diagnosis.py` merges hypotheses with declared source weights and three ordered rules:
   hard container evidence (SIGKILL at the limit / startup exit) wins, then dependency latency, then
   weighted score. An LLM, when configured, may annotate a hypothesis but cannot promote a key past the 0.8
   evidence gate.
5. **Document.** `timeline.md` is rendered from the audit records for this incident plus Kubernetes Warning
   events; `postmortem.md` is a blameless draft with summary, impact, detection, root cause, evidence,
   ruled-out alternatives, action items and an appendix of signals. Every line cites measured data.
6. **Close.** `incident.closed` records the root cause, confidence, decision rule and wall time.

## Read-only guarantees

`mcp_servers/k8s_readonly.py` can only spawn kubectl with verbs from
`{get, describe, logs, explain, api-resources, version}`; any denied token (`delete`, `apply`, `patch`,
`exec`, `scale`, `port-forward`, ...) is rejected before the subprocess is created, namespaces are validated
against an allowlist, and the process is invoked with an argv list - never a shell. `mcp_servers/prometheus.py`
issues HTTP GET against three allowlisted API paths on one configured base URL. ConfigMap values that look
like credentials are masked on the way out (`mask_env`, `mask`), including passwords inside URLs.

## Audit log

`out/audit.jsonl`, one JSON object per line, written by every process:

```json
{"ts":1761820000.12,"ts_iso":"2026-10-30T12:26:40Z","event":"tool_call","incident_id":"inc-20261030-122640",
 "pid":4812,"server":"k8s-readonly","tool":"describe_pod","args":{"pod":"checkout-api-7c9f4-abcde"},
 "ok":true,"error":null,"result_chars":2841,"latency_ms":63.4}
```

Event types: `incident.opened`, `agent_card`, `delegation`, `tool_call`, `llm_call`, `specialist.start`,
`specialist.finish`, `incident.closed`. Token counts come from the provider's `usage` block and are `0` by
construction in deterministic mode. The timeline and the headline metrics are both derived from this file,
so a claim in a postmortem can always be traced back to a record.

## Quickstart

Linux or WSL2; the scripts are POSIX bash. Everything runs locally, no cloud account.

| Tool | Why | Install / check |
|---|---|---|
| Docker | kind nodes + image builds | Docker Desktop with WSL integration, or `docker.io`; check `docker version` |
| kind | the cluster | `curl -sSLo ~/.local/bin/kind https://kind.sigs.k8s.io/dl/v0.24.0/kind-linux-amd64 && chmod +x ~/.local/bin/kind` |
| kubectl | apply, rollout, fault injection | `snap install kubectl --classic`, or the official binary |
| make, curl, bash | scripts | `sudo apt-get install -y make curl` |
| Python 3.10+ | agents and MCP servers | `python3 --version` |
| pip | host dependencies | see below |

Stock Ubuntu 22.04 ships `python3` **without** `pip`, `venv` or `ensurepip`, and has no `python` alias.
Use whichever of these fits your machine:

```bash
sudo apt-get install -y python3-pip          # normal case
# or, without sudo:
curl -sS https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py && python3 /tmp/get-pip.py --user
```

`make install` and `scripts/mesh.sh` default to `python3`. To use an isolated interpreter, override `PY`:

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt   # needs python3-venv/ensurepip
make demo PY=.venv/bin/python
```

Then:

```bash
make install                       # host Python deps (fastapi, uvicorn, httpx, mcp, pyyaml)
cp .env.example .env               # optional; leave LLM_* empty to run deterministically
make demo                          # kind + apps + Prometheus + mesh + one injected fault
make demo DEMO_ARGS="--scenario slow-dependency"
make eval                          # all three scenarios -> results.md
make reset                         # back to a healthy baseline
make down                          # stop the mesh, delete the cluster
```

`make demo` is `up` + `mesh` + `scripts/demo.py`, and every step is idempotent, so re-running it is safe.
Configuration lives in `config/mesh.yaml` (ports, namespace, Prometheus URL) and `config/scenarios.yaml`
(faults, alert payloads, expected root causes, required evidence terms).

Total first run: roughly 4-6 minutes, dominated by pulling the kind node image and building the two app
images. Later runs reuse both.

### LLM configuration

Any OpenAI-compatible endpoint works; the client appends `/chat/completions` to `LLM_BASE_URL`. Put the
settings in `.env` (gitignored): `LLM_BASE_URL`, `LLM_MODEL`, and `LLM_API_KEY` with the credential itself
read from your secret store rather than typed into a tracked file.

With all three set, specialists get one hypothesis-review call each and the commander gets a review call
plus a postmortem-narrative call; token counts appear in the audit log and in `results.md`. With them unset,
the same flow runs on the deterministic rule engine and every token count is 0. This is a deliberate choice:
the eval must be reproducible, and a demo that needs a paid endpoint is a demo that fails on a plane.

## What `make demo` proves

It exits non-zero unless all of these hold, and prints each check:

| Check | Assertion |
|---|---|
| root cause | returned `root_cause_key` equals the injected fault's expected key |
| evidence terms | the postmortem contains the load-bearing evidence (config key, kill reason, latency knob) |
| tool budget | at least 12 read-only MCP calls were made - a guess with no investigation fails |
| timeline | `timeline.md` exists and is non-trivial |
| postmortem | `postmortem.md` exists and is a real document |

Real output from the verification run (2026-11-01):

```
==> scenario `oom-kill`: Container OOMKilled by a worker memory setting above its limit
==> injected `oom-kill` at 2026-10-31T19:30:13Z
    deployment/checkout-api: CHECKOUT_WORKER_MEMORY_MB=512 against a 192Mi limit

==> symptom visible: oom-killed (exit 137)
    last_terminated=['Error'] exit=[137]

==> alert -> commander: CheckoutApiRestarting (critical)

incident report
    id           inc-20261031-193022
    root cause   oom_kill - Container exceeded its memory limit and was OOMKilled
    confidence   0.85 (rule: hard_container_evidence)
    duration     3.1 s
    specialists  {'kubernetes': ['oom_kill'], 'metrics': ['healthy']}

audit-derived metrics
    tool calls             20 across 8 distinct tools
    mean tool latency      170.2 ms (p95 383.9 ms)
    diagnosis wall time    3.1 s

assertions
    [PASS] root cause      expected `oom_kill`, got `oom_kill`
    [PASS] evidence terms  2/2 present in the postmortem
    [PASS] tool budget     20 calls >= 12
    [PASS] timeline        out/incidents/inc-20261031-193022/timeline.md
    [PASS] postmortem      4295 chars

DEMO PASSED: the injected fault was diagnosed and documented end to end.
```

`metrics: ['healthy']` is not a bug: by the time the metrics specialist queried, the container had already
restarted and was serving traffic again, so its snapshot looked clean. The Kubernetes evidence is what
carries the diagnosis, which is exactly what the merge rules encode.

## Eval

`make eval` runs all three scenarios from a clean baseline, scores them, and rewrites `results.md`
(table of scenario, injected fault, expected vs diagnosed root cause, RCA score, evidence checks, tool
calls, time to diagnosis, plus per-scenario evidence). Exit code is non-zero if any scenario fails.

Measured on 2026-11-01: **3/3** root causes correct, mean 2.8 s to diagnosis, ~20 read-only tool calls per
incident, mean tool latency 159 ms.

## Repository map

| Path | Purpose |
|---|---|
| `kind/cluster.yaml` | single-node kind cluster |
| `deploy/10-apps.yaml` | checkout-api, payments-api, loadgen, ConfigMaps |
| `deploy/20-prometheus.yaml` | Prometheus + RBAC (pods, nodes/proxy, cadvisor) |
| `services/*` | the two FastAPI services and their Dockerfiles |
| `mcp_servers/k8s_readonly.py` | MCP server: pods, describe, events, logs, deployments, configmaps |
| `mcp_servers/prometheus.py` | MCP server: instant/range PromQL, scrape targets |
| `mcp_servers/common.py` | read-only guard, kubectl runner, masking |
| `mesh/a2a.py` | agent cards, JSON-RPC task server/client |
| `mesh/diagnosis.py` | deterministic rules, merge, explain |
| `mesh/postmortem.py` | timeline + postmortem rendering |
| `mesh/audit.py` | JSONL audit writer/reader |
| `mesh/harness.py` | shared demo/eval path and scoring |
| `agents/*` | commander + two specialists (uvicorn servers) |
| `scripts/up.sh`, `mesh.sh`, `down.sh` | cluster and process lifecycle |
| `scripts/demo.py`, `eval.py`, `fault.py` | demo, eval harness, fault CLI |
| `results.md` | generated by `make eval` |

## Design decisions

- **Deterministic rules own the verdict, the LLM owns the prose.** Incident diagnosis is scored, so the part
  that decides must be auditable and stable. Rules read raw evidence, not summaries; the LLM can annotate but
  its key is capped below the hard-evidence threshold.
- **Two specialists, different evidence planes.** Splitting Kubernetes state from metrics is what makes the
  no-restart latency scenario solvable, and it keeps each agent's tool surface small enough to reason about.
- **Read-only enforced in code, not in a prompt.** The MCP layer rejects unknown verbs before spawning a
  process; a prompt injection cannot grant a tool it never had.
- **Host-side agents.** No image rebuild loop while iterating, and the failure being diagnosed stays a real
  cluster failure.
- **No Postgres.** `CHECKOUT_DB_URL` is parsed at startup only; the app never connects. That is enough to make
  a bad config rollout realistic without adding a database to a POC.
- **`kubectl` behind the k8s MCP server.** `describe` and `--previous` logs are exactly what on-call engineers
  read, and using the CLI avoids re-implementing them with a client library.

## What I would do in production

1. **Real alert intake.** Alertmanager webhook with fingerprint dedup and grouping, an incident id minted by
   the receiver, and no `injected_at`/`fault_kind` hints in the payload (the demo needs them to draw the
   timeline from the fault; production must discover the onset from metrics).
2. **Move the agents in-cluster.** Deployments with workload identity, one ServiceAccount per agent, MCP
   servers behind NetworkPolicy, and `k8s-readonly` bound to a ClusterRole with `get/list` only.
3. **Authorization and approvals.** Put policy (OPA/Cedar) in front of every MCP tool, scope by namespace and
   label, and require a human-in-the-loop A2A task before any write tool exists. Today there are none; that
   invariant should be enforced by policy, not by absence.
4. **Durable evidence.** Postgres for incidents and action items, object storage for artifacts, audit log
   shipped to append-only storage (S3 Object Lock) with schema validation and a retention policy.
5. **Change awareness.** Feed CI/CD and GitOps events (ArgoCD, image digests, ConfigMap revisions) into the
   investigation so "what changed" is answered by data rather than by reading the current ConfigMap and
   inferring. That was the weakest step in this POC.
6. **Runbook and history retrieval.** RAG over runbooks and past postmortems so the commander cites a
   procedure and a precedent, with the retrieved document ids in the artifact.
7. **Evals as regression gates.** Replay recorded incidents and score per root-cause class; add masked and
   simultaneous faults, a "no fault" case that must return `healthy`, and a false-positive budget. Gate model
   and prompt changes on the same table that gates code.
8. **Cost and latency control.** Per-agent token budgets, tool-result caching, parallel MCP calls inside a
   specialist, streaming task updates for the human, and a per-incident cost dashboard built from the audit
   log (already the data source here).
9. **Failure handling.** Timeouts and retries per delegation, partial-result merging when one specialist
   fails, idempotent task ids, and a dead-letter queue for tasks that never complete.
10. **Human workflow.** Postmortem as a PR against the docs repo with review and an action-item tracker,
    blameless checklist enforced by template, and a monthly review of diagnosis precision/recall against
    what the on-call engineer actually concluded.
11. **Multi-cluster and SLOs.** Select the cluster and service from the alert labels, page on SLO burn rate
    instead of static thresholds, and attach the burn-rate curve to the incident.

## Resume bullets

Placeholders are filled from what the demo actually prints - do not quote numbers you have not observed.

- Built a three-agent incident-response mesh (A2A delegation, MCP tool access, kind cluster) that diagnosed
  injected Kubernetes faults end to end in **{{diagnosis_seconds}} s** using **{{tool_calls}}** read-only
  tool calls per incident, replacing a manual triage loop.
- Reached **{{rca_accuracy}}** root-cause accuracy across three fault classes - bad config causing
  CrashLoopBackOff, OOMKill, and a slow dependency with zero restarts - with a reproducible eval harness
  (`make eval`) that scores diagnosis against the injected ground truth.
- Instrumented 100% of delegations and MCP tool calls into a JSONL audit log with per-call latency, tokens
  and outcome (mean **{{mean_tool_latency_ms}} ms**, p95 **{{p95_tool_latency_ms}} ms**), enabling
  per-incident cost and latency attribution.
- Automated postmortem drafting: every alert now produces a timeline plus a blameless postmortem
  (**{{postmortem_chars}}** characters) in which each claim cites a tool result, cutting alert-to-draft time
  from tens of minutes to **{{diagnosis_seconds}} s** of agent runtime.

Where each number comes from: `diagnosis_seconds` and `tool_calls` from the demo's `incident report` and
`audit-derived metrics` blocks; `mean_tool_latency_ms`/`p95_tool_latency_ms` from the same block;
`rca_accuracy` from the `make eval` header; `postmortem_chars` from the assertions block.

Measured on the 2026-11-01 verification run (usable as-is, re-measure on your own machine): diagnosis 3.1 s,
20 tool calls, mean tool latency 170 ms (p95 384 ms), root cause 3/3, postmortem 4295 characters.

## Limitations

- Single-node kind, one replica per service, 4 rps synthetic load: this measures the diagnosis loop, not
  production scale.
- A2A is a subset: no streaming, no push notifications, no auth between agents. Production needs mTLS or
  OAuth2 and signed cards.
- `CrashLoopBackOff` takes a couple of minutes to appear because of kubelet backoff; the harness waits up to
  240 s for it, which dominates that scenario's wall time.
- The deterministic rules are tuned to these three signatures. A fourth fault class needs a rule, not just a
  prompt - which is the point, but it is also a maintenance cost.
- Prometheus keeps 2h of data in an `emptyDir`, so evidence does not survive a pod restart.
- OOM detection depends on the exit code because kind's kubelet (cgroup v2) reports `Error`/137 instead of
  `OOMKilled` and `container_oom_events_total` stays 0. A container killed by something else with signal 9
  would be indistinguishable without the memory setting, which is why that setting is part of the evidence.
- The scripts use bash's `/dev/tcp` for port readiness, so they need bash (WSL2 or Linux), not `sh`.
