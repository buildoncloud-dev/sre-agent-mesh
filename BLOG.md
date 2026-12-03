# An incident commander on kind: A2A delegation, MCP tools, and an OOM kill that reported the wrong reason

I built a small incident-response mesh to test one narrow question: given an alert, can a commander agent
delegate to specialists that read a real cluster, and can the answer be scored instead of admired? The
cluster is kind, the tool access goes through MCP, the delegation goes over A2A, and the whole thing runs on
one machine.

## 1. The problem

An incident starts as a symptom — a latency alert, a restart count — and ends as a sentence someone writes in
a channel: what actually broke. The work in between is mostly reading: pod status, events, the previous
container's logs, a few PromQL queries, and then deciding which of those facts explains the others. That
middle step is where agent demos tend to get vague, because a confident paragraph is hard to check and easy
to generate. I wanted a version where the answer could be scored against a fault I injected, so I built the
scoring harness first and the agents second.

## 2. What I built

The cluster is kind with one namespace, `shop`. `checkout-api` is a small FastAPI service that calls
`payments-api` on every checkout; a load generator holds about 4 rps so the latency histograms always have
data. Prometheus scrapes annotated pods every 5 seconds and reads cAdvisor through the kubelet proxy, which
gives me both application metrics and container memory.

Two MCP servers run on the host. `k8s-readonly` on 9101 exposes pods, describe, events, logs, deployments
and configmaps. `prometheus` on 9102 exposes instant queries, range queries and scrape targets. Both are
read-only; section 3 covers how that is enforced rather than requested.

Three A2A agents sit in front of them: the commander on 8081, a Kubernetes specialist on 8082, and a
metrics specialist on 8083. Each serves an agent card at `/.well-known/agent-card.json` and accepts JSON-RPC
`message/send`. The commander reads both cards first, sends both tasks concurrently, and gets back a finding
artifact per specialist: raw facts, hypotheses with a confidence and the evidence behind each, tool-call
count, token usage. Then it merges them and writes `timeline.md` plus `postmortem.md` under
`out/incidents/<id>/`. The timeline is rendered from the JSONL audit log — one record per delegation, tool
call and LLM call, with latency — plus the namespace's Warning events.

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
    CA["checkout-api :8000"]
    PA["payments-api :8000"]
    LG["loadgen ~4 rps"]
    PR["Prometheus<br/>scrape 5s"]
    K8["kube-apiserver + kubelet"]
  end
  ALERT["alert payload"] --> A
  A -- "message/send" --> K
  A -- "message/send" --> M
  K -- "tools/call" --> MK
  M -- "tools/call" --> MP
  MK -- "kubectl get/describe/logs" --> K8
  MP -- "GET /api/v1/query" --> PR
  LG --> CA
  CA --> PA
  PR -- "annotated pods" --> CA
  PR -- "annotated pods" --> PA
  K8 -- "/metrics/cadvisor" --> PR
  A --> DOCS["timeline.md<br/>postmortem.md"]
  A --> AUDIT["out/audit.jsonl"]
