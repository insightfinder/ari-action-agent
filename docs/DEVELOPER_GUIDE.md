# Developer Guide — calling the ARI agents over A2A

Each agent kind on this codebase is its own A2A server deployment with
its own base URL and Agent Card: the **on-call agent** (§1–§8 below —
clones a repo, fixes it, opens a PR), the **Kubernetes agent** (§10 —
reads anything in its cluster, and proposes and, once approved, applies any
Kubernetes change; its caller contract is docs/K8S_AGENT_INTERFACE.md), and the **Jenkins agent** (§9 — reads/diagnoses a
Jenkins job or build, proposes and, once confirmed, executes a change).
All are genuine
[A2A (Agent2Agent) protocol](https://a2a-protocol.org) servers, built on
the official [`a2a-sdk`](https://pypi.org/project/a2a-sdk/) (a Linux
Foundation project), serving both the **JSON-RPC** and **REST/HTTP+JSON**
transports the spec defines (gRPC is a deliberate, separate follow-up —
see `docs/design.md` §2), and everything about §1–§8 (discovery, auth,
`message/send`, the three response patterns, cancellation, errors)
applies identically to the Jenkins agent (§9) and the Kubernetes agent
(§10) — only the Agent Card content and the config `DataPart` shape
differ.

Everything below for the on-call agent is verified against a real running
instance, not just read off the spec — exact request/response bodies are
copied from real captured traffic, not hand-written.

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

An API key is the only credential: there are no signed request tokens and no
signed approvals. See [§11](#11-entry-security-api-keys-the-writes-switch-the-audit-log).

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

A request that changes a repository first pauses: the task goes to
`TASK_STATE_INPUT_REQUIRED` with a `pending_action` artifact describing the
pull request it is ready to open, and nothing is opened until you confirm
it on the same task. That round trip is
[`docs/INPUT_REQUIRED_INTEGRATION.md`](INPUT_REQUIRED_INTEGRATION.md).
After the confirmation, the completed `Task` carries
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
    "provider": "openai",       // or "anthropic", or "moonshotai" (Kimi)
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
the same `task_id`) — the task store gives you history within that task's
lifetime. It survives a restart of the agent process only when
`TASK_STORE_ROOT` is set. The API keeps a paused task in memory for 10 minutes
and then answers from the task store (without `TASK_STORE_ROOT`, the in-memory
store still holds it). It publishes results of about 1 MB and more one at a
time, so that several large ones do not take the memory of the process together;
smaller ones wait for nothing.

## 6. Cancelling a task

```
POST /tasks/{id}:cancel
```

Cancels the underlying Temporal workflow, also after a restart of the API,
and marks the task `TASK_STATE_CANCELED`. A cancel that arrives while a
confirmed run is being started waits for the start and then stops the run. If
Temporal cannot be reached the call fails and the task is unchanged, its run
still followed: cancel again. A cancel of a run that has already ended waits
until its result is on the task, and is then refused as for any finished task.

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

The Kubernetes agent has its own sibling example,
[`docs/examples/k8s_sample_client.py`](examples/k8s_sample_client.py)
— see §10.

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
Jenkins tool denied outright — see `docs/design.md` §5c), and the Task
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
`stop_build` alike (see `docs/design.md` §5b for the gate itself and
§5c for the opencode scoping underneath it):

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
not opencode — see `docs/design.md` §5c for why (no stop/cancel tool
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
(`skills[0].id == "kubernetes_ops"`, name "Kubernetes Operations"),
using the same `message/send` operation and response patterns as §3. It
acts on **the cluster it runs in**, with its worker's own ServiceAccount —
a request never carries cluster credentials.

### What it does, and how to call it

Reads of anything in the cluster (Pod health, tables of any kind, full
objects with Secret values masked, logs, kubectl's inspection reads), and any
change the Kubernetes API offers, each proposed first and applied only after a
person approves that exact proposal. The caller contract is in
[docs/K8S_AGENT_INTERFACE.md](K8S_AGENT_INTERFACE.md): the config `DataPart`,
the approval round trip, every artifact and its fields, every action and
status value, authentication and confirmation. This
section covers what an operator needs.

The optional `trace` block of §5 works here too. This kind has no opencode,
so its spans are `a2a-task:k8s`, `plan_task`, one `capability:<name>` per
step (`check_health`, `propose_change`, ...) and the `llm:` calls inside
them.

### Deployment

Worker image `ari-k8s-agent-worker` (`Dockerfile.k8s`, no shell tooling),
API image `ari-agent-api` with `AGENT_KIND=k8s`. RBAC:
`docs/examples/k8s-rbac.yaml` (every verb on every resource and non-resource
URL; what is allowed is the caller's guardrail, every change needs
a person's approval). Set `TEMPORAL_PAYLOAD_ENCRYPTION_KEY` so request LLM keys
are encrypted in Temporal history. A temporary test-cluster deployment
and fixtures: `deploy/k8s-agent-e2e/`; live scenarios:
`scripts/k8s_agent_live_test.py`; sample client:
`docs/examples/k8s_sample_client.py`.

Memory of the API process: results are whole, so a large one costs memory there.
A table of 20,000 rows brought it to about 450 MB, three at once to about 600 MB
(measured on a laptop, not in the container).

### Worker settings

Environment variables of the k8s worker pod (the API process reads none of them; its settings are in section 11):

| Variable | Default | Meaning |
|---|---|---|
| `K8S_AGENT_SEALING_KEY` | none | At least 32 characters, from a Secret only the worker mounts (the API never reads it). Seals the exact operations of every sealed proposal (generic operations, the kubectl convenience and request-level actions) and the values of directly applied typed actions with AES-256-GCM, and keys the fingerprints of masked values. Without it the sealed proposals are refused with `refusal.sealing_key_missing`, and a typed action whose value redaction would alter is not proposed; changing it makes proposals waiting for approval unconfirmable |
| `K8S_AGENT_SELF_NAMESPACE` | the pod's own namespace | The namespace the agent runs in; changes landing on it are flagged `touches_agent_itself` |
| `K8S_AGENT_SELF_NAMES` | empty | Comma-separated names of the agent's own objects (Deployments, ServiceAccount, Secrets, ConfigMaps); a pod, ReplicaSet or object named `<name>` or `<name>-...` counts as the agent's own. Empty: everything in the agent's namespace does |
| `K8S_API_TIMEOUT_SECONDS` | `15` | Timeout of one Kubernetes API call |
| `K8S_READ_ATTEMPTS` | `3` | Attempts of a read that fails transiently |
| `K8S_DISCOVERY_TTL_SECONDS` | `300` | How long API discovery is cached per worker |
| `K8S_FEATURES_TTL_SECONDS` | `300` | How long feature-gate state is cached per worker (a failed read: 120 s) |
| `K8S_FEATURES_MAX_NODES` | `6` | Nodes whose kubelet metrics a features read samples |
| `K8S_FEATURE_METRICS_TIMEOUT_SECONDS` | `30` | Timeout of reading the API server's feature-gate metric |
| `K8S_KUBELET_METRICS_TIMEOUT_SECONDS` | `10` | Timeout of reading one kubelet's metrics |
| `LOG_LEVEL` | `info` | See "Debug logs of the k8s worker" in section 11 |

## 11. Entry security: API keys, the writes switch, the audit log

Shared by every agent kind (`src/common/a2a_server`). This section is the
operator's side; the caller's side is in docs/K8S_AGENT_INTERFACE.md section 3.
**Every control here is off until its setting is set**: a deployment that sets none of them
authenticates with `x-api-key` and confirms with a bare
`confirm_pending_action {id}`, exactly as §2 and §9/§10 describe. The
Kubernetes agent's chart leaves them off too. A deployment turns them on in its
values: `ariK8sAgent.api.security` (`apiKeyIds`, `trustedProxyCidrs`,
`lockout.maxFailures`, `auditLog`), `ariK8sAgent.writes`
(`switchConfigMap.name`, or `enabled: false`) and
`ariK8sAgent.agentApiKeysSecret.mountAsFile` for the key file.

**The `k8s` kind is the exception: it has no unconfigured mode.** With `AGENT_KIND=k8s` the API
does not start with the built-in development API key accepted, or with no API key at all. The
other kinds start as described above.

**An API key is the only credential, and there are no key pairs.** Whoever holds a key can both
propose and confirm; the agent cannot tell whether a person approved. Keeping confirmations behind
a person's own action is the caller's job (docs/K8S_AGENT_INTERFACE.md section 3). Give **each
caller its own key**, one line per key in the key file (`AGENT_API_KEYS_FILE`): for example the
mcp-service of each environment that connects to the same agent, each sending the key configured
on its Kubernetes card in the UI. Removing a line stops that caller and no other. Key ids
(`AGENT_API_KEY_IDS`) are optional: they only name callers in the audit log, and a caller sends
the key alone either way.

What each control is for:

| Control | Turned on by | What it stops |
|---|---|---|
| Keys from a file, key ids | `AGENT_API_KEYS_FILE`, `AGENT_API_KEY_IDS` | Keys living in a Deployment's env; rotation needing a restart; an audit log that cannot say which caller |
| Lockout after failed logins | `AGENT_AUTH_MAX_FAILURES` | Guessing keys |
| Writes switch | `AGENT_WRITES_ENABLED`, `AGENT_WRITES_SWITCH_FILE` | Every confirmation, while an operator has it off, and nothing else. The `k8s` kind changes its cluster only on a confirmation (`apply_approved_change`), so for that kind it is every change |
| Audit log | `AGENT_AUDIT_LOG` | Not knowing which caller asked for and confirmed a change |

### Settings

All are environment variables of the API process (the worker reads none of them).

| Variable | Default | Meaning |
|---|---|---|
| `AGENT_API_KEYS` | `change-me-dev-key` | Accepted keys, comma-separated |
| `AGENT_API_KEYS_FILE` | empty | A file with more keys (a mounted Secret): one per line or comma-separated, lines starting with `#` ignored. Re-read when it changes, no restart. With it set, the built-in `change-me-dev-key` is not accepted. If the file becomes unreadable its keys stop working until it is back |
| `AGENT_API_KEY_IDS` | `false` | `true`: every entry, in the variable and the file, is `<id>:<key>` (split at the first colon). The id is what the audit log calls the caller. Off by default because an existing key may contain a colon. Without ids a key is logged as `api-key-<position>` |
| `AGENT_TRUSTED_PROXY_CIDRS` | empty | Proxies whose `X-Forwarded-For` is believed, comma-separated CIDRs (the ingress controller's pod or node range). Empty: the header is ignored and the client address is the TCP peer |
| `AGENT_AUTH_MAX_FAILURES` | `0` (off) | Failed authentications from one client address within the window before that address is locked out |
| `AGENT_AUTH_FAILURE_WINDOW_SECONDS` | `60` | The window |
| `AGENT_AUTH_LOCKOUT_SECONDS` | `300` | How long a lockout lasts. During it every request from the address gets `429` with `Retry-After`, a valid credential included. With the lockout on, this and the window must be positive numbers or the process does not start |
| `AGENT_WRITES_ENABLED` | `true` | `false`: every confirmation is refused |
| `AGENT_WRITES_SWITCH_FILE` | empty | A file holding `true` or `false` (a mounted ConfigMap key), read on every confirmation. Both this and `AGENT_WRITES_ENABLED` must allow writes. Missing, unreadable or holding anything else: writes are off |
| `AGENT_AUDIT_LOG` | `false` | `true`: one `a2a_audit` log event per request and per task decision |

A process that is still given a removed setting of the signed-token
scheme (`AGENT_AUTH_MODE` other than `api_key`, `AGENT_JWT_PUBLIC_KEYS[_FILE]`,
`AGENT_APPROVAL_PUBLIC_KEYS[_FILE]`) does not start: a deployment that relied on
signatures must not quietly run on API keys alone. `AGENT_ALLOW_UNSIGNED_APPROVALS`
is ignored (a bare confirmation is what every confirmation is now).

A control that is turned on but cannot work stops the process at start-up
instead of running open or refusing every request: a lockout
(`AGENT_AUTH_MAX_FAILURES` above 0) whose window or lockout length is not a
positive number. Once any setting in this table is set, the built-in
`change-me-dev-key` still being an accepted key is refused as well (leave
`AGENT_API_KEYS` unset and it is).

The failure counts are in memory, **per API replica**, and forgotten when
the API restarts. With several replicas a client gets
`AGENT_AUTH_MAX_FAILURES` tries on each, and after a restart a lockout in
progress ends. The failure table holds at most 50,000 addresses; past that
the oldest entries are dropped. A confirmation's single use is recorded on
the task, which closes that gap for a
single API replica (what the charts run) and, with `TASK_STORE_ROOT`, across
its restarts. Several replicas on one volume share the task files but not the
per-process claim, so two confirmations arriving at the same moment could both
run: run one.

**Behind an ingress, set `AGENT_TRUSTED_PROXY_CIDRS` before turning the
lockout on.** Without it every caller is seen at the proxy's address, and one
client failing a few times locks everyone out.

### The caller's side

What a caller sends and checks (API keys, single use, the refusal texts a
caller sees, key rotation from the caller's side) is in
[docs/K8S_AGENT_INTERFACE.md section 3](K8S_AGENT_INTERFACE.md#3-authentication-and-confirmation).
It holds for every agent kind on this codebase; only the artifacts differ.

### What a refused confirmation does to the task

A request that is **not a valid confirmation** changes nothing: a wrong or
malformed pending-action id, a pending action already confirmed, a
confirmation while changes are disabled. The task stays in
`TASK_STATE_INPUT_REQUIRED` with its proposal, nothing is recorded as used, and
only the status message says why ("... The proposal is unchanged and still
waiting ..."). Otherwise any caller with a credential could end somebody's
pending approval with one bad request. Each such refusal is an audit event
(`pending_action_not_found`, `already_confirmed`, `writes_disabled`).

A **valid confirmation is used once**: it is recorded on the task
(`metadata["approval_consumed:<id>"]`) before the change starts, so the same
pending action is not run a second time after an API restart either. Two
confirmations of the same pending action arriving at one API process at the
same moment: the first counts, the second is refused as already confirmed. If the agent then refuses the change when it applies it
(the cluster drifted, the proposal is too old), the task ends
`TASK_STATE_FAILED` and a fresh proposal is needed: that confirmation was
valid, and it is spent.

A message that arrives **while the task is already running** (sent to another
API process, or after a restart) starts nothing: the task is not failed, and
the answer is the task as it is, so the result of the run in flight is still
published on it (audit outcome `duplicate_confirmation` for a confirmation,
`task_running` for any other message). The exception is a confirmation recorded as used
whose run was never started (the API stopped between writing the record and
starting the workflow): when the record is more than 60 s old and the latest
run of the task's workflow is still the one that made the proposal, the repeat
ends the task `TASK_STATE_FAILED` with "This confirmation was recorded as
used, but the change it confirmed was never started, so nothing was changed.
Ask again ..." (audit outcome `confirmation_not_started`). The task
reconciler makes the same check for every unfinished task when the API
starts.

A message with no data part, or whose data part is not a JSON object, is answered with an invalid-params error (HTTP
400 on REST, `-32602` on JSON-RPC) and touches no task.

### The writes switch

`AGENT_WRITES_ENABLED=false`, or `false` in the file at
`AGENT_WRITES_SWITCH_FILE`, makes the agent refuse every confirmation before
looking at it, with "Changes are disabled on this agent by its
operator ...". The proposal keeps waiting (the task stays in
`TASK_STATE_INPUT_REQUIRED`) and can be confirmed once changes are enabled
again. Reads and proposals keep working. The file is read on each
confirmation, so changing the ConfigMap takes effect once the kubelet has
synced the mount (about a minute by default), with no restart. A run that was
already confirmed is not stopped by it.

### The audit log

With `AGENT_AUDIT_LOG=true` the API writes structured `a2a_audit` events
(structlog, like the rest of its logs), whatever `LOG_LEVEL` is. Two per
message: one when the request is authenticated, one when the executor has read
it and decided. Every cancel of an unfinished task, declining a proposal
included, is also a `task` event (`tasks/cancel`).

| Field | In | Meaning |
|---|---|---|
| `time` | both | UTC, ISO 8601 |
| `phase` | both | `request` or `task` |
| `outcome` | both | `request`: `accepted`, `auth_failed`, `rate_limited`. `task`: `accepted`, `writes_disabled`, `approval_not_recorded`, `pending_action_not_found`, `already_confirmed`, `duplicate_confirmation`, `confirmation_not_started`, `task_running` |
| `reason` | failures | A fixed code: `invalid_api_key`, `missing_credentials`, `disabled_by_switch_file`, ... |
| `caller` | both | The API key's id (`api-key-<position>` without key ids); `anonymous` when authentication failed |
| `auth_method` | both | `api_key`, or `none` |
| `client_ip` | both | Per the trusted-proxy rule above |
| `http_method`, `path` | `request` | The REST operation. A cancel shows here as `POST /tasks/{id}:cancel` |
| `a2a_method` | both | `request`: the JSON-RPC method, on the JSON-RPC route. `task`: `message/send` or `tasks/cancel` |
| `task_id` | `task` | |
| `confirmation`, `pending_action_id` | `task` | Whether the message confirms a pending action, and which |

Never in an event: keys, request bodies, prompts. Values a caller
controls are cut to 200 characters and stripped of control characters.

### Debug logs of the k8s worker

The worker (and the API) read `LOG_LEVEL` (chart: `ariK8sAgent.logLevel`,
default `info`). With `debug`, the k8s kind's worker logs every Kubernetes
API call it makes, after it returns:

- `kube_api`: `method`, `path` (a proxied path is cut at `/proxy/...`),
  `dry_run`, `status` (`None` when no answer came), `ms`.
- `kube_stream` (exec, attach): `mode`, `namespace`, `pod`, `container`,
  `stdin_bytes`, `exit_code`, `timed_out`, `truncated`, `ms`.
- `kube_portforward`: `namespace`, `pod`, `port`, `bytes_sent`,
  `bytes_received`, `ended`, `ms`.

Never in them: request or response bodies, an exec's command, stdin, query
strings. Read them with the `request_id` of the `execute_step` line before
them, e.g. `kubectl logs deploy/ari-k8s-worker | grep -E "execute_step|kube_"`.

### Rotating keys

`AGENT_API_KEYS_FILE` takes several keys and is re-read while running, so a
rotation never needs a moment where nothing is accepted: add the new key next
to the old one, move the caller to it (for mcp-service, the key on its
Kubernetes card), then remove the old key.

### Deploying it

- Mount the key Secret and the switch ConfigMap as **directories**, not with
  `subPath`: a `subPath` mount never sees an update, so neither a rotated key
  nor a flipped switch would arrive without a restart.
- The API image runs uvicorn with `--no-proxy-headers`; keep it (and don't
  set `FORWARDED_ALLOW_IPS`). With uvicorn's default, a loopback peer (a
  port-forward, a sidecar proxy) has its own `X-Forwarded-For` taken as the
  client address before the `AGENT_TRUSTED_PROXY_CIDRS` rule runs, which
  evades the lockout and fakes the audit log's `client_ip`. Behind an
  ingress, list the ingress in `AGENT_TRUSTED_PROXY_CIDRS`.
- A confirmation sent to a task that is already finished or cancelled is
  refused by the A2A SDK (HTTP 400, "terminal state") before the executor
  runs, so the audit log shows only the request-phase `accepted` event for
  it and no task-phase decision. Nothing is applied in that case.
- What these controls do not cover: any authenticated caller can still list
  (`GET /tasks`), read and cancel every task (cancelling a paused task declines its proposal, and
  cancelling a running one stops its verification), and any caller with a key
  can confirm any pending action.

### Local full-stack tests

`tests/integration/fullstack` runs these controls end to end on this machine,
with nothing shared: a kind cluster with its own kubeconfig (context
`kind-fullstack`), a Temporal dev server on 127.0.0.1, the worker as a pod in
that cluster built from `Dockerfile.k8s` (its client only loads in-cluster
credentials, so no test-only seam), one API process per entry-security
configuration from the working tree, a scripted OpenAI-compatible stand-in
for the LLM. Each test checks the cluster
with kubectl; the last module scans every API log, the worker log, every
returned task, every Temporal history and every model prompt for the run's
canaries (API keys, the LLM key, a Secret value).

Needs Docker Desktop (the pod reaches the host's loopback as
`host.docker.internal`), `kind`, `kubectl` and the `temporal` CLI. Skipped
unless `FULLSTACK=1`:

```bash
FULLSTACK=1 python -m pytest -q tests/integration/fullstack -p no:cacheprovider
python scripts/local_fullstack.py up|status|down   # the stack on its own
```

The first run builds the worker image (a few minutes); it is rebuilt whenever
`src/`, `configs/`, `pyproject.toml` or `Dockerfile.k8s` changed. The session
tears down what it started; `FULLSTACK_KEEP=1` keeps the stack for the next run,
`FULLSTACK_REUSE_WORKER=1` keeps the deployed worker even if the tree moved on
(for iterating on the tests only), and `FULLSTACK_DIR` (default
`$TMPDIR/ari-fullstack`) holds the kubeconfig, the generated keys (0600) and
each run's API logs and `tree-state.json` (which tree the run tested).

### Kind integration tests

`tests/integration/kind` runs the k8s worker's reads, proposals and applies
against a real API server (66 tests, several minutes). Skipped unless
`K8S_KIND_KUBECONFIG` names a kubeconfig made for them: every context in it must
be named `kind-*` and its API server must be on a loopback address, anything
else is refused before a request is sent. The default kubeconfig, `KUBECONFIG`
and in-cluster credentials are never read.

The cluster is one control plane and two workers, without metrics-server, whose
nodes can pull `registry.k8s.io/pause:3.9`, `registry.k8s.io/pause:3.10` and
`busybox:1.36`. It gets the Flux CustomResourceDefinitions only, no Flux
controllers (without them the Flux tests are skipped):

```bash
export K8S_KIND_KUBECONFIG="${TMPDIR:-/tmp}/ari-kind.kubeconfig"
printf '%s\n' 'kind: Cluster' 'apiVersion: kind.x-k8s.io/v1alpha4' \
  'nodes: [{role: control-plane}, {role: worker}, {role: worker}]' |
  kind create cluster --name ari --kubeconfig "$K8S_KIND_KUBECONFIG" --config -
flux install --export | yq 'select(.kind == "CustomResourceDefinition")' |
  kubectl --kubeconfig "$K8S_KIND_KUBECONFIG" --context kind-ari apply --server-side -f -
python -m pytest -q tests/integration/kind -p no:cacheprovider
```

## 12. The CVE agent (`cve` kind)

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
