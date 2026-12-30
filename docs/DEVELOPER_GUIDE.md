# Developer Guide — calling the ARI agents over A2A

Each agent kind on this codebase is its own A2A server deployment with
its own base URL and Agent Card: the **on-call agent** (§1–§8 below —
clones a repo, fixes it, opens a PR), the **Kubernetes agent** (§10 —
checks Pod health, and proposes and, once approved, applies scaling and
CPU/memory changes), and the **Jenkins agent** (§9 — reads/diagnoses a
Jenkins job or build, proposes and, once confirmed, executes a change).
All are genuine
[A2A (Agent2Agent) protocol](https://a2a-protocol.org) servers, built on
the official [`a2a-sdk`](https://pypi.org/project/a2a-sdk/) (a Linux
Foundation project), serving both the **JSON-RPC** and **REST/HTTP+JSON**
transports the spec defines (gRPC is a deliberate, separate follow-up —
see `docs/design.md` §2), and everything about §1–§8 (discovery, auth,
`message/send`, the three response patterns, cancellation, errors)
applies identically to the Jenkins and Kubernetes agents — only the
Agent Card content and the config `DataPart` shape differ, which §9 and
§10 cover.

Everything below for the on-call agent is verified against a real running
instance, not just read off the spec — exact request/response bodies are
copied from real captured traffic, not hand-written. The Jenkins agent is
verified end to end against a real production Jenkins as well (see
`docs/MEMORY.md`, 2026-09-30 and 2026-10-08): reading, diagnosing a failed
build, and both `trigger_build` and `stop_build` through the confirmation
gate, on a root-level and on a folder-nested job.

If you already have an A2A client library, you can likely skip straight to
[§5 Config `DataPart` shape](#5-this-agents-config-datapart-shape) — that's
the one thing specific to *this* agent; everything else is standard A2A.

## 1. Discovering the agent

```
GET /.well-known/agent-card.json
```

No auth required (per A2A convention — this is how a caller learns *how* to
authenticate everything else). Real response:

```json
{
  "name": "ARI On-Call Agent",
  "description": "On-call agent that takes an incident/prompt plus repo + LLM config, analyzes the problem in an isolated sandbox using opencode, generates and verifies a fix, and opens a pull request. Every request is independent and self-contained.",
  "supportedInterfaces": [
    { "url": "https://ari-oncall-agent.internal.example.com", "protocolBinding": "JSONRPC", "protocolVersion": "1.0" },
    { "url": "https://ari-oncall-agent.internal.example.com", "protocolBinding": "HTTP+JSON", "protocolVersion": "1.0" }
  ],
  "capabilities": { "streaming": false, "pushNotifications": true },
  "securitySchemes": {
    "apiKeyAuth": { "apiKeySecurityScheme": { "location": "header", "name": "x-api-key" } }
  },
  "securityRequirements": [{ "schemes": { "apiKeyAuth": {} } }],
  "skills": [{ "id": "code_analysis_fix", "name": "Code Analysis & Fix", "...": "..." }]
}
```

Both transports are served at the **same base URL** — the JSON-RPC endpoint
is `POST <url>/`, the REST endpoints are `<url>/message:send`,
`<url>/tasks/{id}`, etc. (see below).

## 2. Authentication

Every call except the Agent Card and `/healthz` needs two headers:

| Header | Value |
|---|---|
| `x-api-key` | one of this deployment's `AGENT_API_KEYS` |
| `A2A-Version` | `1.0` |

**The `A2A-Version` header is not optional in practice.** If it's missing,
the SDK's own version-negotiation logic assumes you meant an older draft
(`0.3`) and rejects the request with a version-mismatch error — this tripped
us up while building this integration (see `docs/MEMORY.md`), so it's called
out here explicitly rather than left to be discovered the hard way.

Missing/invalid `x-api-key` → `401`. Missing/wrong `A2A-Version` → a `400`
with a structured A2A error body (shown in §7).

## 3. Sending a message — the one operation that does everything

There's a single operation, `message/send` (`SendMessage` in JSON-RPC/gRPC
terms), for everything this agent does — asking it a question, asking it to
fix a bug, asking it to add a feature. What differs is `configuration.
return_immediately` and, optionally, a push-notification config — not a
different endpoint.

### REST

```
POST /message:send
```

```json
{
  "message": {
    "message_id": "0e6d9c9e-2f1c-4b8b-9b8a-2f5a2d6b6b1a",
    "role": "ROLE_USER",
    "parts": [
      { "text": "What is a race condition, in one sentence?" },
      { "data": { "repo": {"url": "https://github.com/octocat/Hello-World"}, "llm": {"provider": "openai", "api_key": "sk-...", "model": "gpt-4o-mini"} } }
    ]
  }
}
```

`message_id` is required (any unique string — a UUID is the obvious
choice). The prompt is a plain `TextPart`; this agent's own config (repo,
LLM, options) rides alongside it as a `DataPart` — see §5.