```

Three faults can be injected, and they were chosen because they leave different evidence. A malformed
`CHECKOUT_DB_URL` makes the container exit with code 2 and produces a CrashLoopBackOff. A worker memory
setting above the container limit gets the process killed. A latency knob in `payments-api`, re-read from a
mounted ConfigMap on each request, raises p99 to about 1.8 seconds with no restart at all. That third one is
the reason the metrics specialist exists: if your investigation starts from "what restarted", it finds
nothing.

## 3. Three design decisions

### Rules decide, the model annotates

The alternative I rejected is the obvious one: hand the evidence to a model and let it name the root cause.
It demos well and it is less code. But then the eval measures prompt quality rather than the system, a wrong
answer becomes a tuning exercise with no audit trail, and I could never explain to an on-call engineer why
the thing said what it said.

Instead, each specialist converts its raw facts into hypotheses with a confidence and a list of cited facts.
The commander merges with source weights — 1.0 for Kubernetes, 0.95 for metrics — and three ordered rules:
hard container evidence at 0.8 or above wins, then dependency latency at 0.6, then a weighted score. An LLM
can raise a hypothesis or add one, but a key the rules did not produce is capped at 0.7, below the gate that
promotes container evidence.

The cost is real and I would not hide it: the rules are tuned to three signatures. A fourth fault class needs
a new rule, not a new paragraph, which is more work and another thing to review.

### Read-only is enforced in code, not in the prompt

The alternative was a system prompt that says "do not modify anything", plus a read-only kubeconfig. A prompt
is a suggestion, and a ServiceAccount limited to get/list still permits `kubectl exec`, which is a write path
in practice.

So the k8s MCP server can only spawn kubectl with verbs from `get, describe, logs, explain, api-resources,
version`. A denied-token list rejects `apply`, `patch`, `delete`, `exec`, `scale`, `port-forward` and friends
before any subprocess exists. Namespaces must be in an allowlist, and the call is built as an argv list, never
a shell string. The Prometheus server only issues GET against three allowlisted API paths. The tools are
handed to a model, so the boundary has to be code that runs regardless of what the model says.

The cost: adding a tool is a code change and a review, not a prompt edit. That is the point, but it does slow
iteration down.

### Two specialists instead of one generalist

The alternative was a single agent holding all six tools. Fewer moving parts, no cross-agent merge, one card
to maintain. I rejected it because a single agent with both kubectl and PromQL tends to stop at the first
coherent story, and the most common coherent story is "the pod is unhealthy". In the slow-dependency scenario
there is no pod to be unhealthy: zero restarts, zero errors, every pod Ready. Only the metrics plane has
anything to say, and splitting the agents forces that plane to produce a hypothesis of its own.

The cost is disagreement between specialists, which is exactly the merge logic above — and that merge is now
the most delicate code in the repository.

## 4. The failure: an OOM kill that said `Error`

This is the one from the build that I would put in front of anyone considering the same design.

I injected `CHECKOUT_WORKER_MEMORY_MB=512` against a 192Mi limit and waited for the OOM symptom. The harness
waits for a container whose last termination reason is `OOMKilled`. It waited the full 240 seconds and timed
out.

The kill had happened. `lastState.terminated` showed `exitCode: 137` and five restarts, and the logs ended
just after startup with the bloat thread already allocating. But `reason` was `Error`. I checked the cgroup
counter, `container_oom_events_total{namespace="shop",pod=~"checkout-api.*"}`, and it was `0` for that pod. On
this kind node, with containerd, neither the kubelet nor cAdvisor was going to label the kill for me.

Two smaller problems came out of the same investigation. `max_over_time(container_memory_working_set_bytes)`
peaked around 48 MB, because a 5-second scrape can easily miss a kill that takes two seconds. And my
memory-limit query filtered on `container="checkout-api"`, but this cAdvisor reports
`container_spec_memory_limit_bytes` at the pod cgroup level without that label — so the query returned empty,
which read like "no limit configured" rather than "wrong selector". Both of those had been quietly weakening
the evidence I thought I was collecting.

The fix was to stop trusting the label and use the signal that exists: exit code 137 plus a restart count. A
SIGKILL at a memory limit is an OOM kill whatever the reason string says, so the rule now yields `oom_kill`
at 0.85 when the reason is `Error` with code 137, and 0.95 when the kubelet does label it. The evidence line
states the inference instead of hiding it, and the postmortem's root-cause paragraph says "cgroup v2 does not
always label OOM kills". I also dropped the container matcher from the limit query.

The trade-off I accepted: signal 9 is also what a liveness-probe kill looks like. What keeps it honest is
that the memory setting and the limit are both in the evidence and the rationale names them, and the document
says it inferred this. It is a conclusion, not an observation.

## 5. Results

All figures below come from the two verification runs recorded in `results.md` and the README's Status
section. I have not re-run since those were written.

| Scenario | Expected root cause | Diagnosed | Time to diagnosis | Tool calls |
|---|---|---|---|---|
| `bad-config` | `bad_config_crashloop` | `bad_config_crashloop` | 2.97 s | 20 |
| `oom-kill` | `oom_kill` | `oom_kill` | 2.75 s | 20 |
| `slow-dependency` | `slow_dependency` | `slow_dependency` | 2.65 s | 19 |

Three of three correct, mean 2.8 seconds and mean per-tool latency 159 ms across the three scenarios. The
single `make demo` run (the OOM case) reported 3.1 seconds, 20 tool calls, confidence 0.85 and a 4.3 KB
postmortem.

Two things those numbers are not. They are not MTTR: the harness waits for the symptom before sending the
alert — up to the 240-second timeout for the CrashLoopBackOff case, because kubelet backoff dominates — so
the seconds measure delegation, investigation and synthesis, not how long the fault ran before anyone
noticed. And the tool count is a property of a fixed investigation plan rather than a measure of difficulty;
the slow-dependency case used one fewer call because there was no crashed pod to describe.

The run was deterministic: no LLM was configured, so every token count is zero by construction. That is a
deliberate trade for a reproducible eval, not a claim that the model path is free.

## 6. Before running this in production

**Real alert intake, and stop cheating on the timeline.** The demo payload carries `injected_at` and
`fault_kind` so the timeline can start at the fault. A real Alertmanager payload only carries the symptom;
onset would have to come from metrics, and the timeline would start later than it does here.

**Move the agents in-cluster.** One ServiceAccount per agent, MCP servers behind NetworkPolicy, and policy in
front of every tool call, scoped by namespace and label. The read-only guarantee should be enforced by the
platform, not only by my argv allowlist.

**Add a change feed.** The weakest step in the whole investigation is "what changed". Today the specialist
reads the current ConfigMap and infers; GitOps events and image digests would answer it with data.

**Treat the eval as a regression gate.** Replay recorded incidents, score per root-cause class, add a "no
fault" case that must return `healthy`, and keep a false-positive budget. Prompt and model changes should
have to pass the same table that code does.

**Give the evidence somewhere to live.** Postgres for incidents and action items, object storage for
artifacts, audit log to append-only storage with schema validation. A two-hour `emptyDir` Prometheus is fine
for a demo and useless for a review next week.

**Handle partial failure.** Timeouts and retries per delegation, idempotent task ids, and a merge path that
still produces something useful when one specialist never answers. Today a dead specialist yields a finding
with no hypotheses, and the merge quietly degrades. Whether that degradation is acceptable at 3am is
[VERIFY] — I have not tested it under load or with a dead MCP server.

**Page on burn rate, not static thresholds.** This is the change I would expect to matter most for real
incidents, and it is also the one I cannot back with anything in this repo: the demo alerts on fixed
conditions, so any claim about earlier paging is [VERIFY].

## 7. Repository

The project lives at `sre-agent-mesh/` in this workspace: agents, MCP servers, manifests, the fault injector,
the eval harness and `results.md`. There is no public remote configured, so there is no URL to link — that is
a gap to close before publishing this post.
