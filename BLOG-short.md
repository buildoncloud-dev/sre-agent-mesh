# An incident-commander mesh on kind: three agents, two MCP servers, and one OOM kill that wasn't labelled

I built this to answer one question: given only an alert payload, can a commander agent delegate to
specialists over A2A, have them read a real cluster through MCP, and land on the actual root cause — and can
I score that instead of eyeballing a chat transcript? It all runs locally: kind, Docker, no cloud, no paid
endpoint.

## The problem

Fault diagnosis is where agent demos get vague. A model reads some logs, writes a confident paragraph, and
nobody checks whether the evidence supported it. The part I cared about is the middle: which facts each
specialist needs, who resolves disagreement, and what happens when the cluster tells you something that
isn't quite true.

I picked three faults with different evidence shapes and injected them for real. A bad `CHECKOUT_DB_URL`
gives exit code 2 and a CrashLoopBackOff. A worker memory setting above the container limit gives a kill. A
latency knob in the payments service gives p99 at 1.8s with zero restarts. The third is the test that
matters: if your investigation starts from "what restarted", it finds nothing.

The setup: `checkout-api` calls `payments-api`, a load generator holds about 4 rps, and Prometheus scrapes
both apps plus cAdvisor. Two MCP servers expose the read paths — pods, describe, events, logs, deployments,
configmaps, plus instant and range PromQL. Three agents run on the host, on 8081, 8082 and 8083.

## Design decisions and their costs

**I wrote the A2A subset I needed instead of importing an SDK.** Agent card, JSON-RPC `message/send`,
`tasks/get`, artifacts with text and data parts, three task states, roughly 270 lines. The cost is real: no
streaming, no push notifications, no auth between agents, and every card advertises `streaming: false`
because that is the truth. The gain: a wire format I can read in the audit log, and no protocol version to
debug.

**Read-only is enforced in code, not in the prompt.** The k8s server can only spawn kubectl with
`get, describe, logs, explain, api-resources, version`. Anything else — `delete`, `apply`, `patch`, `exec`,
`scale` — is rejected before a subprocess exists, namespaces come from an allowlist, and the call is an argv
list, not a shell string. The Prometheus server only issues GET against three allowlisted paths. The tools
are handed to a model; "please don't write" is not a boundary.

**Rules decide, the model annotates.** Each specialist turns raw evidence into hypotheses with confidence
and cited facts. The commander merges with source weights (1.0 Kubernetes, 0.95 metrics) and three ordered
rules: hard container evidence at 0.8 wins, then dependency latency at 0.6, then a weighted score. An LLM
can raise or add a hypothesis, but a key the rules didn't produce is capped at 0.7 — below the gate. The
eval has to be reproducible, and a prompt cannot be the thing that decides whether an answer is right.

**Two specialists with disjoint evidence.** One agent could have held every tool. Splitting them keeps each
tool surface small and makes the no-restart latency case solvable, at the cost of cross-agent disagreement —
which is exactly the merge logic above.

**`checkout-api` uses a Recreate strategy.** With one replica and a rolling update, the old healthy pod keeps
serving while the new one crash loops, so a bad config rollout produces no outage and the scenario is a lie.
Recreate makes the downtime real, at the price of accepting it on every rollout.

## The failure: an OOM kill that called itself `Error`

I injected `CHECKOUT_WORKER_MEMORY_MB=512` against a 192Mi limit and waited for the OOM symptom. The harness
found nothing labelled `OOMKilled` and timed out.

The container had been killed: `lastState.terminated` showed `exitCode: 137`, five restarts, and logs that
ended just after startup with the bloat thread already allocating. But `reason` was `Error`. I checked the
cgroup counter, `container_oom_events_total{namespace="shop",pod=~"checkout-api.*"}`, and it was `0` for
that pod. On this kind node (cgroup v2, containerd), neither the kubelet nor cAdvisor was going to say "OOM".

Two smaller problems followed. `max_over_time(container_memory_working_set_bytes)` peaked around
48 MB, because a 5s scrape can miss a two-second kill. And my limit query filtered on
`container="checkout-api"`, but this cAdvisor reports `container_spec_memory_limit_bytes` at the pod cgroup
level without that label — so the query returned empty, reading as "no limit configured" rather than "wrong
selector".

The fix was to stop trusting the label and use the signal that exists: exit code 137 plus a restart count. A
SIGKILL at a memory limit is an OOM kill regardless of the reason string, so the rule now yields `oom_kill`
at 0.85 when the reason is `Error`/137 (0.95 when the kubelet does label it), and the evidence line states
the inference instead of hiding it. The root-cause paragraph says "cgroup v2 does not always label OOM
kills". I also dropped the container matcher from the limit query.

The trade-off: signal 9 is also what a liveness probe kill looks like. What keeps it honest is that the
memory setting and the limit are both in the evidence, the rationale names them, and the postmortem says it
inferred this. It is a conclusion, not an observation.

## Results

`make demo` on Ubuntu 22.04 under WSL2, Docker 29.9.2, kind v0.24.0, Python 3.10.12, `mcp` 1.30.0:

- Fault `oom-kill`. Root cause `oom_kill` at confidence 0.85, rule `hard_container_evidence`.
- Diagnosis wall time: **2.97 s**, from alert receipt to `incident.closed`.
- **20** tool calls across 8 distinct MCP tools; mean latency **162.8 ms**, p95 **385.4 ms**.
- A 4,325-character postmortem and a 29-row timeline, rendered from the 30 audit records for that incident.

`make eval`, three scenarios from a clean baseline each time: **3/3** correct, mean 2.8 s, 20/20/19 tool
calls, mean per-tool latency 159 ms.

Those numbers are not MTTR. The harness waits for the symptom before alerting — up to two minutes for
CrashLoopBackOff because of kubelet backoff — so 2.97 s is delegation and synthesis, not how long the fault
ran. The tool count is a property of a fixed plan; per-tool latency is mostly spawning kubectl on one node.

Run to run, the metrics specialist's own hypothesis for the same OOM incident came back `availability_loss`
once and `healthy` another time; the Kubernetes evidence carried it, which is what the merge rules are for.

## What I'd change in production

**Feed it real alerts and stop cheating on the timeline.** The demo payload carries `injected_at` and
`fault_kind` so the timeline can start at the fault. Real Alertmanager payloads carry only the symptom; onset
has to come from metrics.

**Move the agents in-cluster.** One ServiceAccount per agent, MCP servers behind NetworkPolicy, and policy
in front of every tool call, scoped by namespace and label. The read-only guarantee belongs to the platform.

**Add a change feed.** The weakest step in the investigation is "what changed": the specialist reads the
current ConfigMap and infers. GitOps and image-digest events would answer it with data.

**Treat evals as regression gates.** Replay recorded incidents, score per root-cause class, add a "no fault"
case that must return `healthy`, and keep a false-positive budget. Prompt and model changes should pass the
same table that code does.

**Give the evidence somewhere to live.** Postgres for incidents and action items, object storage for
artifacts, audit log to append-only storage. A 2h `emptyDir` Prometheus is fine for a demo, useless for a
review next week.

**Handle partial failure and cost.** Per-agent token budgets, caching, timeouts and retries per delegation,
and a merge path that still produces something useful when one specialist never answers. Today a dead
specialist yields a finding with no hypotheses and the merge silently degrades.