### JSON-RPC

Same payload, wrapped:

```
POST /
```
```json
{ "jsonrpc": "2.0", "id": "1", "method": "SendMessage", "params": { "message": { "...": "as above" } } }
```

### Pattern A — blocking (what a "chat" call used to be)

Omit `configuration` (or leave `return_immediately` unset/`false`). The HTTP
response doesn't come back until the `Task` reaches a terminal state. Real
captured response for the example above:

```json
{
  "task": {
    "id": "d2902fbe-8e8c-4973-aaca-715d582843dd",
    "contextId": "4c8dcaa9-fdf2-474f-812c-4f22ea9172cd",
    "status": {
      "state": "TASK_STATE_COMPLETED",
      "message": {
        "messageId": "25dd27c0-2de6-485b-866d-8c32982ae352",
        "role": "ROLE_AGENT",
        "parts": [
          { "text": "A race condition is a situation in programming where the outcome of a process depends on the sequence or timing of uncontrollable events..." }
        ]
      },
      "timestamp": "2026-09-15T22:45:09.215415Z"
    }
  }
}
```

That took about 2–3 seconds for a plain question with no repo work. A full
analyze→fix→verify→publish run takes several minutes — for those, use
pattern B or C instead of blocking.

### Pattern B — non-blocking + polling (what a "task" call used to be)

Add `"configuration": {"return_immediately": true}`. The response comes back
in well under a second, with the task in `TASK_STATE_SUBMITTED`:

```json
{ "task": { "id": "4bffcf4a-38c9-4493-b2ad-54e2a9b1b94f", "contextId": "73b0eff4-...", "status": { "state": "TASK_STATE_SUBMITTED" } } }
```

Poll it:

```
GET /tasks/{id}
```

```json
{ "id": "4bffcf4a-...", "contextId": "73b0eff4-...", "status": { "state": "TASK_STATE_WORKING" } }
```

...and again once it's done — same shape as the blocking response above,
just fetched separately. `TASK_STATE_FAILED` and a message explaining why
show up here too if the pipeline gave up.

### Pattern C — non-blocking + push notification webhook

Same as B, but also register where to deliver updates — either inline on
the same request:

```json
{
  "message": { "...": "as above" },
  "configuration": {
    "return_immediately": true,
    "task_push_notification_config": { "url": "https://your-service.example.com/webhook" }
  }
}
```

...or separately, any time, via `POST /tasks/{id}/pushNotificationConfigs`
(useful if you only decide you want a webhook after the task's already
running). Either way, **the SDK delivers these itself** — this agent's own
code never POSTs a webhook. It's also more granular than you might expect:
real captured deliveries for one request were three separate POSTs, as the
task moved through its lifecycle:

```jsonc
// POST 1, immediately
{ "task": { "id": "02105b8f-...", "contextId": "3aa84f49-...", "status": { "state": "TASK_STATE_SUBMITTED" } } }

// POST 2, a moment later
{ "statusUpdate": { "taskId": "02105b8f-...", "contextId": "3aa84f49-...", "status": { "state": "TASK_STATE_WORKING", "timestamp": "..." } } }

// POST 3, when done
{ "statusUpdate": { "taskId": "02105b8f-...", "contextId": "3aa84f49-...", "status": { "state": "TASK_STATE_COMPLETED", "message": { "role": "ROLE_AGENT", "parts": [{ "text": "..." }] }, "timestamp": "..." } } }
```

## 4. What you get back for a real fix

For a request that actually touches a repo, the completed `Task` carries
`artifacts` in addition to the final message — the root cause (if analysis
ran) and the PR link (if one was opened), as structured `DataPart`s, not
just embedded in the text:

```json
{
  "status": { "state": "TASK_STATE_COMPLETED", "message": { "parts": [{ "text": "Fixed the WaitGroup race and opened PR #1..." }] } },
  "artifacts": [
    { "name": "root_cause", "parts": [{ "data": { "summary": "...", "evidence": [] } }] },
    { "name": "pull_request", "parts": [{ "data": { "url": "https://github.com/neyaadeez/go-script/pull/2", "branch": "ari/fix-hosts-scan-portability" } }] }
  ]
}
```

## 5. This agent's config `DataPart` shape

Everything this agent needs beyond the prompt — LLM credentials, repo
location/credentials, dynamic options — travels as a `DataPart` alongside
the prompt's `TextPart`. This is *not* part of the A2A spec itself; it's this
agent's own contract for what it expects inside one `DataPart`.

```jsonc
{
  "repo": {
    "url": "https://github.com/org/repo",
    "ref": "main",             // optional, default "main" — branch to check out
    "pat": "ghp_...",           // optional — HTTPS PAT for a private repo / opening a PR
    "ssh_key": "-----BEGIN..."  // optional, alternative to pat
  },
  "llm": {
    "provider": "openai",       // or "anthropic"
    "api_key": "sk-...",
    "model": "gpt-5-mini",
    "base_url": null            // optional override
  },
  "incident": {                 // optional — appended to the pull request description as a footer link
    "link": "https://<insightfinder-host>/ui/global/systemrootcause?..."
  },
  "options": {
    "skip_tests": true          // free-form — the planner reads whatever you put here
  },
  "system_prompt": null,        // optional override of the planner/executor's default system prompt
  "trace": {                    // optional — see "Tracing" below
    "traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
    "trace_project": "acme-MCP-Anthropic-claude-x-claude-x-LLM",
    "trace_system": "acme-MCP-Anthropic-claude-x-claude-x",
    "trace_admin_user": "acme-admin",
    "trace_admin_user_license": "...",
    "session_id": "...",        // optional
    "username": "alice"         // optional — the end user
  }
}
```


**Tracing.** With a `trace` block, this agent sends OpenTelemetry spans for
the run into *your* InsightFinder trace project, as children of the span
named by `traceparent` (W3C format). It sends them to the trace server set by
its own `TRACE_SERVER_URL`. The field names are mcp-service's handshake
(`ChatDto`) ones. `trace_project`, `trace_admin_user` and
`trace_admin_user_license` are required; with any of them missing, or with no
`TRACE_SERVER_URL` on the deployment, the request runs untraced. Tracing
never fails a request. The license is masked in Temporal history like
`api_key`.

The spans, all carrying the `x-username` / `x-trace-project` /
`x-licensekey` attributes the trace server routes on:

```text
<your span from traceparent>
  └ a2a-task:<agent kind>         this task; ended at once, so a pod restart cannot orphan the rest
      ├ plan_task                 plan.steps
      │   └ llm:<provider>/<model>       gen_ai.* + chat.*_tokens
      ├ capability:<name>         one per attempt (temporal.attempt), failed steps marked ERROR
      │   └ opencode:<agent>      one per opencode call, timed by opencode's own events
      │       └ llm:<provider>/<model>   one per model turn, tokens from step_finish
      │           └ tool:<name>          tool.args (locations only), tool.result_size, status
      └ a2a-task-result           agent.status, agent.result, agent.artifact.<name>.url,
                                  agent.respond_error (respond out of attempts)
                                  (recorded by the worker's last step, so it survives an API restart)
```

Prompts and completions are cut to 4000 characters. A tool's output is
never recorded, only its size, and of its arguments only the ones that name
a location (`filePath`, `path`, `pattern`, ...) are kept; the rest (a
`write`'s content, a `bash` command) appear as their length. All of those are
your repository's contents or may hold a credential. No span sets `chat.id`,
`chat.prompt` or `chat.response`: the trace server rewrites the span id of a
span carrying `chat.id`, and treats a span with a prompt/response pair as a
user conversation turn. All span text (prompts, completions, results,
errors) has keys, tokens and URL credentials masked, long hex strings such
as commit SHAs included: a completion can quote a file the agent read, and
`opencode.json` holds the LLM key. A failed tool keeps only the first line
of its error.

`TRACE_SERVER_URL` with `https://` is exported over TLS; `http://` or no
scheme, in plaintext. It may hold several addresses separated by commas;
every span is then sent to each of them. An agent that callers in more than
one environment reach lists each environment's trace server, for example
`http://traceserver-llm-labs.traceserver.svc.cluster.local:4618,https://stg-traceserver-llm-labs.insightfinder.com:443`.
A trace server forwards a trace only to its own InsightFinder, so the one
whose InsightFinder does not know the caller's license rejects that copy
and the caller's own environment keeps the whole trace.

Every span's resource carries `environment`, the deployment's `ENVIRONMENT`
(`test`, `stg`, `prod`; `unknown-env` when unset), the same key mcp-service
sets on its own spans. In a trace that crosses environments it tells which
environment's agent ran the task.

To check a deployment end to end, `scripts/trace_e2e.py` plays the caller:
it records `chat-prompt-response` and `agent:<name>` on the trace server
the way mcp-service does, sends one task with that span in its `trace`
block, and checks the trace in Jaeger. A made-up traceparent alone is not
enough: the trace server forwards only a trace whose root has no parent,
so without the caller's spans the trace stays in Jaeger and never reaches
InsightFinder.

**What the caller (mcp-service) has to send.** Inside its `agent:<name>`
span for the call, copy `chat_input`'s `trace_project`, `trace_system`,
`trace_admin_user`, `trace_admin_user_license`, `session_id` and `username`
into `data["trace"]`, and set `traceparent` to the current span's (its
`app/trace/Propagation.py:traceparent_of(trace.get_current_span())`). Every
`request_data_factory` runs inside that span already, so one shared helper
called by each factory is enough.

**Prompts are read dynamically, including branch names.** "Check the repo
in the `dev` branch, fix the memory leak, and raise a PR against `staging`"
correctly produces a plan that checks out `dev` and opens the PR against
`staging` — you don't need separate fields for this; just say it in the
prompt. See `docs/design.md` §7 for how that's implemented.

**Multi-turn conversations**: send follow-up messages with the same
`context_id` (and, to continue the same task rather than start a new one,
the same `task_id`) — this agent has no database, but the SDK's in-memory
task store gives you history within that task's lifetime. Don't rely on
this surviving a restart of the agent process.

## 6. Cancelling a task

```
POST /tasks/{id}:cancel
```

Cancels the underlying Temporal workflow and marks the task
`TASK_STATE_CANCELED`.

## 7. Errors

Structured, per the A2A error schema, e.g. a missing `A2A-Version` header:

```json
{
  "error": {
    "code": 400,
    "status": "FAILED_PRECONDITION",
    "message": "A2A version '0.3' is not supported by this handler. Expected version '1.0'.",
    "details": [{ "@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "VERSION_NOT_SUPPORTED", "domain": "a2a-protocol.org" }]
  }
}
```

## 8. Sample client

A complete, runnable example is at
[`docs/examples/sample_client.py`](examples/sample_client.py) — fetches the
agent card, and demonstrates all three patterns from §3 using plain `httpx`
(no A2A-specific client library required; the official `a2a-sdk` also ships
a `a2a.client` package if you'd rather use that — see the comment at the top
of the sample for the equivalent).

```bash
pip install httpx
OPENAI_API_KEY=sk-... python docs/examples/sample_client.py chat
OPENAI_API_KEY=sk-... GITHUB_PAT=ghp_... python docs/examples/sample_client.py task-poll
OPENAI_API_KEY=sk-... GITHUB_PAT=ghp_... python docs/examples/sample_client.py task-webhook
```

The Jenkins agent has its own sibling example,
[`docs/examples/jenkins_sample_client.py`](examples/jenkins_sample_client.py)
— see §9.

## 9. The Jenkins agent

A separate deployment, own base URL, own Agent Card (`skills[0].id ==
"jenkins_read_diagnose_act"`) — but the same `message/send` operation and
the same three response patterns as §3. Only the config `DataPart` shape
differs.

### Config `DataPart` shape

```jsonc
{
  "jenkins": {
    "base_url": "https://jenkins.example.com",
    "auth": {
      "type": "api_token",        // or "bearer", "basic"
      "user": "svc-ari-jenkins",  // required for api_token/basic
      "token": "..."
    },
    "verify_tls": true,
    "ca_bundle": null,             // optional — PEM content (not a path), for a private/internal CA
    "allow_mutations": true        // design intent only today — not yet enforced in code, see docs/design.md §8
  },
  "llm": {
    "provider": "anthropic",
    "api_key": "sk-ant-...",
    "model": "claude-sonnet-5"
  }
}
```

Jenkins connection details are per-request, exactly like the on-call
agent's `repo` block — never deployment-level config. This is deliberate:
this agent stores no credentials between requests.

### Reading vs. diagnosing vs. changing something

A plain status/history question ("how's the checkout-service deploy
job doing?") runs `resolve_target` → `inspect` and answers directly — no
confirmation needed, nothing mutates. A failure question ("why has the
nightly build been red since Tuesday?") runs `resolve_target` →
`diagnose` instead, and the final message includes the diagnosed cause
with evidence (failing step, first real error line), not just a
pass/fail restatement.

A requested **change** ("deploy checkout-service to staging", "stop that
build") never executes on the first turn. It runs `resolve_target` →
`propose_action`, which resolves the job and every parameter but calls
nothing mutating (`propose_action`'s opencode agent has every mutating
Jenkins tool denied outright — see `docs/design.md` §5b), and the Task
carries a `pending_action` artifact:

```json
{
  "artifacts": [
    {
      "name": "pending_action",
      "parts": [{ "data": {
        "id": "b2c1...",
        "action": "trigger_build",
        "job": "deploy/checkout-service",
        "parameters": { "ENV": "staging" },
        "reasoning": "ENV defaults to \"production\"; user asked for staging explicitly",
        "jenkins_url": "https://jenkins.example.com",
        "created_at": "2026-09-18T22:00:00+00:00"
      }}]
    }
  ]
}
```

**Confirming is the same for both actions** — `trigger_build` and
`stop_build` alike (see `docs/design.md` §5b for the full three-layer
gate):

- **A hard gate, not a chat reply.** The Task's status is genuinely
  `TASK_STATE_INPUT_REQUIRED` (not `COMPLETED`). See
  [`docs/INPUT_REQUIRED_INTEGRATION.md`](INPUT_REQUIRED_INTEGRATION.md)
  for the full integration contract (detecting it across all three
  response patterns, edge cases, a runnable snippet); summary: send a
  follow-up `message/send` on the **same `task_id`** whose config
  `DataPart` carries a structured field instead of free text:
  ```json
  { "confirm_pending_action": { "id": "b2c1..." } }
  ```
  This id must match a `pending_action` artifact already on that exact
  task — the server resolves it deterministically from the task's own
  history, never from an LLM's reading of a "yes." A wrong/stale/unknown
  id fails clearly rather than silently doing nothing. There is no
  free-text way to confirm either action — a plain "yes, go ahead" on its
  own does not execute anything.
- **Staleness applies either way.** A confirmation more than 30 minutes
  after the proposal is rejected; ask for the action again and confirm
  the fresh proposal.

Once genuinely confirmed, `execute_action` runs and the Task's status
returns to a normal terminal state, carrying an `action_result` artifact
instead. Stopping a build goes through a direct REST call under the hood,
not opencode — see `docs/design.md` §5b for why (no stop/cancel tool
exists in the real plugin, confirmed live).

### Sample client

[`docs/examples/jenkins_sample_client.py`](examples/jenkins_sample_client.py)
demonstrates the read/diagnose/propose flow (agent-card, a status
question, a failure diagnosis, and a change proposal) — deliberately does
**not** include a mode that confirms and executes an action, consistent
with this codebase's general posture of never wiring an automatic
confirm-and-mutate path in example/test code.

```bash
pip install httpx
JENKINS_BASE_URL=https://jenkins.example.com JENKINS_USER=... JENKINS_TOKEN=... \
  ANTHROPIC_API_KEY=sk-ant-... python docs/examples/jenkins_sample_client.py propose
```

## 10. The Kubernetes agent (`k8s` kind)

A separate deployment with its own base URL and Agent Card
(`skills[0].id == "kubernetes_ops"`, name "Kubernetes Health & Scaling"),
using the same `message/send` operation and response patterns as §3. It
acts on **the cluster it runs in**, with its worker's own ServiceAccount —
a request never carries cluster credentials.

### What it does

- **Health checks** (read-only, never paused): Pod-level findings for a
  Deployment, StatefulSet, DaemonSet, CronJob, node, a namespace or the
  whole cluster — crash loops with the previous container's termination
  reason and what killed it (OOMKilled, a startup or liveness probe),
  image pull failures, unschedulable pods, restarts, warning events, usage
  near limits — plus the gaps it could not check. Events are read by rule
  (`tools/event_context.py`): what a scheduler or kubelet wording means
  (`context`, `scheduling`), and events that are over (pod or node gone, a
  pod's start-up events once it is ready) go to `settled_events`; a scale-up
  still starting or waiting for a Cluster Autoscaler node is `info`, not a
  fault. Artifact: `health_report`.
- **Listings** (read-only): any readable kind as a table, filtered,
  sorted and capped in code. Artifact: `query_result`.
- **Changes**, always proposed first and applied only after approval, to
  Deployments (StatefulSets, DaemonSets, CronJobs and nodes are read only;
  protected namespaces and workloads are never changed, see
  docs/K8S_AGENT_INTERFACE.md), plus growing a StatefulSet's claim-template
  PVC (`expand_pvc`):
  - replica count of a Deployment that no autoscaler manages;
  - min and/or max of the KEDA ScaledObject or HPA that manages a
    Deployment — **only when the request names the autoscaler and the
    values** (a plain "scale X to 5" on a managed Deployment is refused,
    with its current min/max);
  - CPU and/or memory requests/limits of one container — **only the fields
    the request states values for** — in the template or in place on one
    running pod;
  - more time for a container to start (`set_startup_probe`), with the
    time stated in the request;
  - without a stated number, and only when the request's own words ask for
    it (decided in code): a rolling restart, deleting one pod (never the
    only ready one). Full list:
    docs/K8S_AGENT_INTERFACE.md, "Action names".

  Never below 1 replica. Targets above `options.high_replica_threshold`
  (default 30) are proposed with `risk_tier: critical`. CPU/memory values
  above what one eligible node can give the container (allocatable minus
  DaemonSet requests, minus `options.node_headroom_ratio`, default 20%,
  minus the requests of the pod's other containers; CPU and memory taken
  from the same node, since the pod has to fit on one) are **clamped**,
  and the proposal lists `requested -> applied`. A new pod larger than
  every eligible node is a `high` risk: adding nodes of the current
  instance types cannot run it.

### Config `DataPart` shape

```json
{
  "llm": {"provider": "anthropic", "api_key": "...", "model": "..."},
  "options": {
    "namespace": "shop",
    "high_replica_threshold": 30,
    "node_headroom_ratio": 0.2,
    "include_logs": true,
    "proposal_max_age_hours": 24
  }
}
```

`src/k8s_agent/schemas.py` documents the same shape. The optional `trace`
block of §5 works the same way here. This kind has no opencode, so its spans
are `a2a-task:k8s`, `plan_task`, one `capability:<name>` per step (`check_health`,
`propose_change`, ...) and the `llm:` calls inside them.

### The approval round trip

1. `message/send` "scale checkout to 5 replicas" → the task ends in
   `TASK_STATE_INPUT_REQUIRED` with a `pending_action` artifact: `id`,
   `action` (`scale_replicas` | `set_autoscaler_bounds` | `set_resources` |
   `resize_pod` | `restart_rollout` | `delete_pod` | `expand_pvc` | `set_startup_probe`, see
   docs/K8S_AGENT_INTERFACE.md; a restart or pod delete, which takes no
   stated number, is proposed only when the request's own words ask for it;
   `expand_pvc` grows only a StatefulSet's claim-template PVC, to a size
   read from the request by code),
   `action_name` (the line an approval email shows), `before`/`after`,
   `clamped`, `risk_tier`, `risks`, `capacity_outlook`, the server-side
   `dry_run` result, `drift_notice`, `persistence`, and a `snapshot` of
   the target at proposal time.
2. Approve: a second `message/send` with the same `task_id`/`context_id`
   whose config `DataPart` repeats `llm` and adds
   `"confirm_pending_action": {"id": "<pending_action.id>"}`. Decline:
   `POST /tasks/{id}:cancel`.
3. The agent re-reads the target; if anything the change depends on
   changed since the proposal (the object deleted and made again, its
   replicas or the container's resources changed by someone else (for a
   scale-up, any container's CPU/memory), an
   autoscaler added or changed, a rollout since a proposed restart, a
   PVC's size or StorageClass, ...) it refuses and nothing is applied,
   unless the target already holds the approved values (a retried step
   whose first attempt wrote them, as its field manager's ownership of
   the fields shows), in which case it skips the write and verifies
   (`applied.changed_since_proposal` lists what differed). A
   proposal older than `options.proposal_max_age_hours` (default 24, from
   the approving request's config; 0 turns it off) is refused the same
   way. It writes at most once and
   verifies from cluster state; new pods must also stay up without a
   restart for 45 s after the rollout looks done. A
   `ProgressDeadlineExceeded` left over from a rollout that was already
   stuck before the change is not this change's verdict. An autoscaler
   change is verified by the Deployment moving inside the new bounds and
   the autoscaler still holding them afterwards. Artifact
   `action_result` carries `ran: true` (every result means the change is
   in place) and `status`, one of `succeeded`, `in_progress` (the rollout
   outlived the wait window — not a failure), `new_pods_failing`,
   `rollout_failed`, `unschedulable` (with
   `verification.scheduling.cause`: `node_provisioning_failed` when
   Cluster Autoscaler could not add a node for these pods, e.g. an EC2
   quota; `autoscaler_cannot_help`; or `failed_scheduling`), `reverted`
   (the approved value was put back while or after it was verified —
   replicas, resources or the autoscaler's bounds —
   e.g. by a GitOps reconcile, a Helm upgrade or image automation), or
   `verification_unavailable` (applied, but the rollout could not be
   checked). A deleted pod is verified by its replacement: the old uid
   gone and a new pod ready and stable. Every value in a proposal must
   be stated in the quote the model extracted it from ("3 replicas"
   cannot back 2024), and a memory value must carry a real unit: `512m`
   (Kubernetes reads it as milli-bytes) or anything under 4Mi is refused.

A request the agent will not act on completes normally with a `refusal`
artifact (`reason`, plus e.g. the autoscaler's current bounds or the
candidate Deployments) — nothing is proposed or changed. A health check
whose target does not match exactly one Deployment (or a namespace, or the
cluster) checks nothing: its `health_report.scope.type` is `unresolved`,
with the `candidates`, rather than a report on the whole namespace.

### Lasting changes

Everything is deployed through Flux, so a direct change is temporary.
`drift_notice` says how long it will last (a Kustomization reverts it at
the next reconcile; a Helm release at its next upgrade, with how often it
has been upgraded lately). `persistence` says where it would have to be
changed in Git — read live from the cluster's own Flux objects
(HelmRelease → Kustomization → source), never assumed, and stamped with
the commit it was read at. The agent never writes to Git.

`persistence` is shaped to be handed to whoever writes the Git change,
including a code agent the on-call coordinator calls next:

- `git` — `host`, `repo_slug` (`owner/repo`), `https_url`, `branch`,
  `commit`, derived from the GitRepository so a caller never parses
  `ssh://git@…` URLs or `main@sha1:…` revisions (None for OCI/Bucket).
- `helmrelease.values_sources` — in Flux's merge order, each with
  `target_path`; `values_precedence` states the rule (later `valuesFrom`
  overrides earlier, inline `spec.values` overrides all).
- `helmrelease.chart_source.url` — where the chart comes from, for looking
  up the values key when no values file sets it yet. Optional: an
  unreadable source sets `read_error` and the chain carries on.
- `ready_to_persist` / `readiness_reason` — false in a proposal; in an
  `action_result`, true only when `status` is `succeeded`.
- `instruction` — the same in one sentence; `changes` — the rendered
  fields, `{object, field, from, to}`, with the applied (clamped) value.
  Values are manifest strings (`"2"`, `"6Gi"`): protobuf would otherwise
  turn a replica count into `2.0` on the way through A2A.

### Deployment

Worker image `ari-k8s-agent-worker` (`Dockerfile.k8s`, no shell tooling),
API image `ari-agent-api` with `AGENT_KIND=k8s`. RBAC:
`docs/examples/k8s-rbac.yaml` (enumerated, no Secrets, no exec, no
create, and no delete except pods). Set `TEMPORAL_PAYLOAD_ENCRYPTION_KEY` so request LLM keys
are encrypted in Temporal history. A temporary test-cluster deployment
and fixtures: `deploy/k8s-agent-e2e/`; live scenarios:
`scripts/k8s_agent_live_test.py`; sample client:
`docs/examples/k8s_sample_client.py`.

## 11. The CVE agent (`cve` kind)

Fixes known vulnerabilities in one manifest of one branch and opens one pull
request for each group of related packages. A scanner decides what is vulnerable; this agent only repairs. The
message text is not used: everything comes from the config `DataPart`.

```json
{
  "repo": {"url": "https://github.com/acme/app", "pat": "<GitHub token>"},
  "llm": {"provider": "anthropic", "api_key": "...", "model": "..."},
  "cve": {
    "repo": "https://github.com/acme/app",
    "branch": "staging",
    "manifest": "pom.xml",
    "cves": [
      {"cve": "CVE-2026-0001", "severity": "HIGH", "package": "io.netty:netty-codec",
       "current_version": "4.1.137.Final", "fixed_version": "4.1.141.Final"}
    ]
  },
  "options": {"require_approval": false},
  "incident": {"link": "https://..."}
}
```

- `cve` is the scan pipeline's event unchanged; fields not shown here
  (`title`, `action_required`, ...) are ignored and never reach a model.
- `cve.kind` (`maven`, `gomod`, `npm`, `pip`, `dockerfile`, `imagejar`) is
  derived from the file name when absent. `imagejar`, a jar installed by a
  Dockerfile, must be given.
- `fixed_version` may list one release per maintained line ("2.21.6, 2.23.1").
- GitHub only, over HTTPS with a token that can read contents, push branches
  and open pull requests.

### What it does

| Step | Model | Outcome |
|---|---|---|
| `triage` | no | Reads the manifest on the branch, on the branches that decide the version, and on every open pull request that names the package |
| `clone_repo` | no | Checks out the branch; refuses if it does not exist |
| `generate_change` | yes | Edits the manifest, then checks versions, artifact family, files touched, ids named and that no other dependency changed; corrected up to twice, otherwise refused |
| `verify` | yes | Compiles; does not run the test suite, which the pull request's CI does |
| `publish_pr` | no | Looks once more for a pull request opened meanwhile, pushes `cve/...`, opens the pull request |

**One pull request, one group.** Packages belong together when they share an
advisory, are a listed family (jackson, netty, ...), or have the same Maven group
or npm scope and the same current or fixed version. The OS packages of an image
are one group. A request with several groups repeats the steps above for each,
most severe first, with a fresh checkout and an opencode session of its own. A
group that fails is reported and the next one still runs; the task fails only
when every attempted group failed. All groups share the run's time limit (50
minutes, `options.pipeline_budget_seconds`), and with `options.require_approval`
the run stops at the first pull request to approve. The reply names the groups it
did not reach; sending the same request again continues with them.

**Which version.** `staging` takes what `test` has, merged or in an open pull
request; `dev`/`main`/`master` takes what `staging` has, then `test`; any other
branch takes production's; `test` takes a version already merged above it. With
none of these, the scanner's fixed version.

**When no pull request is opened.** The branch already has the fix (only a
rebuild is missing); an open pull request already delivers it, whoever opened
it; or no fix is released. An open pull request that leaves the fix incomplete,
or uses another version than the lower branch, does not count, and is named in
the new one. A closed one never blocks a new one. Sending the same findings
again is therefore safe at any time.

A build that fails twice ends the task as failed with no pull request. A build
that cannot finish still opens it, marked as not verified.

### Artifacts

- `pull_request`: `{url, branch}`, the first one opened
- `fixes`: `{groups: [{packages, cves, status, pr, reason, build}]}`, one entry for
  each group that was edited, with `status` one of `opened`, `failed`, `duplicate`,
  `rebuild_only`, `prepared` (`skip_pr`)
- `cve_report`: `{repo, branch, manifest, findings: [{package, cves, status, ...}]}` with
  `status` one of `to_fix`, `already_fixed`, `open_pr`, `no_fix_released`
- `build`: of the last group built, `{status}`, one of `passed`, `failed`, `inconclusive`, `skipped`.
  Absent when nothing was edited or the build step was cut off, so only
  `passed` means the change builds. The reply says the same in words
- `pending_action`, with `options.require_approval`: the task ends in
  `TASK_STATE_INPUT_REQUIRED` with the branch pushed, and is approved exactly
  like the on-call agent's; `approved_pull_request` follows.

### Deployment

Worker image `ari-cve-agent-worker` (`Dockerfile.cve`), API image
`ari-agent-api`, both with `AGENT_KIND=cve`, a Temporal namespace and task queue
of their own (`cve-ari-agent`, `cve-ari-queue`), and the on-call worker's
repo-cache volume and capabilities. Sample client:
`docs/examples/cve_sample_client.py`.
