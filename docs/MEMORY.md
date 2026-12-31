# Development memory

A running log of *why* things are built the way they are and what's been
verified for real (not just designed on paper). `docs/design.md` is the
current-state design; this file is the decision/verification history
behind it — read it before changing an architectural choice, so you know
whether it was arbitrary or load-bearing.

Append to this file (don't rewrite history) as new decisions are made or
new things get verified against real systems (a live opencode binary, a
real repo, real API keys). Keep entries dated.

## 2026-09-15 — Scaffolded as a standalone service

Built at `on-call-ari-agent/` — a top-level folder in the `multi-agent-ai`
repo, sibling to `services/`, not inside it.

**Why standalone:** the agent must be completely independent of the rest
of the monorepo (own deploy on EC2/K8s, no `shared/` dependency, no
database). The monorepo's `services/orchestrator-service` was mid-deletion
at the time (a separate deprecation effort moving Temporal usage into
`agent-service`), so this agent deliberately does **not** plug into either
`agent-service` or `orchestrator-service` — it's a fresh, separate Temporal
client + worker against an externally hosted Temporal cluster, with its
own vendored copy of A2A types (`a2a/types.py`) rather than importing
`shared/a2a/`.

**Key architecture decisions:**
- **Temporal-only execution**, no inline fallback engine. Both request
  shapes start the same `AriOnCallWorkflow`: `POST /v1/chat` is
  synchronous (`client.execute_workflow`, follow-ups via caller-supplied
  history — this agent stores nothing); `POST /v1/tasks` is
  fire-and-forget (`client.start_workflow`, 202 + `request_id` ==
  Temporal workflow ID, result delivered later via callback). Task
  requests run to completion with zero human-in-the-loop follow-up.
- **Every setting travels in the request payload** — LLM provider/key/
  model, repo URL + PAT/SSH key, callback URL + key, optional system-prompt
  override, free-form `options` (e.g. `skip_tests`) — via `RequestConfig`
  (`extra="allow"` so new sections don't need a schema change). No env-var
  indirection, no server-side config store, fully stateless. Inbound auth
  is a static `x-api-key` checked against `AGENT_API_KEYS`.
- **Capabilities and tools are declarative**, not hardcoded: `clone_repo`,
  `analyze`, `generate_fix`, `verify`, `publish_pr` are registered in
  `configs/capabilities.yaml` / `configs/tools.yaml` (dotted module path +
  description + retry/on_failure policy) and loaded dynamically at plan
  time. Adding either is a new module + a new YAML entry — zero engine
  changes.
- **A planner, not a fixed pipeline.** `planning/planner.py` sends the
  prompt + the capability catalog to *that request's own* LLM and gets
  back a dynamic ordered step plan, so "skip tests," "just open a PR," or
  a bare question with no repo work at all are all just different plans,
  never special-cased in code. The `plan_task` Temporal activity enriches
  each step with its capability's retry/on_failure policy before handing
  it to the workflow, specifically so `orchestration/workflow.py` never
  has to read the registry itself (filesystem/import calls inside a
  Temporal workflow definition break its determinism/sandbox guarantees).

## 2026-09-15 — opencode + GitHub MCP integration

opencode (https://opencode.ai) does the actual code analysis/editing/
test-running *and* the GitHub PR operations, via its own built-in MCP
client pointed at GitHub's remote-hosted MCP server
(`https://api.githubcopilot.com/mcp/`) — there is no separate custom
Python GitHub MCP client.

- **Per-request `opencode.json`**, written into the cloned repo right
  after clone (`clone_repo` capability), git-excluded via
  `.git/info/exclude` (not `.gitignore`, which opencode itself could
  touch): that request's own LLM provider `apiKey`, and an `mcp.github`
  entry with `Authorization: Bearer <repo.pat>` + `oauth: false` (skips
  opencode's OAuth-discovery attempt in favor of the PAT).
- **Four scoped opencode agents** — `ari-analyze` (read-only), `ari-fix`
  (can edit, no build tooling), `ari-verify` (broad `bash: allow`, no
  edit — build/test commands are unpredictable per-repo), `ari-publish`
  (the *only* agent with `github_*` MCP tools enabled). Each of
  `analyze`/`generate_fix`/`verify`/`publish_pr` runs one ephemeral
  `opencode run --agent <name> --format json --auto` process — deliberately
  not a long-lived `opencode serve`, because a Temporal activity is
  supposed to be a self-contained unit of work and Temporal doesn't
  guarantee two activities for the same workflow land on the same worker;
  a subprocess kept alive across activity boundaries would be exactly the
  hidden cross-activity state that model is meant to avoid. Continuity
  across steps comes from opencode's own `--continue` flag (resumes the
  most recent session for that `--dir` from disk), not a session ID
  threaded through Temporal.
- **`llm/client.py` uses the official SDKs** — `openai>=3.14` (Responses
  API: `client.responses.create(instructions=, input=)` →
  `.output_text`) and `anthropic>=1.6` (`client.messages.create(system=,
  messages=)` → concatenated text blocks) — used only by the planner;
  opencode manages its own LLM calls independently via its `opencode.json`.

### Verified against a real opencode binary (auth intentionally invalid)

Installed `opencode-ai` (npm, v1.18.31) and ran it against a scratch repo
with a bad key — no live model call, but real CLI/config parsing, not just
documentation. Found two real bugs this way:

1. **`agent.<name>.mode` must be `"primary"`, not `"subagent"`.** With
   `"subagent"`, `opencode run --agent <name>` silently falls back to the
   built-in `build` agent (a one-line warning, no error) — which would
   have made every permission scope defined in `tools/opencode_cli.py`'s
   `_AGENT_DEFS` a no-op. Fixed: all four agents use `"mode": "primary"`.
2. **A fatal error arrives as `{"type": "error", "error": {"data":
   {"message": ...}}}` on stdout, not stderr** — stderr was empty even on
   a hard 401. `run_opencode` originally read `stderr` for its error
   message, which would've produced a blank error in production. Fixed via
   `_extract_error()` in `_parse_events`.

Also confirmed: `--format json` is NDJSON (one JSON object per stdout
line), and every CLI flag relied on (`--dir`/`--agent`/`--model`/`--auto`/
`--continue`) matches what's implemented.

### Full live run with real OpenAI/Anthropic keys

Ran `ari-analyze` → `ari-fix` → `ari-verify` in one continued session
against a scratch repo seeded with a real bug. Confirmed
`_parse_events`'s success-path handling (`part.type == "text"`/`"tool"`
inside each event's `part` field) was correct as originally written — the
wire format is `{"type": "<envelope-kind>", "part": {...}}` where the
envelope kind (`step_start`/`tool_use`/`step_finish`/`text`) is noise we
ignore; what matters is `part.type`, which matched the assumption exactly.
`llm/client.py`'s OpenAI and Anthropic paths both worked against live
APIs, and the planner correctly omitted the `verify` step when told "skip
tests."

**Found and fixed one more real gap:** `ari-verify` left a scratch test
file + `__pycache__/` untracked in the working tree despite being asked to
clean up, and `ari-publish`'s `git *` bash permission could have swept
those into a PR via a naive `git add -A`. Fixed by having `generate_fix`
also capture `git diff --name-only HEAD` (`tools/git_ops.py:changed_files`)
and telling `ari-publish` explicitly which files to stage, never `git add
-A`/`git add .`.

### Full pipeline run against a real public repo, including publish_pr

Ran the complete pipeline — `clone_repo → analyze → generate_fix → verify
→ (retry) generate_fix → verify → publish_pr` — against
`github.com/neyaadeez/go-script` (a small Go TCP port scanner), with a
real GitHub fine-grained PAT and a real OpenAI key, on a deliberately
open-ended "introduce some new feature" ask:

- `ari-analyze` picked a genuinely good improvement unassisted: the
  scanner spawned unbounded concurrent `net.DialTimeout` calls, so it
  proposed bounding them with a buffered-channel semaphore.
- `ari-fix` implemented exactly that, a clean one-file diff.
- `ari-verify` (`go build`/`go vet`/`gofmt`/`go test`) caught a **real
  gofmt violation** in the fix and reported `RESULT: FAIL` — the
  verify→retry loop was exercised for real: feeding the failure back to
  `ari-fix` produced a gofmt-clean fix on the second attempt, and verify
  then passed.
- `ari-publish` **failed the first time in a way that revealed a real
  gap**: its instruction never stated which GitHub repo to target, so
  opencode asked for clarification instead of inspecting the working
  tree's git remote itself. Fixed `capabilities/publish_pr.py` to state
  `Repository: <owner>/<repo> (<url>)` explicitly (`_repo_slug()` helper).
- After that fix, `ari-publish` correctly called the `github_create_branch`
  MCP tool — which then hit a **real `403 Resource not accessible by
  personal access token`** from GitHub's own API. Confirmed independently
  (outside opencode entirely, a raw `POST` to the same endpoint with the
  same PAT) that this is a token permission-scope issue (that fine-grained
  PAT lacked `Contents: Read and write` on the repo), not a bug in this
  agent — the integration made the right call, got a real API response,
  and surfaced the failure with actionable next steps rather than hanging
  or failing silently.

**Not yet exercised:** an actual successful push + PR creation. Needs a
token with `contents:write` + `pull_requests:write` on the target repo
(fine-grained) or classic `repo` scope. That's the next thing to confirm.

Real API keys/PATs used across all of the above were used transiently in
throwaway venvs/scratch directories, never written to any file in this
repo, never logged, and not retained anywhere once each test finished.

## 2026-09-15 — Full end-to-end test through the real HTTP API + local Temporal

Everything above exercised opencode/GitHub MCP directly, bypassing the
actual API/Temporal layer. This test drove the real thing: local Temporal
(Docker, `deploy/temporal-dev/docker-compose.yml` — postgres +
`temporalio/auto-setup:1.22` + `temporalio/ui:2.21.0`, the same image set
already used elsewhere in the monorepo's `infra/docker/docker-compose.yaml`),
the real FastAPI app (`scripts/run_api.sh`) and real Temporal worker
(`scripts/run_worker.sh`), a real callback receiver
(`scripts/e2e_callback_receiver.py`), and a real test client
(`scripts/e2e_client.py`) — against `github.com/neyaadeez/go-script` again,
with a real OpenAI key and a **second** GitHub PAT (properly scoped this
time — confirmed independently via a direct `POST .../git/refs` before
running anything, to avoid repeating the 403 from last time).

**Both request shapes worked end to end, for real:**
- `POST /v1/chat` with a repo-less conversational prompt returned
  synchronously in ~2.6s with `status: "no_action"` — confirms the planner
  correctly recognizes when a chat prompt needs no repository work and
  the whole request/response cycle (HTTP → Temporal `execute_workflow` →
  wait → HTTP response) works.
- `POST /v1/tasks` returned 202 + `request_id` immediately; the full
  pipeline (`clone_repo → analyze → generate_fix → verify → publish_pr`)
  ran in the worker (~6 minutes wall clock, mostly LLM/opencode latency),
  `verify` passed on the first attempt (no retry needed this time), and
  the callback arrived at the local receiver with the complete result
  payload. **A real PR was opened and independently confirmed via the
  GitHub API**: https://github.com/neyaadeez/go-script/pull/1 (open, 3
  files changed). This is the first time `publish_pr` has actually
  succeeded, not just been validated up to the point of a permission error.
  Notably, this run's `analyze` step found a more substantive issue than
  the earlier manual test — a real `sync.WaitGroup` Add/Wait race across
  the discovery/scan phases — and `generate_fix` fixed *that* in addition
  to adding the requested feature (CLI flags), unprompted. Confirms the
  pipeline's usefulness isn't limited to trivial bugs.
- Confirmed `.sandbox/` (this run's `SANDBOX_ROOT`) was empty again after
  the workflow finished — `cleanup_workspace` self-cleans correctly even
  through the full real Temporal path, not just in the earlier direct
  capability-level tests.

**One real finding worth acting on later, not fixed in this pass:**
Temporal stores activity/workflow **inputs in its event history in plain
base64** (not encrypted) — confirmed by decoding the `WorkflowExecutionStarted`
event's input payload via the Temporal UI's own REST API and finding the
real LLM key and GitHub PAT in it. Base64 is encoding, not encryption:
anyone with Temporal UI/API access to this namespace can read every
secret that ever passed through a request. For a real deployment this
needs a Temporal **Payload Codec** (data converter with encryption) so
secrets are encrypted before they hit Temporal's persisted history, or a
redesign where secrets are fetched at activity-execution time from a
secrets manager keyed by a reference ID instead of being passed as
workflow input directly. Out of scope for this test pass; flagged for
before any non-local deployment.

## 2026-09-15 — Fixed: responses had no real synthesis

User feedback after the full E2E test: the task response's `message` was
just `"Opened PR: <url>"` (no synthesis of what was actually found/fixed),
and — more seriously — the chat request had asked a real question
("what causes a NullPointerException...") and gotten back `{"status":
"no_action", "message": "No repository action was needed for this
request."}` — a real question given a non-answer. Both traced to the same
root cause: `orchestration/workflow.py`'s `_build_response` only ever
templated a one-line `message` from structured fields; nothing ever
actually *answered* the request, and `history` (already captured by the
API layer for chat follow-ups) was never threaded past the API into
planning or anywhere else.

**Fix:** a new `respond` capability (`capabilities/respond.py`), marked
`internal: true` in `configs/capabilities.yaml` so the planner never
chooses it — instead `workflow.py` calls it directly, unconditionally,
after the planner-chosen steps finish *or* the pipeline gives up
(deliberately not appended to the dynamic `steps` list: the
`fail_needs_human` `break` would have skipped it, same class of bug as
skipping cleanup). It uses the request's own LLM (a new `llm_complete`
tool wrapping `llm/client.py:complete`) with the prompt, conversation
history, and every step's results (empty if none ran) to write the actual
final `message` — a direct answer for a bare question, a real synthesis
for a full pipeline run, a plain explanation when something gave up. If
`respond` itself fails after retries, `workflow.py` falls back to the old
templated one-liner rather than raising — synthesis quality can degrade,
the request must never come back empty-handed.

Also fixed while here: `history` is now threaded from the API layer
through `plan_task` (the planner sees conversation context, so "yes, go
fix it" can resolve against what was discussed) and into every
`StepContext` (a new `history` field, `[]` by default — only `respond`
uses it today, but it's there for any future capability that needs it).

**Verified against the live local stack** (same Temporal/API/worker from
the run above, restarted to pick up the change): the exact NPE chat
question now gets a real, substantive answer; a repo-touching chat
request ("analyze HostsScan, fix the most important bug, skip tests, no
PR") produced a properly organized summary — root cause, what changed and
why, explicitly noting no tests were run and no PR was opened, matching
what was actually asked for. New tests in `tests/test_respond.py` (26
total passing) cover the direct-answer path, the full-synthesis path,
history/failure-reason inclusion, and that `respond` never appears in
`capabilities.registry.catalog()`.

## 2026-09-15 — Fixed: task responses asked dangling follow-up questions

User feedback on a real chat response: `respond`'s message ended with
"Which should I do next? 1) ... 2) ... 3) ...". Fine for chat (a human is
in that exact conversation and can reply next turn) — **wrong** for task
requests, which run autonomously and deliver their result once,
asynchronously, to a callback. There is no one to answer a task's dangling
question, ever.

**Root cause:** `respond` never knew which mode (`chat`/`task`) it was
responding to — its system prompt had no rule distinguishing them.

**Fix:** `orchestration/workflow.py` now passes `mode` into the `respond`
step's params; `capabilities/respond.py`'s system prompt has an explicit
rule: `mode: "chat"` may end with a clarifying question or an offered next
step, `mode: "task"` must state definitively what was found/changed/
verified/published (or why it's blocked) and phrase any follow-up worth
mentioning as a plain recommendation, never a question awaiting a reply.

**Verified live**: reran the full task pipeline against
`github.com/neyaadeez/go-script` (a different real bug this time — the
HostsScan function shelled out to the platform-specific `ping` binary,
non-portable across OSes) end to end through the real API/Temporal stack.
Real PR opened and independently confirmed:
https://github.com/neyaadeez/go-script/pull/2. The final `message` was a
definitive summary ending in "Next steps (recommended): ..." — a plain
recommendation, not a question. Added regression tests in
`tests/test_respond.py` (28 total passing) that pin the mode-specific rule
text in the system prompt and that `mode` reaches the LLM prompt correctly
for both chat and task.

## 2026-09-15 — Fixed: the Dockerfile didn't actually work

User asked directly: "when I build docker image and push, is everything
installed and setup right?" It wasn't. `python:3.12-slim` has **no `git`**
and **no Node.js/npm** — confirmed by actually running `which git`/`which
node` against the bare base image, both empty. `clone_repo` would have
failed immediately, and even past that, every opencode-backed capability
would fail with "opencode: command not found," since nothing in the
Dockerfile ever installed it. The Python SDKs (openai, anthropic,
temporalio, etc.) *were* fine — `pip install .` from `pyproject.toml`
already handled those correctly.

**Fixed:** the Dockerfile now installs `git`, Node.js 22, and
`opencode-ai` pinned to **1.18.31** — deliberately the exact version
everything above was actually verified against (a newer opencode release
could change the `mode: primary` requirement, the stdout-error-JSON shape,
or the `--format json` event schema; floating to `latest` would silently
invalidate all of that testing).

**Then found a second, deeper gap while verifying the fix**: `verify`
needs whatever build/test toolchain the *target* repo requires (`go
build`, `pytest`, `npm test`, ...), and the image had none beyond its own
Python runtime — my earlier Go-repo tests only worked because they ran
directly on this host machine, which happens to have Go installed; that
was never something the actual container could do. Asked the user how to
handle this (bundle common toolchains vs. document the limitation vs.
design a per-request build sandbox) — **chose to bundle**: added
`golang-go` to the Dockerfile (apt gives Go 1.24 on this base image,
satisfying `go-script`'s `go 1.23.1` requirement). This is a bounded,
explicit bet (Go/Node/Python only), not full multi-language coverage — a
repo needing Java/Rust/etc. will still fail `verify` with "command not
found," correctly reported as a real failure, just not automatically
fixable without extending the image further.

**Verified by actually building and running the image**, not just reading
the Dockerfile: built it, confirmed `git`/`node`/`opencode`/`go` all
present and each independently functional inside a running container
(`go version`, `git --version`, `opencode --version` all correct), booted
the container and hit `/healthz` + the agent card over real HTTP, and —
the strongest check — cloned the real `go-script` repo *inside the
container* and ran `go build ./...`, `gofmt -l .`, `go vet ./...` against
it for real, all clean.

Local test stack after this run: Docker containers `temporal-dev-postgres-1`
/ `temporal-dev-temporal-1` / `temporal-dev-temporal-ui-1`
(`deploy/temporal-dev/`), plus a worker + API + callback-receiver process
started via nohup, logging to `logs/{worker,api,callback,callback_server,client}.log`.
None of this is meant to be committed (`.env`, `.venv-run/`,
`.opencode-bin/`, `logs/`, `.sandbox/` are all gitignored) — `deploy/temporal-dev/`
and `scripts/e2e_*.py` are the only additions from this session meant to
stay in the repo, as reusable local-dev/test tooling.

## 2026-09-15 — Added Java, found two more real gaps testing against InfrastructureCore

User asked for Java support and to specifically confirm the agent could
"test, build and suggest fixes for" a real repo they use:
`insightfinder/InfrastructureCore` (private, remote
`git@github.com:insightfinder/InfrastructureCore.git`, a Maven `war`
project requiring Java 21 per `maven-compiler-plugin`). Added
`openjdk-21-jdk-headless` + `maven` to the Dockerfile (apt gives Java
21.0.12 / Maven 3.9.9 on this base image) and verified them independently
(`java -version`, `mvn -version`) — both correct.

**Found real gap #1: local-path cloning was broken.** The user pointed at
a local checkout path, not a URL — a case `git_ops.clone()` already
supported in principle (it just execs `git clone <url> <dest>`, and `url`
can be a filesystem path), but testing it for real (bind-mounting the real
repo into a container, as any deployment providing a repo via a mounted
volume would) hit git's "detected dubious ownership" refusal — a
container-owned process cloning a host-owned directory. Confirmed live
that `-c safe.directory=*` on the clone command itself does **not**
suppress this for a local clone's source (tried it — identical failure);
only real global/system git config does. Fixed via `git config --system
--add safe.directory '*'` in the Dockerfile (system-level, not
`--global`, so it applies regardless of which uid the container actually
runs as). Verified: our actual `git_ops.clone()` Python function,
unmodified, now clones the real bind-mounted `InfrastructureCore` repo
successfully.

**Found real gap #2, and it's the repo's own, not this agent's:** `mvn
compile` against a fresh clone reliably **fails** —
`com.Insightfinder:InsightfinderSDK:jar:1.45` and
`com.Insightfinder:IFUtility:jar:1.1.0` can't be resolved from Maven
Central. Investigated properly before concluding anything: no
`<repositories>` entry in the pom, no `~/.m2/settings.xml` pointing at an
internal Artifactory/Nexus (checked directly — doesn't exist on this
host), no README/script documenting a bootstrap step. The two jars are
vendored directly in the repo root (`InsightfinderSDK-1.45.jar`,
`IFUtility-1.1.0.jar`) and appear to only ever get into a working `~/.m2`
by a developer manually running `mvn install:install-file` by hand — an
undocumented, tribal-knowledge step, not something any clean CI
environment (ours or anyone else's) would have out of the box. (Caught my
own false-positive here too: an earlier quick check seemed to show `mvn
compile` succeeding — turned out to be a bash `pipefail` mistake, `$?`
after a `| tail` pipe reports `tail`'s exit code, not `mvn`'s. Redid it
piping to a log file instead and got the real answer: BUILD FAILURE, full
error captured.)

**Response, in keeping with "the LLM figures it out, not hardcoded
per-repo logic":** rather than special-casing this one repo anywhere,
broadened `capabilities/verify.py`'s default instruction with a general
heuristic — if a build fails on an unresolvable dependency, check whether
a matching artifact is vendored in the repo (root or a `lib/`-style
directory) and self-install it into the local package cache (Maven,
npm, pip, whatever applies) before concluding failure. `ari-verify`
already has broad `bash: allow`, so it's capable of doing exactly this
itself. **Not yet live-tested** against a real LLM key for this specific
scenario — no key was available this round, so this is a reasoned
improvement (the same category of self-resolution opencode has already
demonstrated live elsewhere in this project — see the gofmt-retry-loop
verification above), not yet confirmed against this repo's actual failure.
Next real work, if this comes up again: rerun `ari-verify` against
`InfrastructureCore` with a real key and confirm it actually resolves the
two vendored jars and gets to a real PASS.

## 2026-09-15 — Added repo caching + dynamic source/target branches

User's ask, directly: multiple chat/task requests can target the same
repo — don't re-clone from the remote every time (time, bandwidth, disk).
And prompts are dynamic about branches — "check the repo in dev branch...
raise a PR against staging" — so the branch to work from and the branch a
PR targets can genuinely differ per request, not a single static field.

**New: `tools/repo_cache.py`** — one `git clone --mirror` per unique repo
URL under `REPO_CACHE_ROOT` (a new setting, deliberately separate from
`SANDBOX_ROOT` since the cache must survive across requests while the
sandbox gets wiped per-request by `cleanup_workspace`). `ensure_cache()`
does a `git fetch` on *every* call, not just first use — "latest every
time." `clone_repo` (`capabilities/clone_repo.py`) now: ensures/refreshes
the cache, then does a fast **local** clone from it into the request's own
sandbox (`git_ops.clone()` needed zero changes — it already worked against
filesystem paths, confirmed against `InfrastructureCore` earlier today),
then re-points that clone's `origin` at the real authenticated upstream
(new `git_ops.set_origin()` — otherwise `git remote -v` would show the
cache path, which could confuse a tool or opencode itself poking around).

**Isolation, concretely verified**: a `--mirror` cache has no working
tree to edit in the first place, and each request's local clone from it
is a fully separate copy — proved this with a real test
(`tests/test_repo_cache.py`): cloned the same cache into two separate
working directories, edited the same file differently in each, confirmed
neither edit touched the other or the cache's own HEAD. Also proved
cache-freshness (`ensure_cache` again after a new commit → new commit
visible) and credential-scrubbing (after the initial clone, the cache's
persisted `origin` URL is the plain URL, never the PAT-embedded one) —
all with real local git repos, no mocking.

**Locking**: two-layered — an in-process `asyncio.Lock` (concurrent
activities in one worker process) plus `fcntl.flock` (concurrent worker
processes sharing a cache root on one host). Documented, not silently
assumed: multiple worker *replicas* each get an independent cache unless
`REPO_CACHE_ROOT` is a shared volume mounted at the same path on all of
them; no eviction/GC yet.

**Dynamic branches**: `clone_repo` takes an optional `ref` param (planner
sets it when the prompt names a source branch), `publish_pr` takes an
optional `base_ref` param (planner sets it when the prompt names a target
branch) — independent of each other. Updated `planning/planner.py`'s
system prompt with an explicit rule about this and **verified live**
against a real LLM: "check the repo in the dev branch... raise a PR
against staging" produced exactly `clone_repo.params.ref: "dev"` and
`publish_pr.params.base_ref: "staging"` in one real plan, `verify`
correctly omitted since testing wasn't asked for.

38 tests passing (10 new: 6 in `tests/test_repo_cache.py` using real git
repos, 4 in `tests/test_capabilities.py` for the ref/base_ref param
plumbing).

## 2026-09-15 — Adopted the real A2A protocol (this agent wasn't spec-compliant before)

User asked directly: "it is industry standard A2A agent right?" It wasn't.
The Agent Card discovery pattern and `Task`/`Message`/`Part` vocabulary were
borrowed, but the actual wire protocol (`POST /v1/chat`, `POST /v1/tasks`,
custom JSON bodies) was not the real A2A spec's JSON-RPC/gRPC/REST
transports — a real A2A client library couldn't have talked to this agent.

**Researched before writing any code** (a forked research pass, not
assumption): confirmed an official Python SDK exists —
[`a2a-sdk`](https://pypi.org/project/a2a-sdk/) on PyPI, backed by the Linux
Foundation's `a2aproject/a2a-python`. `pip install "a2a-sdk[fastapi]"`,
implement one `AgentExecutor` interface, the SDK owns Task/Message/Part
modeling, Agent Card serving, and JSON-RPC/REST/gRPC framing. JSON-RPC and
REST mount straight into an existing FastAPI app
(`add_a2a_routes_to_fastapi`); gRPC needs a genuinely separate server
process (HTTP/2 + protobuf, not ASGI) and `grpcio`/`grpcio-tools` codegen —
a real, separate lift, not a checkbox next to the other two. Asked the user
to scope this explicitly rather than assuming: chose **JSON-RPC + REST now,
gRPC as an explicit later phase**, and to **replace** `/v1/chat`/`/v1/tasks`
outright rather than keep them alongside the new surface (no real external
callers yet, and the old split was always just two ways of invoking the
same Temporal workflow — A2A's `message/send` + `return_immediately` +
`pushNotificationConfig` already covers both, so keeping the old endpoints
would just be maintaining two APIs doing the same thing).

**Before writing the executor, spent real effort getting the SDK's actual
protobuf-based API right** — installed it locally and introspected the real
package (`a2a.types`, `a2a.server.*`) rather than trusting the initial
research summary's paraphrased method names, which turned out to be wrong
in places (e.g. JSON-RPC methods are PascalCase gRPC-style names —
`SendMessage`, `GetTask` — not the `message/send`-style slash names an
earlier spec draft used). Confirmed via direct construction+serialization
tests (not just reading signatures) before writing `agent_card.py`: `Part`
fields (`text`/`data`/... — flat fields, not a oneof), how a `DataPart`
round-trips through `google.protobuf.json_format` + `Value`, the exact
`AgentCard`/`SecurityScheme`/`AgentInterface` shapes.

**New module `a2a_server/`** (`agent_card.py`, `auth.py`, `executor.py`)
replaces the old vendored `a2a/` package entirely (deleted). One
`AriAgentExecutor.execute()` bridges every request to the *same*
`AriOnCallWorkflow` as before — `context.task_id` is still the Temporal
workflow ID, one identifier end to end. Removed: `mode` from the workflow
entirely, the `deliver_callback` Temporal activity (the SDK's own
`BasePushNotificationSender` delivers webhooks now — this agent's code
never POSTs one itself), the `chat` vs. `task` distinction in
`capabilities/respond.py`'s prompt (now: never end with a dangling question,
full stop, regardless of how the caller is waiting).

**Found three real, undocumented bugs by actually calling the endpoints —
not by reading the SDK's source or docs:**
1. Skipping the `A2A-Version: 1.0` header (or writing a naive custom
   `ServerCallContextBuilder` that doesn't populate `state['headers']`,
   which is exactly what our first `ApiKeyCallContextBuilder` did) makes
   the SDK assume you meant protocol version `0.3` and reject the request.
   Fixed by delegating to `DefaultServerCallContextBuilder.build()` for
   everything except the actual API-key check.
2. A bare `TaskUpdater.submit()` (just a `TaskStatusUpdateEvent`) is
   rejected as the first event with "Agent should enqueue Task before
   TaskStatusUpdateEvent event" — the actual `Task` object has to be
   constructed and enqueued manually first.
3. `plan_task`'s Temporal activity had no retry-attempt cap (a pre-existing
   gap, not caused by this work) — a deliberately-bad LLM key during live
   testing made a *blocking* `message/send` call hang far past any
   reasonable timeout instead of failing, since Temporal's default retry
   policy has no maximum attempts. Fixed with an explicit
   `RetryPolicy(maximum_attempts=3, ...)` — also applied the same fix to
   `prepare_workspace` for consistency.

**Verified live, end to end, not mocked** — all three interaction patterns,
against the real running server:
- Blocking `message/send`: real OpenAI answer back in ~2–3s.
- Non-blocking (`return_immediately: true`): response in **0.03s** with
  `TASK_STATE_SUBMITTED`, polled via `GET /tasks/{id}` through `WORKING` to
  a real `TASK_STATE_COMPLETED` with `root_cause`/`pull_request` artifacts.
  One of these ran the full pipeline for ~5 minutes and opened a real PR:
  https://github.com/neyaadeez/go-script/pull/3 (independently confirmed
  via the GitHub API).
- Push notification webhook (`configuration.task_push_notification_config`
  inline on the request): the SDK delivered **progressive** updates itself
  — submitted → working → per-artifact updates (`root_cause`,
  `pull_request` individually) → completed — more granular than this
  agent's old single final callback, confirmed via a real local receiver.
  Opened a second real PR this way: https://github.com/neyaadeez/go-script/pull/4.
- Both transports: REST (`POST /message:send`) and JSON-RPC (`POST /` with
  `SendMessage`/`GetTask`) — same behavior through the same executor.

New: `tests/test_a2a_agent_card.py`, `tests/test_a2a_executor.py` (12
tests), plus `docs/DEVELOPER_GUIDE.md` (real captured request/response
examples throughout, not hand-written) and a runnable
`docs/examples/sample_client.py` demonstrating all three patterns with
plain `httpx` — tested against the real running server, including the
webhook mode (confirmed real progressive deliveries arriving).

## 2026-09-17 — Fixed: the published image could never complete a workflow

Deploying `insightfinderinc/ari-oncall-agent:test` to a real cluster (Test
EKS, via the `oncallari` Helm chart) surfaced a bug that never shows up in
development: **every containerised run died in its first activity.**

```
FileNotFoundError: '/usr/local/lib/python3.12/configs/capabilities.yaml'
```

Both registries located their YAML with a fixed number of hops —
`Path(__file__).resolve().parents[3] / "configs" / ...`. That is the repo
root when running from the source tree, but the Dockerfile runs
`pip install .`, so in the image the package sits in site-packages and
parents[3] resolves to `/usr/local/lib/python3.12`, while
`COPY configs ./configs` under `WORKDIR /app` puts the files at
`/app/configs`. Nothing bridged the two.

What made it easy to miss: **the API pod looks perfectly healthy.** It never
loads a registry at import time, so `/healthz` and the Agent Card both
answer 200. Only the worker's first activity (`plan_task`) touches
`catalog()`, so the failure reads as "the workflow failed", not "the image
is broken". Confirmed it was the image and not the deployment by exec'ing
into the pod: `/app/configs/` held both YAMLs all along, and symlinking
`/usr/local/lib/python3.12/configs -> /app/configs` made `catalog()` return
5 capabilities immediately.

**Fix — new `src/ari_agent/config_paths.py`.** Resolution is now a search,
not a hop count: `ARI_CONFIGS_DIR` if set, then the source-tree layout, then
`Path.cwd() / "configs"` (which is what covers the image, without
hard-coding `/app`), then `/app/configs`. The same wheel now works from a
checkout, from an editable install, and from the image. When nothing
matches, the error lists every location tried and names the env var, rather
than quoting one meaningless absolute path. Both registries call
`config_file(...)`; their `_CONFIG_PATH` constants and now-unused `pathlib`
imports are gone.

Verified inside a clean image, with no symlink:

```
configs_dir = /app/configs
capabilities loaded = 5
```

### Same session — made docs/examples/sample_client.py runnable as published

Three separate things forced an edit before the sample could run against a
deployed agent; all three are now environment-driven, with the previous
behaviour as the default.

- **The PAT was attached only in the modes that open a PR.** A private
  `REPO_URL` cannot even be *cloned* without it, so `chat` failed with git's
  own unhelpful `could not read Username for 'https://github.com'`. It is
  now included in every mode whenever `GITHUB_PAT` is set, and omitted when
  it isn't, so public repos still work untouched. `_config(with_pat=...)`
  is gone.
- **The provider was hardcoded to OpenAI.** `LLM_PROVIDER` / `LLM_API_KEY` /
  `LLM_MODEL` now override it, defaulting to openai + gpt-4o-mini exactly as
  before — an OpenAI key still needs no edits, and Anthropic no longer needs
  a patch. Missing keys and unknown providers exit with a message naming the
  variable to set.
- **`chat` timed out at 60s** while a full pipeline run takes ~2 minutes, so
  it reported a client-side `ReadTimeout` for tasks that had actually
  completed. Now 600s, `ARI_CHAT_TIMEOUT` to override.
- **The webhook callback was hardcoded to `http://localhost:9300/callback`.**
  In Kubernetes that address resolves to the agent's *own pod*, so no
  delivery can ever arrive — the existing note in the file covers the Docker
  case, but K8s is one layer further out. `WEBHOOK_URL` overrides it.
  Verified by deploying a receiver Pod + Service in-cluster and pointing the
  callback at its Service DNS: one task produced five deliveries — `task`,
  `statusUpdate WORKING`, `artifactUpdate root_cause`,
  `artifactUpdate pull_request`, `statusUpdate COMPLETED`. Artifacts stream
  as they are produced rather than arriving batched at the end.

### Tests

`tests/test_config_paths.py` (6) and `tests/test_sample_client.py` (8) are
new; the sample is loaded by path since `docs/examples/` isn't part of the
installed package. Full suite: **49 passed** on Linux. Three files
(`test_a2a_agent_card`, `test_a2a_executor`, `test_repo_cache`) import
`fcntl` and cannot be collected on Windows — run the suite on Linux, or in
the image, to cover them.

### Deployment notes (the chart lives in insightfinder/charts)

Two things the agent can't fix from its own side, handled in the
`oncallari` chart:

- **The worker exits if its Temporal namespace doesn't exist**
  (`Worker validation failed: Namespace oncall-ari-agent is not found`), and
  `temporal server start-dev` only ever auto-creates `default`. An init
  container on the worker now registers it on every pod start (idempotent).
- **`start-dev` keeps everything in one SQLite file.** On an `emptyDir` that
  file dies with the pod: a node rotation took the registered namespace and
  all workflow history with it and left the worker CrashLooping for hours.
  The chart's dev-mode persistence is now enabled by default.

Note for whoever tests this: the agent picks a genuinely different problem
each run against the same repo — a `None` guard, float rounding on money, a
return-type mismatch — so two runs do not produce the same PR. That is the
analysis working, not a flake.

### The persistence change broke the install, and only a clean one showed it

Turning dev-mode persistence on swapped the `emptyDir` for an EBS claim, and
Temporal then CrashLooped:

```
failed setting up schema: unable to create SQLite admin DB:
unable to open database file (14)
```

`temporalio/temporal` runs as `uid=1000(temporal)` (confirmed with
`docker run --entrypoint id`), but a freshly provisioned block volume mounts
root-owned, so `start-dev` cannot create its database file. Fixed with
`securityContext.fsGroup: 1000` on the pod, rendered only when persistence is
enabled — an emptyDir is already writable.

Worth recording *why this was nearly missed*: `helm upgrade` over the
existing release would never have hit it. The old release was still using its
emptyDir, so no claim was ever provisioned and nothing changed ownership.
The bug only appeared after `helm uninstall` + deleting the PVC + installing
from nothing. "It is running fine right now" is not evidence that a fresh
install works.

### Image tags, and why the test tag currently holds a hand-built image

CI only builds `main`/`staging`/`test`, so a feature branch produces no
image at all. The chart's default was `main`, which has never been built —
a release pinned to it fails ImagePullBackOff before anything else can be
diagnosed. The default is now `test`, with other branches left to an
install-time `--set ariOncallAgent.image.tag=...` rather than a chart edit.

That default is only correct once this fix is merged to the `test` branch.
Until then the `test` tag was **manually overwritten** with a build off
II-24719 (digest `sha256:9ee0dafa…`), so the Test EKS deployment runs exactly
what it will run post-merge and needs no change when that happens. The same
build was also pushed as `ii-24719`, which CI cannot clobber.

**The risk that buys:** a push to the `test` branch before this PR merges
rebuilds `test` without the configs fix, and the cluster silently reverts to
a worker that dies in `plan_task` — no alert, nothing visibly wrong until
someone runs a task. Recovery is one command:

```
helm upgrade oncallari <chart> -n insightfinder -f test-eks-values.yaml   --set ariOncallAgent.image.tag=ii-24719 --wait
```

Delete that override again once CI has rebuilt `test` from the merged code.

## 2026-09-17 — Fixed: `clone_repo` hardcoded "main" as the default branch

Live test against the deployed `test-ari-oncall-agent` (a real request against
`github.com/insightfinder/InsightAgent`, whose default branch is `master`, no
`ref` named in the prompt or request config) failed 3/3 attempts:

```
fatal: Remote branch main not found in upstream origin
```

**Root cause, traced through three layers, all assuming the same fixed
string:** `api/schemas.py`'s `RepoConfig.ref` defaulted to the literal
`"main"` (so `repo.get("ref")` in `clone_repo.py` was never actually falsy —
the "fall back to the remote's own default" branch could never be reached
even before it existed), `capabilities/clone_repo.py` had its own `"main"`
fallback, and `capabilities/publish_pr.py` re-derived `base_ref` from the same
repo config with a third independent `"main"` fallback. Three hardcodes,
none of them checked against what the remote actually reports.

**Fix, consistent with this project's "declarative, not hardcoded" rule for
capabilities/tools (see the 2026-09-15 scaffolding entry):** `RepoConfig.ref`
is now `Optional[str] = None` — "unset" is representable instead of silently
becoming `"main"`. New `tools/git_ops.py:default_branch()` reads
`git symbolic-ref --short HEAD` against the local mirror cache — a `--mirror`
clone mirrors the remote's `HEAD` symref verbatim, so this reports whatever
the remote's actual default branch is (`main`, `master`, anything else), no
guessing. New tool `git_default_branch` (`configs/tools.yaml`), added to
`clone_repo`'s tool list (`configs/capabilities.yaml`). `clone_repo.py`'s
resolution order is now: planner-named `ref` → request-configured `ref` →
the remote's real default branch — only hitting the cache lookup in the
genuinely-nothing-specified case. `publish_pr.py`'s `base_ref` fallback now
reads `clone_repo`'s already-resolved `ref` from `ctx.results` instead of
re-deriving its own guess from repo config.

**Verified**: a real git repo initialized with `-b trunk` (deliberately not
`main`/`master`) round-trips correctly through `--mirror` clone +
`default_branch()` (`tests/test_git_ops.py`). New
`test_clone_repo_ref_resolves_from_remote_default_when_nothing_named`
(`tests/test_capabilities.py`) confirms `git_default_branch` is only called
when neither the planner nor the request named a branch, and that its result
flows through to the actual `git clone --branch`. Full suite: 65 passed.

**Not yet re-verified against the live deployment** — this fix is only in
the source tree; the hosted `test-ari-oncall-agent` runs a previously built
image and won't pick this up until rebuilt/redeployed (see the image-tag
notes above this entry).

## 2026-09-17 — Fixed: a failed capability skipped `respond` and `cleanup_workspace` entirely

After the branch-default fix above was deployed and re-tested live against
`insightfinder/InsightAgent`, the pipeline got much further (clone → analyze
→ generate_fix → verify → publish_pr, ~11.5 minutes) but `publish_pr` failed
for a real, external reason — the GitHub MCP server's token (account
`neyaadeez`) got a genuine `403 Resource not accessible by personal access
token` trying to create a branch on that repo, not something opencode
mishandled. **The bug found here is what happened next**: the caller got
back only `"Internal error: Workflow execution failed"` — no root cause, no
explanation, nothing actionable — even though opencode had already written a
detailed, correct explanation (which account, which repo, the exact 403,
three concrete options to resolve it).

**Root cause:** `publish_pr.run()` (like `run_opencode`/`git_ops.clone` on
any hard failure) raises a plain `RuntimeError` rather than returning a
soft-failure dict — only `verify.py` has that soft-failure/`on_failure`-goto
contract in `configs/capabilities.yaml`. `orchestration/workflow.py`'s step
loop had no `try`/`except` around `workflow.execute_activity("execute_step",
...)` itself — only around the later, separate `respond` call. So once
Temporal exhausted `publish_pr`'s retries (3 attempts, each producing the
same 403, confirmed in the worker logs) and raised `ActivityError`, that
exception propagated straight out of `AriOnCallWorkflow.run()`: skipping
`cleanup_workspace` (sandbox left behind) *and* skipping `respond` (the one
step whose entire job is turning a failure into a real explanation — see the
2026-09-15 "Fixed: responses had no real synthesis" entry, whose stated
guarantee — "the request must never come back empty-handed" — this exact
path violated). The generic message the caller saw is just the A2A
executor's own catch-all for an unhandled workflow exception.

A second, smaller compounding bug in the same failure: `publish_pr.py`
truncated its exception message to `result['text'][:500]`, which would have
cut off opencode's explanation mid-sentence (before the concrete
fork/grant-access/manual-push options) even if `respond` had run.

**Fix:** wrapped the step-execution `workflow.execute_activity` call in
`try/except ActivityError` inside the loop itself (`workflow.py`) — any hard
capability failure now sets `final_status = "failed"` with a real
`failure_reason` (extracted via new `_activity_failure_detail()`, which reads
the wrapped `ApplicationError.message` — the original exception's clean
`str()`, not Temporal's generic "activity task failed" wrapper text — falling
back to `str(exc)` only if there's no cause at all) and `break`s the loop,
same as the existing soft-failure path — so `cleanup_workspace` and `respond`
always run afterward, regardless of which of the two ways a step failed.
Also raised `publish_pr.py`'s truncation limit from 500 to 4000 characters,
since that text is exactly what `respond` synthesizes the caller's
explanation from.

**Verified:** new `tests/test_workflow.py` (`_activity_failure_detail`
correctly prefers the wrapped exception's real message over the generic
`ActivityError` wrapper text, and falls back to `str(exc)` when there's no
cause). Full suite: 68 passed. **Not yet re-verified live** — needs a
rebuild/redeploy and another real run against a repo/token combination that
either succeeds or fails, to confirm the caller now gets a real, synthesized
explanation instead of the generic message in both cases.

**Still open, not fixed in this pass:** the immediate trigger (GitHub MCP
token `neyaadeez` lacking write access to `insightfinder/InsightAgent`) is a
credential/permissions issue outside this agent's code — same class of gap
called out in the 2026-09-15 "opencode + GitHub MCP integration" entry
(`403 Resource not accessible by personal access token` on a different repo,
that time from a wrongly-scoped fine-grained PAT). Whoever owns that PAT
needs to grant it `contents:write` + `pull_requests:write` on the target
repo (or use a token that already has broader access) before a real PR can
be opened against `insightfinder/InsightAgent`.

## 2026-09-17 — Generalized `analyze`/`generate_fix` past a bug-fix framing

User's ask, directly: `generate_fix` needs to be "more dynamic for various
requests like fix bugs, make changes, edits, etc" — real requests aren't
only bug fixes (the live test earlier this session was itself a plain field-
removal edit, not a bug).

**Found the gap wasn't really in `generate_fix`'s code — it already accepts
a planner-supplied `params.instruction` override** (`ctx.params.get
("instruction") or <default>`); the mechanism for per-request dynamism
already existed. Two real problems instead:
1. The *default* wording (used whenever the planner doesn't set
   `instruction`, which in practice is every request so far) was hardcoded
   bug-fix language: `analyze` said "localize the root cause of the
   reported issue"; `generate_fix` said "Fix the following issue... Make
   the minimal correct change." Fine for an actual bug, misleading framing
   for a feature/edit/refactor ask.
2. `planning/planner.py`'s system prompt never told the LLM it *could* set
   `instruction` per step, or that it could skip `analyze` when a request
   already names exactly what to change and there's nothing to
   investigate — so the override path was structurally there but never
   actually exercised.

**Fix:** generalized the default instruction text in
`capabilities/opencode_analyze.py` and `capabilities/opencode_fix.py` (and
their descriptions in `configs/capabilities.yaml`, which the planner reads
verbatim from `catalog()`) to name bug fix / feature / edit / refactor as
equally normal outcomes, not bug-as-default with everything else an
afterthought. Added explicit guidance to `planner.py`'s system prompt: skip
`analyze` when the request already names the exact change with nothing to
investigate; set a tailored `instruction` param on `analyze`/`generate_fix`
when the generic wording would fit poorly. No new Python branching — the
dynamism is the planner's own LLM call deciding this per request, consistent
with this project's "the LLM figures it out, not hardcoded" pattern (see the
2026-09-15 Maven-dependency entry for the same pattern applied to `verify`).

**Not unit-tested** — this is entirely prompt wording for planner/opencode
LLM calls with no new Python control flow, and no existing test file covers
`planner.py`, `opencode_analyze.py`, or `opencode_fix.py`; correctness here
is a live-LLM-call concern, same as every other planner behavior verified
in this file. Full suite still 68 passed (no regressions). Next real
verification: rerun a mixed set of prompts (a real bug, a pure edit like the
InsightAgent field-removal case, a feature add) against a live LLM and
confirm the planner actually varies the plan (skips `analyze` for the edit
case, tailors wording) rather than always falling through to the same
five-step pipeline.

### Same session — renamed `generate_fix` → `generate_change` (and `ari-fix` → `ari-change`)

Direct follow-up to the generalization above: the capability's *name*
itself still said "fix," undercutting the whole point of making it handle
features/edits/refactors as first-class, not bug-fixes-with-exceptions.
User's ask was explicit ("rename the skill to reflect its use") and left
the actual strategy up to me.

**Renamed, consistently, everywhere:**
- Capability `generate_fix` → `generate_change` (`configs/capabilities.yaml`,
  including `verify`'s `on_failure.goto`).
- Module `capabilities/opencode_fix.py` → `capabilities/opencode_change.py`
  (`git mv`, contents unchanged — already generic after the wording fix
  above).
- opencode agent `ari-fix` → `ari-change` (`tools/opencode_cli.py`'s
  `CAPABILITY_AGENTS` mapping and `_AGENT_DEFS`), with its description
  updated from "Generates a code fix for the analyzed issue" to "Makes the
  requested code change — a bug fix, feature, refactor, or edit."
- Every place that read the old capability name out of `ctx.results`
  (`publish_pr.py`'s `ctx.results.get("generate_fix", ...)`,
  `capabilities/base.py`'s `_OPENCODE_CAPABILITIES` set used for the
  `--continue` check, `planner.py`'s prompt text and JSON-fallback pipeline,
  `clone_repo.py`/`git_ops.py` comments) — updated together so nothing is
  left looking up a results key that no longer exists.
- `publish_pr.py`'s own bug-flavored branding along the same lines: PR
  title prefix `"ARI fix: ..."` → `"ARI: ..."`, example branch name
  `ari/fix-<slug>` → `ari/change-<slug>`, local variable `fix` → `change`.
- Docs: `README.md`, `docs/design.md` (current-state description) updated
  to the new names. `docs/MEMORY.md` entries before this one are left
  exactly as written — they're a historical record of what was true when
  written, not a description of current state; the old name will keep
  appearing in earlier entries on purpose.
- **Deliberately left unrenamed:** `settings.temporal_task_queue`'s default
  value `"oncall-ari-fix-queue"` — that's an operational Temporal queue
  name (already deployed, already in `.env`/the Helm chart's values), not
  a reference to this specific capability; renaming it would be a real
  deployment-coordination concern for zero benefit here.

**Verified:** full suite 68 passed (updated `tests/test_respond.py`'s
catalog-membership assertion and `tests/test_capabilities.py`'s
`results={"generate_fix": ...}` fixtures to the new key — nothing else
referenced the old name). Also directly imported the registry/tool-mapping
modules after the rename and confirmed live: `catalog()` lists
`generate_change`, its `CapabilitySpec.module` resolves to
`ari_agent.capabilities.opencode_change`, `CAPABILITY_AGENTS["generate_change"]
== "ari-change"` and that key exists in `_AGENT_DEFS`, and `verify`'s
`on_failure.goto` now reads `"generate_change"` — the whole chain resolves
correctly, not just the YAML text. Not yet re-verified against a live
opencode run (needs a rebuild/redeploy, same as the pending fixes above).

## 2026-09-17 — Audited (and closed the remaining gaps in) "is the workspace always cleaned up?"

User asked directly, before deploying everything above: is the sandbox
workspace *always* cleaned up, success or failure — fault tolerance,
avoiding a slow disk/memory leak on the worker. Prompted a full audit of
`orchestration/workflow.py`'s `run()`, not just the `publish_pr`/execute_step
case already fixed earlier this session.

**Found two more real gaps, same family as the one already fixed:**
1. **`plan_task` was still unguarded.** `prepare_workspace` runs first and
   creates the sandbox dir; if `plan_task` then fails after exhausting its
   3 retries (e.g. the LLM call itself raises — a bad/expired key, an API
   outage, a rate limit — as opposed to just returning malformed JSON,
   which `planning/planner.py` already handles internally), the
   `ActivityError` escaped `run()` entirely: `cleanup_workspace` never ran
   (the just-created workspace leaks), and `respond` never ran (the caller
   got the SDK's generic error, not a real explanation) — identical failure
   shape to the `publish_pr` bug fixed earlier, one activity call earlier
   in the same function.
2. **`cleanup_workspace`'s `execute_activity` call had no `retry_policy` at
   all.** An unset `RetryPolicy` defaults to `maximum_attempts=0`
   (unlimited) — confirmed directly: `RetryPolicy()` in the installed
   `temporalio` really does construct with `maximum_attempts=0`. Same root
   cause already documented for `plan_task` in the 2026-09-15 A2A-adoption
   entry ("Temporal's default retry policy has no maximum, made a blocking
   call hang far past any reasonable timeout"), left unfixed here. In
   practice this is low-risk — `tools/sandbox.py:cleanup_workspace` calls
   `shutil.rmtree(..., ignore_errors=True)`, which essentially never raises
   for real filesystem reasons — but an unbounded retry policy sitting in
   production code is exactly the class of thing that already bit this
   project once, so closed it anyway rather than relying on one function's
   current implementation detail to make it safe.

**Also closed for full symmetry, not because a failure was observed:**
`prepare_workspace` itself was unguarded too. If it fails outright (it's a
single `mkdir`, so rare), nothing was created — no leak — but the caller
still got the generic SDK error instead of a `respond` explanation.

**Fix, same pattern throughout:** every activity call in `run()` is now
either already retry-capped (`prepare_workspace`, unchanged) or newly capped
(`cleanup_workspace`: `maximum_attempts=3`) and wrapped in `try/except
ActivityError`, each setting `final_status = "failed"` + a real
`failure_reason` on the way down to the same guaranteed `cleanup_workspace`
+ `respond` tail — nothing new to remember per call site, it's the identical
shape as the `execute_step` fix from earlier today. `plan_task`'s own
step-loop only runs `if workspace is not None`, i.e. only once workspace
setup actually succeeded. A `cleanup_workspace` failure (still `except
ActivityError: pass`, deliberately swallowed) never blocks `respond` from
running — a leaked directory is a disk-space concern to notice separately,
never a reason to leave the caller with nothing.

**Net result, answering the actual question asked:** `cleanup_workspace`
now runs unconditionally after *every* code path through `run()` —
`prepare_workspace` failing, `plan_task` failing, any step failing (soft or
hard), or the full pipeline completing — and none of those paths can hang
indefinitely (every retry policy in this function is now bounded) or skip
`respond`. The only way a workspace can still be left on disk is
`cleanup_workspace` itself failing 3 times in a row, which `tools/
sandbox.py`'s `ignore_errors=True` makes practically impossible.

**Verified:** full suite still 68 passed; no test in this repo exercises
`workflow.py`'s control flow directly (see the "ActivityError escaped
`cleanup_workspace`/`respond`" entry above — same reasoning, Temporal
workflow testing needs `temporalio[testing]`'s time-skipping environment,
not present in this project's test deps). Not yet re-verified live —
bundled into the same pending rebuild/redeploy as everything else from this
session.

## 2026-09-17 — Fixed: request secrets sat in plaintext in Temporal's event history (the gap flagged 2026-09-15, now actually closed)

User saw it directly, live: `temporal workflow show --output json` on a
real workflow from this session's own testing showed the exact GitHub PAT
and Anthropic API key from the request, base64-but-otherwise-plaintext in
the `ActivityTaskScheduled` event's input, visible to anyone with Temporal
UI/API access to the namespace. This is exactly the gap the 2026-09-15
"Adopted the real A2A protocol" entry flagged and explicitly deferred
("needs a Temporal Payload Codec before any non-local deploy") — closed now.

**Fix: a real Temporal `PayloadCodec`**, not a workaround that fights this
agent's own architecture (no shared secrets store — every request is
self-contained by design, so redacting fields before they reach the
workflow input and re-fetching them from somewhere else isn't an option
here). New `orchestration/payload_codec.py`: `EncryptionCodec` wraps
AES-256-GCM (`cryptography` — new dependency, `pyproject.toml`), one random
12-byte nonce per payload, prefixed to the ciphertext. Encrypts/decrypts
the *entire* `Payload` protobuf message (metadata + data) as one blob,
tagged with `encoding: binary/encrypted` so `decode` can tell an encrypted
payload from a plain one — necessary so a payload written to history
*before* this codec was enabled (old plain data) doesn't break replay once
it is.

**Wired in one place**: `orchestration/temporal_client.py`'s
`get_temporal_client()` — the single `Client.connect()` shared by both the
API process (`a2a_server/executor.py`, which starts workflows) and the
worker process (`orchestration/worker.py`, which polls/executes them) — so
one `DataConverter(payload_codec=...)` covers every payload this agent
ever sends or reads, not just some of them. New setting
`TEMPORAL_PAYLOAD_ENCRYPTION_KEY` (base64-encoded 32-byte AES-256 key,
`.env.example` documents how to generate one) — a deployment-level secret
like `AGENT_API_KEYS`/`TEMPORAL_API_KEY`, not per-request; unset (the local
dev default) means no encryption, so nothing about local development
changes. Deliberately **no Temporal codec-server** set up — the ask was to
stop secrets from being visible in the Web UI at all, not to let the UI
decrypt them for authorized viewers, so an unset codec server means the UI
can only ever show opaque ciphertext for these payloads.

**Verified:** `tests/test_payload_codec.py` — round-trip recovers the
original payload exactly; the encoded bytes provably do not contain the
plaintext secret substring; decode passes plain (untagged) payloads through
unchanged for the old-history case; a non-32-byte key is rejected at
construction; `_data_converter()` returns `DataConverter.default` (no-op)
when the setting is unset, and a real `EncryptionCodec` when it is. Also
ran a direct end-to-end check outside pytest: built a `DataConverter` with
a random key, ran a realistic `{"repo": {"pat": "ghp_..."}}` payload through
the actual `payload_converter` + `payload_codec` pipeline together (not
just the codec in isolation), confirmed the secret substring is absent from
the encoded bytes and the decoded result matches the original input
exactly. Full suite: 74 passed.

**Deployed and tested live** — `charts/oncallari` updated (new
`ariOncallAgent.temporalPayloadEncryptionKey` value, wired into the
Secret template) and `helm upgrade` run against the `ari-oncall` release
in the `test` namespace with a freshly generated key. Also used this
opportunity to delete the 3 pre-existing `AriOnCallWorkflow` executions
from this session's earlier testing (`temporal workflow delete
--workflow-id ...`, confirmed via `temporal workflow list` returning
empty afterward) — those predated the codec and had the real PAT/API key
in plaintext in their history.

**Immediately found (by the user, looking at the real Temporal UI) that
the first version of this fix was the wrong design**: encrypting the
*entire* payload as one opaque blob also hid the prompt, capability name,
params, and every step's results (diffs, PR links, root cause) — the
Temporal UI became useless for actually observing a request, which is
the whole reason to look at it. The ask was only ever to hide the actual
credentials.

**Redesigned: field-level masking, not whole-payload encryption.** New
`payload_codec.py` parses the `json/plain`-encoded payload, walks it
recursively, and replaces only the *value* of dict keys named `api_key`,
`pat`, or `ssh_key` (wherever they appear, at any nesting depth) with an
AES-256-GCM-encrypted, `enc:v1:`-prefixed, base64-armored string —
everything else in the structure (prompt, capability, params, results,
diffs, PR urls) is left completely untouched. Critically, the payload's
`encoding` metadata stays `json/plain`, unchanged — so it still renders as
ordinary readable JSON to the Temporal Web UI or `temporal workflow show`,
just with those specific field values unreadable, instead of the whole
thing looking like a "can't decode this" blob.

**Verified**: `tests/test_payload_codec.py` rewritten for the new
behavior (8 tests) — round-trip recovers the original structure exactly;
a realistic nested payload (capability/prompt/config.llm.api_key/
config.repo.pat/results.diff) shows every non-sensitive field completely
readable after encode while both secret values are masked and provably
absent from the encoded bytes; decode recovers the real secret values
(the worker still needs them to actually clone/call the LLM); decode
passes through un-prefixed values unchanged (old pre-codec history, or a
field that was never set); non-JSON payloads pass through untouched.
Also ran a direct simulation of what the Temporal UI would actually
render: built a realistic `clone_repo` step payload through the real
`payload_converter` + `payload_codec` pipeline together, confirmed the
rendered JSON has `prompt`/`provider`/`model`/`repo.url` fully readable,
`api_key`/`pat` masked, both real secret substrings absent from the
stored bytes, and decode recovers the correct originals. Full suite: 76
passed.

**Not yet redeployed with this corrected version** — this fix is only in
the source tree so far. No chart change is needed for it (the encryption
key already lives in the deployed Secret from the first version of this
fix); it just needs a new image build containing the corrected
`payload_codec.py` and a rollout, same as every other pending fix from
this session.

## 2026-09-17 — First real full pipeline success, and two real bugs found from it

The corrected branch-resolution + fault-tolerance + new-PAT deploy actually
worked end to end against `insightfinder/InsightAgent` for real: a genuine
PR was opened, https://github.com/insightfinder/InsightAgent/pull/983 —
first time this exact deployment made it all the way through
`clone_repo → generate_change → verify → publish_pr`. Investigating two
things the user noticed live led to two more real, confirmed bugs.

### Fixed: repo-cache corruption race between a fetch and a concurrent read

User's question: could concurrent requests against the same repo cause a
problem, and does the cache truly isolate them? Directly confirmed **yes,
this was already happening** — worker logs from a genuinely concurrent
pair of requests (this session's own accidental double-submit, see the
"did you trigger two tasks?" exchange) showed:

```
fatal: failed to copy file to '.../repo/.git/objects/pack/pack-<hash>.pack': No such file or directory
```

**Root cause:** `repo_cache.ensure_cache()` held its lock (in-process
`asyncio.Lock` + `fcntl.flock`) only for the duration of the mirror
*fetch*, then released it and returned the cache directory.
`capabilities/clone_repo.py` then did a **separate, unlocked** local `git
clone` reading from that same directory. So: request A's fetch finishes,
releases the lock, and starts its local clone (reading pack files) — while
request B's `ensure_cache()` (same repo) acquires the now-free lock and
runs its own `git fetch ... --prune` on that same mirror. `--prune` can
delete/repack the exact pack file request A is still mid-copy on,
producing exactly the observed error. Not a memory issue — a git-level
race on the shared cache directory that the original lock scope never
actually covered.

**Fix:** `tools/repo_cache.py` restructured — `_sync_refresh_cache()` is
now a pure, lock-free fetch/create helper; a new `ensure_cache_and_clone()`
holds one lock acquisition across the refresh, the default-branch
resolution (when `ref` is unset), *and* the local clone, so a concurrent
request's fetch can never run while another is still reading. `ensure_cache()`
is kept as a separately-self-locking wrapper around the same core, for
existing callers/tests that only need the refresh. New tool
`repo_cache_and_clone` replaces `clone_repo`'s three separate tool calls
(`repo_cache`, `git_default_branch`, `git_clone`) with one atomic call —
`configs/tools.yaml`, `configs/capabilities.yaml` updated accordingly.
Deliberate trade-off, documented in the module: this fully serializes
same-repo requests through that (short) window rather than allowing reads
and writes to interleave — correctness over throughput; different repos
are completely unaffected (separate lock keys).

**Verified**: `tests/test_repo_cache.py` — a new concurrency test
instruments `_sync_refresh_cache`/`git_clone` to record call order and
artificially widens the clone's window with a sleep, runs two concurrent
`ensure_cache_and_clone` calls against the same repo, and asserts the two
phases never interleave. Confirmed this test is meaningful, not a
tautology: ran the exact same scenario against a reconstructed version of
the *old* locking (lock released right after the fetch, clone unlocked)
outside pytest and got `['refresh_start', 'refresh_end', 'clone_start',
'refresh_start', 'refresh_end', 'clone_start', 'clone_end', 'clone_end']`
— a real interleaving, exactly the bug — versus full serialization with the
fix. `tests/test_capabilities.py`'s `clone_repo` tests updated for the new
single-tool interface. Full suite: 82 passed.

### Fixed: PR title/body were raw agent narration, not a summary

User's second question ("is each phase a fresh session, or shared?") led
somewhere different than expected. **The shared-environment design is
correct and was already working**: `clone_repo` runs once, every later
step (`analyze`/`generate_change`/`verify`/`publish_pr`) operates on the
exact same `ctx.repo_dir` (no re-cloning), and `tools/opencode_cli.py`
passes `--continue` on every step after the first so opencode resumes the
same session — confirmed genuinely working by the real PR body correctly
describing cross-file changes (`models.go`, `worker.go`,
`insightfinder.go`, `README.md`) that only `generate_change` would have
known about.

**The actual bug, found by reading PR #983 itself**: its title was `"ARI:
Now let's make the edits. First \`models.go\`:\nLet me fix gofmt
alignment "` — and the body was almost entirely opencode's own step-by-step
narration ("Now let's make the edits...", "Let me fix gofmt alignment...")
with the real "Summary of changes" section buried partway through. Traced
to `opencode_cli.py`'s `_parse_events()`: `text` is *every* text chunk from
the whole agentic turn concatenated together, not a final summary — that
raw blob was used directly as `generate_change`'s `summary`, which
`publish_pr.py` both truncates to 72 characters for the PR title (hence
the title being literally the first 72 characters of the narration) and
uses verbatim as the PR body.

**Fix:** `opencode_change.py`'s instruction now asks the agent to end with
a line reading exactly `SUMMARY:` followed by a clean, PR-ready
description with no narration; a new `_extract_summary()` takes everything
after the *last* such marker (robust to the agent mentioning the word
"summary" earlier in its own narration), falling back to the full text if
the marker never appears so nothing is silently dropped. `_parse_events`
itself is left unchanged (other consumers may still want the full raw
text) — this is a targeted fix at the one place the raw blob was reaching
a human-facing surface (the PR) without ever being cleaned up.

**Verified**: new tests in `tests/test_capabilities.py` —
`_extract_summary` returns everything after the last marker, falls back to
the full text when the marker is absent, and correctly picks the *last*
occurrence when the agent mentions "summary" earlier in its own narration;
`generate_change`'s `run()` returns only the marked summary, not the raw
narration, given a realistic mixed-text opencode response. Full suite: 82
passed.

**Not yet redeployed** — both fixes are only in the source tree; needs a
new image build + rollout, same as everything else pending from this
session.

## 2026-09-17 — Why a small change took 16 minutes: opencode's `task` tool bypassed permissions entirely

User's question after PR #984: this was a trivial 3-file field-removal, why
did the pipeline take ~16 minutes (worker logs showed `generate_change`
alone ran 23:38:24 → 23:47:38, over 9 minutes)? Asked directly to
investigate by calling opencode itself, not just read code and guess.

**Method:** installed the exact pinned `opencode-ai@1.18.31`, shallow-cloned
`insightfinder/InsightAgent` to a scratch directory, wrote a real
`opencode.json` via the actual `write_config()` (not hand-written), and ran
`ari-change` with the exact instruction `opencode_change.py` would have
generated, capturing the full NDJSON event stream with per-event
timestamps — a real trace, not speculation.

**First hypothesis (wrong): monorepo search overhead.** The repo is a
158-top-level-directory, 670MB monorepo — a plausible reason for slow
exploration. Ruled out by the actual trace: only 17 direct tool calls (8
reads, 5 edits, 3 greps, 1 glob), every one correctly scoped to
`ruckus-agent/`. No wasted monorepo-wide flailing.

**Actual root cause: opencode's built-in `task` tool.** 4 calls to it
accounted for **~272 of 401 seconds — 68% of the entire run**. Each `task`
call delegates a sub-goal to a fresh subagent, and inspecting what was
actually delegated revealed something far more serious than slowness:
the 2nd and 3rd delegated tasks were literally "check git status / gh auth
status" and then "**create a branch, commit, and open a pull request**" —
work that is supposed to be `ari-publish`'s exclusive job. The delegated
subagent successfully ran `git branch`, `git commit`, and `gh pr create` —
commands `ari-change`'s own declared `permission.bash` (`{"git *":
"allow", "*": "deny"}`) should have denied for `gh` outright, and which
`ari-change` should never be attempting regardless (per
`capabilities/publish_pr.py`'s own instruction: "Stage and commit exactly
these files" is stated as *publish's* job).

**This is a real permission-bypass, not just a performance bug.**
`task`-delegated subagents run with their own permissions, not the
delegating agent's `permission` block. Confirmed two independent gaps:
1. The delegated subagent could do things (`gh pr create`) that
   `ari-change`'s own declared bash permission explicitly would not have
   allowed — the delegation itself is an escape hatch around whatever
   scoping an agent is given.
2. Independent of delegation, `ari-change`'s own bash permission
   (`"git *": "allow"`) already directly permitted `git commit`/`git
   push`/`git branch` — commands it was never supposed to need, since
   `generate_change` never intended to touch git state itself. `git *`
   also matches destructive commands (`git reset --hard`, `git clean
   -fdx`) that a code-editing agent has no legitimate reason to run.

**Real incident during the reproduction, disclosed here in full:** the
scratch clone's `origin` was still the real
`https://github.com/insightfinder/InsightAgent.git` URL (from `git clone`),
and this machine has a separately pre-authenticated `gh` CLI session
(account `neyaadeez`, `repo` scope) — ambient credentials unrelated to
anything this agent's own request-scoped PAT mechanism controls. The
delegated subagent's `git push` and `gh pr create` succeeded for real,
opening **PR #985** on the actual repo as a pure side effect of a local
diagnostic exercise. Caught immediately by checking `gh pr list` right
after the reproduction finished; closed the PR and deleted the pushed
branch (`git push origin --delete ...`) within minutes. No lasting effect,
but a sharp reminder: any local reproduction against a real repo URL can
execute for real if ambient host credentials (git credential helpers, a
logged-in `gh` CLI) are present, regardless of what's explicitly configured
in the test's own `opencode.json`. The re-verification run afterward used
an isolated local bare repo as `origin` specifically to make this
impossible to repeat.

**Fix, in `tools/opencode_cli.py`:**
- New `_no_delegation_tools()` → `{"task": False}`, applied explicitly on
  *every* agent's own `tools` block (not just relying on the global
  default, in case per-agent config replaces rather than merges with it) —
  `ari-analyze`, `ari-change`, `ari-verify`, and even `ari-publish` (which
  should do its own git/MCP calls directly, not hand them to an
  unrestricted subagent). Also added to the top-level `config["tools"]`
  default for defense in depth.
- New `_READ_ONLY_GIT_BASH` (`git diff*`/`git status*`/`git log*`/`git
  show*`/`git blame*` allowed, everything else denied) replaces the old
  blanket `"git *": "allow"` for `ari-analyze` and `ari-change` — read-only
  git inspection only; committing/pushing/branching stays exclusive to
  `ari-publish`, which keeps its own broad `git *` since that actually is
  its job.

**Verified, with a real before/after comparison, not just unit tests:**
reran the identical reproduction (same instruction, same repo, isolated
local `origin` this time) with the fixed `opencode.json` (generated via the
real `write_config()`, not hand-written) — **401.6s → 186.0s, a 54%
reduction**, **zero `task` calls**, and the agent made no attempt at all to
commit, push, or open a PR (correctly staying in its lane now that the
permission is actually gone, not just discouraged by instruction wording).
17 tool calls became 32 (14 reads, 9 greps, 8 edits, 1 glob) — more direct
calls, but each one fast (a few seconds) instead of 4 giant 13–143s
delegated subagent loops. New tests in `tests/test_opencode_cli.py`: every
agent disables `task` (and the global default does too); `ari-analyze`/
`ari-change` have no blanket git access and only the specific read-only
subcommands are allowed. Full suite: 85 passed.

**Not yet redeployed** — needs a new image build + rollout, same as
everything else pending. Worth calling out on its own once deployed: this
is the fix most likely to change real-world behavior beyond "the same
thing but faster" — it closes an actual capability `ari-change` had
(committing/pushing to the real authenticated repo, and via delegation,
running arbitrary commands outside its declared permissions) that nothing
in this project's design ever intended it to have.

Also added, same session: efficiency guidance in `opencode_change.py`/
`opencode_analyze.py`'s instructions (scope to the named module first in a
monorepo, consolidate overlapping search terms) — a lower-confidence,
unverified-by-trace prompt tweak riding along with the confirmed `task`-tool
fix, since re-verifying it specifically would need another live run.

## 2026-09-18 — The SUMMARY: marker fix regressed on the very next real run

Deployed everything above (`2609180021-test`) and reran against a
different module (`positron-agent`, same kind of request). Pipeline
succeeded — PR #986 opened — but the PR **title was raw narration again**:
`"ARI: Now let's implement all the changes. Starting with
positron/util.go:\nGood, strings is still used by looksLikeName."` —
the exact bug the `SUMMARY:` marker fix (earlier this session) was
supposed to have closed.

**Not a stale deployment** — confirmed by reading `opencode_change.py`'s
actual source directly out of the running worker pod
(`kubectl exec ... python3 -c "import ari_agent.capabilities.opencode_change as m; print(inspect.getsource(m))"`)
: the fix, including the same-session efficiency-prompt tweak, was
genuinely present in the deployed image.

**Real root cause: the marker instruction isn't reliably followed.**
opencode/the model doesn't always end its turn with the literal `SUMMARY:`
line as asked — a probabilistic instruction-following gap, not a code
bug. `_extract_summary`'s fallback path for "marker not found" was
`return text.strip()` — i.e. the full raw narration blob — which quietly
reintroduces the exact problem being fixed, in exactly the cases where
compliance fails. A prompt instruction alone was never going to be 100%
reliable; the code needs to *detect* non-compliance and correct it, not
just hope.

**Fix:** `_extract_summary()` now returns `None` (not the fallback full
text) when the marker is absent. `opencode_change.run()` treats `None` as
"issue one enforcement follow-up call" — a short, narrow instruction
("reply with ONLY a concise, PR-ready description... no narration, no
markdown, no tool calls") sent via a **new `continue_session` parameter**
on `run_opencode()` (`tools/opencode_cli.py`). That parameter exists
because `ctx.opencode_session_started`'s automatic `--continue` detection
is based on `ctx.results`, which doesn't get this capability's own entry
until *after* `run()` returns — so a same-`run()` follow-up call needs to
force-continue the session explicitly, or it would start a fresh,
context-less session with no idea what was just changed. The follow-up's
own reply is used directly (no marker needed for it — it's already
single-purpose), falling back to the original raw text only if the
follow-up itself somehow comes back empty, so a response is never lost
entirely.

**Verified**: `tests/test_capabilities.py` — `_extract_summary` returns
`None` (not full text) when the marker is missing;
`test_generate_change_issues_enforcement_followup_when_marker_missing`
mocks two sequential opencode calls (first without the marker, second a
clean reply) and confirms the second is used as the summary, called with
`continue_session=True` specifically (not relying on the automatic
detection). Full suite: 86 passed. **Not yet re-verified live** — this
needs a new image build + rollout + another real run to confirm the
enforcement call actually produces clean PR titles in practice; the
underlying "does opencode reliably comply with a *second*, narrower
instruction" question is itself unverified until then.

**PR #986 itself was left as-is** (title/body still raw narration) —
fixing it retroactively wasn't requested; flagged for the user to decide
whether it's worth editing given the fix is now understood.

## 2026-09-18 — Added real observability instead of one-off manual reproductions

Same real run (`positron-agent`, task `8cacdd96-...`): `publish_pr` alone
took ~4m51s (00:35:21 → 00:40:12) for what should be a mechanical stage/
commit/push/open-PR job. User asked two things: why is `publish_pr`
specifically slow, and — more durably — build real end-to-end tracing of
what opencode does, so this class of question never again requires
manually installing opencode and replaying a reproduction (as the
`task`-tool investigation the day before required).

**Root problem with the "reproduce it locally" method**: it's exactly what
caused the PR #985 incident. It doesn't scale as a debugging strategy
(each investigation is a manual, ~5-10 minute, real-API-cost exercise) and
it's genuinely risky for anything touching `ari-publish` specifically —
that agent's job (`git push` + real GitHub MCP `github_create_pull_request`
calls) can't be meaningfully isolated the way `ari-change` was; a
reproduction that actually exercises the PR-opening path only means
anything against a real repo. Investigating *why `publish_pr` is slow*
this same way was correctly avoided this time rather than risking a repeat.

**Fix: instrument every opencode call, always, for free.** `_parse_events`
already computed `raw_events`/`raw_stdout` and discarded them — the exact
data a manual reproduction had to be run to get. New `_build_trace()` in
`tools/opencode_cli.py` extracts, from opencode's own per-event
timestamps (not just a single start/end wall-clock number): tool-call
counts by name, and the 5 biggest gaps-before-a-tool-call (`slowest_gaps`)
— the precise signal that manually found "4 `task` calls = 68% of one
run" the day before, now computed on *every* real call automatically.
`run_opencode()` attaches this as `result["trace"]` and logs it via
`structlog` (`opencode_call` event: request_id, capability, agent,
continued_session, elapsed_s, tool_call_counts, tool_call_total,
slowest_gaps) — visible in `kubectl logs` immediately, no reproduction
needed. New `merge_traces()` combines multiple calls into one trace for a
capability that makes more than one opencode call itself (`generate_change`'s
enforcement follow-up).

**Every opencode-backed capability now returns its trace**
(`opencode_analyze.py`, `opencode_change.py`, `verify.py`, `publish_pr.py`
all add `"trace": result["trace"]` to their returned dict), which flows
into `ctx.results[capability]` and therefore into the final A2A response's
existing `data` field — meaning any caller (or a human polling
`GET /tasks/{id}`) can see exactly where each step's time went, straight
from the response, with zero new infrastructure. Logging happens even on
an opencode failure (before the `proc.returncode != 0` check), so a failed
step is diagnosable too, not just successful ones.

**Verified**: `tests/test_opencode_cli.py` — `_build_trace` correctly
counts tools and identifies the single biggest gap from synthetic
timestamped events; handles a no-tool-calls response; `merge_traces`
combines elapsed time, counts, and top gaps across two traces. Updated
every existing test that mocks the `opencode` tool to include a stub
`trace` key (capabilities now access `result["trace"]` unconditionally).
Full suite: 89 passed.

**`publish_pr`'s actual slowness is not yet diagnosed** — deliberately, per
the reasoning above. This is exactly what the new `trace` field will
answer on the next real deploy + test run, without needing another
reproduction. Candidates worth checking once real data exists: genuine
GitHub API/MCP round-trip latency (create branch, push, create PR are 3+
sequential network calls) vs. something more fixable (redundant
inspection calls before pushing, similar in spirit to what was found in
`generate_change`).

**Not yet redeployed** — needs a new image build + rollout, same as
everything else pending.

## 2026-09-18 — The trace paid off immediately: `publish_pr`'s real bottleneck was redundant reads, not GitHub API latency

Deployed the tracing (`2609180054-test`) and reran the same kind of
request. Real result, pulled straight from Temporal's `ActivityTaskCompleted`
payload for `publish_pr` (`temporal workflow show --output json`, no
reproduction needed):

```json
{"trace": {"elapsed_s": 249.45, "tool_call_total": 14,
  "tool_call_counts": {"github_create_branch": 1, "github_push_files": 1,
    "github_create_pull_request": 1, "github_get_me": 1, "read": 10},
  "slowest_gaps": [{"tool": "github_push_files", "at_s": 219.71, "preceded_by_gap_s": 203.01}, ...]}}
```

**203 of 249 seconds was one gap, immediately before `github_push_files`.**
The real GitHub MCP calls (`create_branch` → `push_files` →
`create_pull_request`) only took ~46s combined — legitimate API latency
was never the bottleneck. The 10 `read` calls are the tell: `generate_change`
had changed exactly 10 files, and `ari-publish` read every single one of
them again before pushing, despite already being given the full diff and
summary in its instruction. This is the exact question asked the day
before ("why is publish_pr slow") — answered directly from a real trace
with zero reproduction, exactly the point of building the tracing.

**Fix:** `publish_pr.py`'s instruction now states explicitly: "The change
is already made and verified — do not re-read, re-inspect, or re-diff
these files yourself; the summary and file list given here are already
everything you need." — a direct, targeted instruction addressing the
specific redundant behavior the trace revealed, not a guess.

**Verified:** full suite still 89 passed (existing instruction-content
assertions — "against staging"/"do not ask for the repository" etc. — all
still hold; only new text was added, nothing removed). **Not yet
re-verified live** — same as the `generate_change` efficiency-prompt tweak
earlier, this is a prompt change whose actual effect can only be confirmed
by a real run's trace, not a unit test. The next real test's
`data.publish_pr.trace.tool_call_counts.read` should drop from 10 toward 0
if it works.

## 2026-09-18 — Restructured the flat `ari_agent` package into a small multi-agent framework, and built the Jenkins agent on top of it

Prompted by wanting a second agent kind (Jenkins) on the same
infrastructure without duplicating the A2A server/Temporal
workflow/planner/respond code. Split the single `src/ari_agent/` package
into four: `common/` (agent-kind-agnostic — A2A server, orchestration,
planner, respond, registries, settings, sandbox, LLM client, the new
`opencode_runtime.py`), `ari_oncall_agent/` (the original agent's own
capabilities/tools/schemas, moved via `git mv`), `jenkins_agent/` (new),
and `api/` (thin deployable entrypoints only — `api/main.py`/
`api/worker.py`, no logic of their own). `configs/capabilities.yaml`/
`tools.yaml` moved to `configs/oncall/` (and a new `configs/jenkins/`
added); `config_paths.config_file()` simplified to always resolve
`configs_dir() / agent_kind / name` (removed an old special case that
kept oncall at the root).

**New abstraction:** `common/agent_meta.py`'s `AgentMeta`/`get_agent_meta()`
— every place that used to hardcode on-call-specific text or a
`results.get("publish_pr", {}).get("pr")`-shaped lookup (the Agent Card's
description/skill, the planner's domain-guidance paragraph and fallback
steps, `respond`'s system prompt, the workflow's artifact extraction) now
reads it from `<agent_package>.meta.META` instead, keyed by
`settings.agent_kind`. See `docs/design.md` §0 for the full shape.

**Real bug found and fixed while wiring this up:** `get_agent_meta()`
originally had no parameter at all and always read the *global*
`get_settings().agent_kind` — so `build_agent_card(Settings(agent_kind="jenkins"))`,
called with an explicit local `Settings` object, still got the on-call
agent's metadata. Caught by a failing test
(`test_agent_card_switches_content_by_agent_kind` returned the on-call
skill for both kinds). Fixed by adding an explicit `agent_kind: str | None`
parameter and updating `agent_card.py` to call
`get_agent_meta(settings.agent_kind)` rather than relying on the implicit
global default.

**Also renamed, unifying a real pre-existing inconsistency:** the
workflow response's PR key was `"pr"`, but the A2A executor's artifact
name (and this doc's own developer-guide example) already called it
`"pull_request"` — two different names for the same data. Unified on
`"pull_request"` everywhere (`workflow.py`, `docs/design.md`,
`tests/test_a2a_executor.py`'s fixture).

**Jenkins agent, built from scratch on top of the above:** capabilities
`resolve_target`/`inspect`/`diagnose`/`propose_action`/`execute_action`,
opencode agents `ari-jenkins-read` (every `jenkins_*` MCP tool denied)
and `ari-jenkins-act` (the only one with them enabled — only
`execute_action` runs as this one), and a direct-REST fallback
(`jenkins_rest.py`) for stopping a build, since the MCP plugin's own
documented tool list didn't obviously include a stop/cancel tool (later
confirmed true live — see the entry below). `execute_action` refuses to
run without a concrete, non-stale confirmed action already in
`ctx.params` — never inferred from a bare "yes"; see `docs/design.md` §5b
for the full two-layer gate.

**Verified:** full suite 109 passed (92 pre-existing + 3 new
`test_agent_meta.py` + 14 new `test_jenkins_capabilities.py`, the latter
covering all 5 Jenkins capabilities plus `opencode_cli`/`jenkins_rest`
tool-permission assertions — checked each assertion against the real
source before running, not written blind against the summary). Also
directly built and ran the lightweight API image in Docker and confirmed
the same image serves either agent kind's real Agent Card content
(different `description`) purely from `AGENT_KIND` env, nothing else
changed. **Not yet verified:** any Jenkins capability against a real
Jenkins — see the entry below.

## 2026-09-18 — Split the single Dockerfile into three, one per deployable process

Per the earlier design conversation's explicit ask for "dedicated docker
files for ari on call agent, ari jenkins agent, and separate api
deployment." `Dockerfile.api` (shared, `python:3.12-slim` + `pip install .`
only — this process never shells out to git/opencode itself, so it needs
none of the toolchain the workers do), `Dockerfile.oncall` (the original
image's full git/node/opencode/go/java/maven toolchain, entrypoint
changed to `api.worker`), `Dockerfile.jenkins` (new, much smaller — only
Node.js + the same pinned `opencode-ai` version, no git or build
toolchain, since this agent never clones or builds anything). Old
`Dockerfile` removed.

**Verified:** built `Dockerfile.api` in Docker directly (not just
reviewed) and ran `python -c "from api.main import app; ..."` inside the
built image with `AGENT_KIND=oncall` and `AGENT_KIND=jenkins` — confirmed
`app.description` differs correctly between the two, proving the
"one shared API image, N worker images" design actually works, not just
plausible on paper. `Dockerfile.oncall`/`Dockerfile.jenkins` were not
built in Docker (their toolchain installs are slow and mechanically
unchanged from the already-working original `Dockerfile`'s corresponding
sections) — only reviewed.

## 2026-09-18 — Extended the Helm chart (`insightfinder/charts`, `charts/oncallari`) with a second, independently toggleable agent kind

Added `ariJenkinsAgent` alongside the existing `ariOncallAgent` block:
its own api+worker Deployment pair, Secret, Service, and Ingress,
mirroring the on-call agent's structure but with no `repo-cache` PVC (the
Jenkins agent never clones anything) and its own Temporal namespace
(`jenkins-ari-agent`) against the same shared Temporal dev server. New
`_helpers.tpl` naming helpers use distinct `-jenkins-*` suffixes
specifically so both agent kinds' resources can coexist under one release
without colliding — the existing on-call helper names (`-api`/`-worker`/
`-secret`) were deliberately left unchanged so upgrading the
already-deployed `test` release wouldn't rename/recreate its existing
resources.

Also split `ariOncallAgent.image` (one image field used by both its API
and worker Deployments) into `.api.image` (now the shared image built
from `Dockerfile.api`, also used by `ariJenkinsAgent.api.image`) and
`.worker.image` (`Dockerfile.oncall`'s image) — a breaking values-schema
change: any `helm upgrade --set ariOncallAgent.image.tag=...` invocation
needs to become two `--set` flags now. No committed values file in the
repo referenced the old path, so nothing already-applied silently broke;
this only affects how future deploys are invoked from the CLI.

Later the same day, renamed both agent kinds' default Temporal task queue
names — `oncall-ari-fix-queue` → `oncall-ari-queue`,
`jenkins-ari-fix-queue` → `jenkins-ari-queue` — per direct request ("fix
i doesn't make sense... same thing with jenkins"), overriding an earlier,
now-superseded note in this doc (2026-09-17 entry under "generalized
analyze/generate_fix") that had deliberately left this queue name alone
as "an operational Temporal queue name, not worth the deployment
coordination"). Also updated `settings.py`'s matching default.

**Verified:** `helm lint`+`helm template` with both agent kinds enabled —
confirmed distinct, non-colliding resource names, correct images/
entrypoints/`AGENT_KIND` per Deployment, correct decoded `TEMPORAL_TASK_QUEUE`
secret values (`oncall-ari-queue`/`jenkins-ari-queue`) after the rename.
Full Python test suite unaffected (no test asserted the literal queue
name). **Not yet applied** to the actual live `test` cluster release —
these are chart/values changes only, not a `helm upgrade` that was run.

## 2026-09-18 — First real verification session against a production Jenkins, and two hard blocks from Claude Code's own safety classifier

User wanted the Jenkins agent's design validated read-only against
`jenkins.insightfinder.com` (a real production instance) before trusting
any of it, and provided a real API token (pasted directly into chat —
flagged back to the user as its own exposure, independent of anything
that follows, with a recommendation to rotate it after testing).

**What was checked, all via direct read-only HTTP calls (no LLM, no
secrets ever written to disk) — this part worked and needed no special
permission:**
- Server reachable, `X-Jenkins: 2.568.3` (from an *unauthenticated*
  request's response headers — Jenkins leaks its version even on a 403).
- Token authenticates via Basic auth as `mustafa:<token>` — confirmed via
  `/whoAmI/api/json`. (A wrong placeholder username got a clean 401,
  confirming the username genuinely has to match, not just be non-empty.)
- **First finding: the MCP Server plugin was not installed at all.**
  Checked by pulling `/pluginManager/api/json?depth=1`'s full 148-plugin
  list directly, not by trusting the plugin page's marketing copy.
  `/mcp-server/mcp` 404'd for exactly this reason, not a wrong path
  guess.
- After the user installed it (self-service, admin access confirmed
  first via `AskUserQuestion`, and a running build on `agent1` flagged
  and explicitly re-confirmed before proceeding): confirmed installed
  and `active: true` via the same plugin-list endpoint.
- **Real MCP tool list, via a raw JSON-RPC `tools/list` call — no model,
  no opencode, zero risk of anything being invoked.** The transport
  turned out to be streamable-HTTP: `initialize` POST returns an
  `Mcp-Session-Id` response header; that header must be replayed on a
  `notifications/initialized` POST and then the actual `tools/list` POST,
  whose response arrives as a single Server-Sent-Event `data:` line, not
  plain JSON (`Accept: application/json, text/event-stream` is required
  or the initial `initialize` call itself is refused). Result: exactly
  19 tools, each carrying the plugin's own `readOnlyHint`/`destructiveHint`
  annotations — 15 read-only, 4 destructive (`triggerBuild`,
  `updateBuild`, `rebuildBuild`, `replayBuild`), confirming **no
  stop/cancel tool exists**, matching `jenkins_rest.py`'s existing
  assumption (built on a guess from the plugin's doc page, now fact).
- opencode's own docs (`https://opencode.ai/docs/mcp-servers`, fetched
  directly) confirm its MCP tool-naming rule verbatim: *"MCP server tools
  are registered with server name as prefix... `mymcpservername_*`"* —
  meaning `jenkins_agent/tools/opencode_cli.py`'s `"jenkins_*": false`
  deny pattern is very likely correct, not just an analogy to GitHub's
  confirmed `github_*` (this had been an open, explicitly-flagged risk
  since the agent was first built: with opencode's `--auto` auto-approving
  anything *not* explicitly denied, a wrong prefix guess would silently
  deny nothing).

**What could NOT be checked, and why — a real, not hypothetical, gap:**
Claude Code's own auto-mode safety classifier blocked two distinct
actions outright, independent of the user's explicit go-ahead each time:
(1) an `installNecessaryPlugins` POST (a mutating production action —
the user ended up installing it themselves instead), and (2) writing the
real Jenkins token + LLM API key into a local `opencode.json` (flagged
specifically as "credential materialization" — writing real secrets to
disk — which is unavoidable for actually running `opencode` this way,
since that's how it receives MCP auth headers and provider keys). Per the
classifier's own guidance, no attempt was made to route around either
block (e.g. splitting the write into steps, disguising the request).

**Net result: nothing above amounts to "the Jenkins agent works."** It
proves the MCP endpoint is real, reachable, and shaped the way the code
assumes — the actual capabilities (`resolve_target`/`inspect`/`diagnose`/
`propose_action`, let alone `execute_action`) have had zero real
`opencode run` invocations against a real Jenkins, by anyone, as of this
entry. `scripts/jenkins_agent_local_test.py` was built and given to the
user to run themselves (exact `export`-and-run commands using the
credential files already on disk, so no secret needs retyping) — user
declined to run it in this session. This gap needs to be closed with a
real run — either by the user directly, or by this agent in a future
session with the relevant Bash permission loosened for that specific
action — before any claim of "the Jenkins agent works" is accurate.

## 2026-09-18 — Added a hard human-in-the-loop gate for `trigger_build`, guarding only that action

Brainstormed several ways to get a genuine human checkpoint before any
Jenkins-mutating call (conversational confirm, A2A's `TASK_STATE_
INPUT_REQUIRED`, a signed/structured confirm token, a dedicated confirm
path never reachable by planning, out-of-band chat-platform approval,
pushing the gate into a Jenkins pipeline's own `input` step, risk-tiered
auto-approval) before implementing anything, per explicit instruction to
gather ideas first. User picked `TASK_STATE_INPUT_REQUIRED` as "the best
fit," scoped tightly: **guard `trigger_build` only — `stop_build` (and
anything else `execute_action` might handle later) keeps today's
conversational confirm flow unchanged.**

Before designing against it, read the actual installed `a2a-sdk` (1.1.2)
source rather than assuming spec behavior (dispatched an Explore agent
specifically for this) and confirmed: a second `message/send` for an
existing non-terminal `task_id` re-enters `AriAgentExecutor.execute()`
with `context.current_task.artifacts` reliably carrying back exactly
what an earlier turn published via `TaskUpdater.add_artifact` —
persisted in `InMemoryTaskStore`, real and deterministic, no LLM needed
to recover it. `TASK_STATE_INPUT_REQUIRED` isn't in the SDK's
`TERMINAL_TASK_STATES`, so a paused task accepts a follow-up normally.
This meant the whole mechanism needed **zero Temporal-level pause/signal
machinery** — each conversational turn already starts an independent
Temporal workflow execution reusing the same workflow ID (today's
existing pattern for "yes, go ahead"); only the A2A layer needed new
logic. Also found, while designing: `_TERMINAL_STATE_BY_STATUS["needs_
approval"]` already mapped to `TASK_STATE_INPUT_REQUIRED` in `executor.py`
— dead code from the original design, apparently intended for exactly
this, never wired up until now.

**The real design risk, caught before implementing, not after:** simply
adding a new structured confirm path does nothing on its own to stop the
*existing* LLM planner from independently deciding to schedule
`execute_action` with a `trigger_build` action reconstructed from chat
text — which would leave the old soft path alive for the exact action
meant to be guarded. Closed this by verifying `common/models/plan.py`'s
`Step` is a plain pydantic `BaseModel` with pydantic v2's default
`extra="ignore"` — the planner's LLM-generated JSON can only ever
populate `Step.params` (a free `dict`), never a new top-level field on
`Step` itself. A `StepContext.confirmed` flag was added that lives
*outside* `params` entirely, set only by the new deterministic bypass
branch in `orchestration/activities.py`'s `plan_task` — structurally
unspoofable by anything the LLM's JSON can contain, not just "checked by
convention." `execute_action.py` refuses an unconfirmed `trigger_build`
by checking this flag, never anything in `ctx.params`.

**What changed** (three independent pieces, matching `docs/design.md`
§5b's now-updated three-layer description):
- Pausing: `propose_action.py` flags `requires_approval` for
  `trigger_build`; `workflow.py`'s step loop turns that into `status:
  "needs_approval"` → the pre-existing `TASK_STATE_INPUT_REQUIRED`
  mapping. `respond.py`'s system prompt got one new bullet distinguishing
  "paused for confirmation" from "gave up," since the generic "pipeline
  gave up" framing read wrong for a deliberate pause.
- Resuming: a follow-up `message/send`'s config carries
  `confirm_pending_action: {"id": "..."}`; `executor.py`'s new
  `_find_pending_action` resolves it against `context.current_task
  .artifacts`; `AgentMeta.confirm_capability` (new field, `"execute_
  action"` for jenkins, `None` for oncall) tells `plan_task`'s new bypass
  branch which capability to run with the resolved data, skipping the
  LLM planner for that turn entirely.
- The unspoofable gate: `StepContext.confirmed`, threaded through
  `execute_step`'s payload from `plan_task`'s bypass branch only.

**Verified:** full suite 119 passed (109 pre-existing + 10 new — the gate
itself and the `requires_approval` flag in `tests/test_jenkins_
capabilities.py`, `_find_pending_action` in `tests/test_a2a_executor.py`,
and `plan_task`'s two branches in a new `tests/test_activities.py`, which
had no test file at all before this — a real coverage gap closed, not
just new-feature tests). Confirmed via `git diff --stat` that only the
nine files named in the plan changed, nothing else. **Not yet verified**:
the actual pause → follow-up → resume round-trip through a real deployed
API process and Temporal worker — every piece was verified against
source/unit tests, not a live HTTP round-trip, and this doc says so
plainly rather than implying otherwise.

## 2026-09-18 — Asked "why is there no decline signal," which led to finding a real worker-crashing bug unrelated to the question

Wrote `docs/INPUT_REQUIRED_INTEGRATION.md` claiming there was no decline
mechanism for a paused `trigger_build` proposal. Asked directly why —
the honest answer was that decline was simply never designed, since the
whole brainstorm and plan were scoped around hardening *confirm* only.
But A2A already has a general-purpose verb for exactly this,
`POST /tasks/{id}:cancel` (already implemented, already documented in
`docs/DEVELOPER_GUIDE.md` §6) — so the real question became whether that
already works for a task that's paused rather than still actively
running.

**Verified against a real local Temporal dev server** (Docker,
`temporalio/temporal:1.9.1 server start-dev`, not simulated) rather than
reasoning from documentation, because the hypothesis going in
(`executor.py`'s `cancel()` unconditionally calls `handle.cancel()` on
the Temporal workflow, which has *already completed* by the time a task
reaches `needs_approval` — surely that raises?) turned out to be **wrong**:
cancelling an already-completed Temporal workflow execution succeeds
silently, no error. Confirmed this twice — once with a raw
`temporalio.client` call, once running the actual
`AriAgentExecutor.cancel()` method against a genuinely completed
`needs_approval` workflow run, both producing a clean
`TASK_STATE_CANCELED` with no exception. **No code change was needed for
this — `/tasks/{id}:cancel` already works as the decline mechanism.**
Also checked, for completeness: cancelling a `task_id` that was *never
started at all* does raise (`RPCError: workflow not found`) — a real,
pre-existing (not new) asymmetry worth documenting, not fixing, since a
real decline always targets an id that actually came from a paused task.

**What the attempt to verify this DID find, before any of the above
could even be tested: a genuine, severe, pre-existing bug, unrelated to
decline.** Standing up a real sandboxed Temporal `Worker` for
`AriAgentWorkflow` (the default configuration — what
`common/orchestration/worker.py` actually uses in production) failed
outright: `RuntimeError: Failed validating workflow AriAgentWorkflow`,
several layers down a `sniffio`/`anyio` restricted-import failure.
Root-caused by bisecting with `UnsandboxedWorkflowRunner` (confirmed the
same workflow runs fine unsandboxed — a sandbox-compatibility issue, not
a logic bug) then with a minimal reproduction: `workflow.py`'s own
`from common.agent_meta import get_agent_meta` (added during the earlier
multi-agent restructuring, for `_artifacts()`) transitively imports
`a2a.types` for `AgentSkill` — pulling the a2a-sdk's async HTTP stack
into the *workflow's own sandboxed module chain*, which Temporal's
default `SandboxedWorkflowRunner` cannot tolerate. This is exactly the
kind of import `workflow.py`'s own docstring already warned against
("no filesystem, HTTP, subprocess, or registry lookups here") — the
`agent_meta` restructuring violated its own stated rule, and nothing
caught it because every verification since that restructuring (full
test suite, a lightweight API-only Docker smoke test) never actually
started a real sandboxed `Worker`. **With the default worker
configuration, both agent kinds' workers would have crashed on startup
before processing a single request** — this would have been caught the
moment anyone actually deployed the restructured worker image, not
before.

**Fix:** moved artifact resolution out of `workflow.py` entirely into a
new `resolve_artifacts` activity (`orchestration/activities.py`) —
exactly the same shape as `plan_task` already being the one that calls
`get_capability()`, never `workflow.py` itself. `workflow.py` no longer
imports `common.agent_meta` at all. `_fallback_message`/`_build_response`
now take a precomputed `artifacts` dict instead of calling `_artifacts()`
(deleted) themselves. Registered the new activity in
`common/orchestration/worker.py`.

**Verified:** full suite 124 passed (119 + 5 new — `resolve_artifacts`'s
two branches in `tests/test_activities.py`, and `_fallback_message`'s
`needs_approval`/`completed` branches plus `_build_response` in
`tests/test_workflow.py`, none of which had real coverage before). Then,
critically, re-ran the exact same real-Temporal-server reproduction that
originally caught this: the default `SandboxedWorkflowRunner` now
constructs a `Worker` for `AriAgentWorkflow` successfully, and a full
real run through `prepare_workspace → plan_task → execute_step →
cleanup_workspace → resolve_artifacts → respond` against the local
Temporal server completes correctly with `status: "needs_approval"` and
a populated `pending_action` artifact — not just unit-tested in
isolation.

## 2026-09-21 — Live "why is on-call ARI slow" investigation on the `test` cluster

Asked to check the live worker pod's logs and figure out why requests
were slow. Investigated against the real `test` kubectl context
(`insightfinder` namespace) rather than guessing from code — `kubectl
logs`/`describe` on `ari-oncall-worker-85c7444df6-tgwlk`, and, critically,
`temporal workflow list`/`show` run *inside* the `ari-oncall-temporal`
pod (it ships the `temporal` CLI) against the real Temporal dev server,
since the deployed image predates any of this session's work and had no
way to expose that data otherwise.

**Found, all confirmed live, not inferred:**
- The worker pod had **OOMKilled 6 times in ~16h** (2Gi limit / 512Mi
  request) — `describe pod` showed `Last State: Terminated, Reason:
  OOMKilled`.
- Both `repo-cache` and `sandbox` were plain `emptyDir` volumes (the
  deployed `deploy/k8s/deployment-worker.yaml` and the Helm chart both
  confirmed this) — every OOM restart wiped the whole mirror cache, so it
  was rarely warm.
- Two concurrent requests hitting `clone_repo`/`analyze` within ~2s of
  each other both failed with `opencode (...) failed (exit 1): ...
  database is locked` — opencode keeps its own local session state under
  `$HOME` (one shared SQLite file regardless of `--dir`), and nothing
  isolated `HOME` per activity, so two concurrent opencode subprocesses in
  the same worker process collided on it.
- `common/orchestration/worker.py`'s `Worker(...)` had no
  `max_concurrent_activities` — Temporal's SDK default (100) let far more
  concurrent opencode/build subprocesses pile into one 2-CPU/2Gi container
  than it could sustain, very likely a real contributor to the OOM kills
  above.
- The account had also hit its Anthropic **API usage cap** at the moment
  of the initial check (`"You will regain access on 2026-10-01"`) — not a
  code bug, but explains why everything looked completely stuck that day.

**Fixed, all in this same pass:**
- `common/opencode_runtime.py`: `run_opencode` now isolates only
  `XDG_DATA_HOME`/`XDG_CONFIG_HOME`/`XDG_CACHE_HOME`/`XDG_STATE_HOME`
  under the request's own `ctx.workspace` — deliberately **not** the real
  `$HOME`, so `verify`'s build-tool dependency caches (`~/.m2`, Go's
  module cache, `~/.npm`) stay shared/warm across requests. (First pass
  isolated the whole `$HOME`, which would have silently forced a cold
  dependency download on every `verify` run — caught and corrected before
  this was ever deployed, see the entry below on build caching.)
- `common/settings.py` + `common/orchestration/worker.py`: new
  `max_concurrent_activities` setting (default `3`, conservative for a
  2 CPU/2Gi pod), wired into `Worker(...)` in place of the SDK default.
- Helm chart (`insightfinder/charts`, `charts/oncallari`): `repo-cache`
  backed by a real PVC instead of `emptyDir` (a `ariOncallAgent.
  persistence.repoCache` toggle + PVC template already existed in the
  chart but was off — just flipped it on). `accessMode` made configurable
  and defaulted to `ReadWriteOnce`, not the PVC template's original
  hardcoded `ReadWriteMany` — checked the actual `test` cluster's
  StorageClasses (`kubectl get storageclass`) and found only `gp3`
  (AWS EBS via `ebs.csi.aws.com`), which is RWO-only; `worker.replicaCount`
  is `1` there today anyway, so RWO still fully fixes the restart-loses-
  cache problem, just doesn't share the cache across replicas (documented
  as a follow-up for whenever an EFS/NFS StorageClass exists).

**Verified:** full suite 127 passed (124 + 3 new — `test_opencode_runtime.py`
covering the XDG isolation). `helm lint`/`helm template` confirmed the PVC
renders and the worker mounts it in place of `emptyDir`.

## 2026-09-21 — Temporal workflow history showed `verify` had *never* completed in the entire retained window

Asked to check why every workflow in the Temporal UI "takes a huge time."
Pulled the full event history (not just logs) for all 13 workflows
retained (72h retention) via the in-pod `temporal workflow show -o json`.
Found a single, consistent, load-bearing pattern:

- 10 of 13 workflows: `verify` starts, then **7.5–10 minutes later** an
  `EVENT_TYPE_WORKFLOW_EXECUTION_CANCEL_REQUESTED` fires (`identity:
  1@ari-oncall-api-<pod>` — the API pod forwarding a real `tasks/cancel`
  call it received), killing the in-flight `verify` activity. The whole
  workflow then falls back through `cleanup_workspace → resolve_artifacts
  → respond` and reports `pipeline_status: "failed"`.
- 1 workflow: `verify` ran the *full* ~19 minutes, essentially hitting
  `workflow.py`'s then-hardcoded 20-minute `start_to_close_timeout`.
- The remaining 2 were the "database is locked" fast-failures above.

**In the entire retained window, `verify` never completed successfully
once.** Root cause, confirmed by reading the code (`capabilities/verify.py`,
`tools/sandbox.py`, `settings.py`): **there was no dependency cache
anywhere** — every `verify` run did a fully cold Maven/Go-module/npm
dependency download before even running the actual build/test, on top of
`workflow.py` unconditionally aborting the *entire* pipeline on any raised
`ActivityError` (timeout or cancel) even for a step (`verify`) that
already had an `on_failure: goto generate_change` retry-loop defined for
a *reported* failure — the retry loop just never triggered for a killed
activity, only for one that returned `{"status": "failed"}` on its own.

**Fixed:**
- `configs/oncall/capabilities.yaml`: `verify.timeout_seconds: 480` (new
  per-capability override, threaded through `capabilities_registry.py` →
  `activities.py`'s `plan_task` → `workflow.py`) — well inside the
  observed ~8-10 minute external-cancel window, so the pipeline's own
  timeout wins the race deterministically instead of an external caller.
- `common/orchestration/workflow.py`: a raised `ActivityError` for a step
  that *has* an `on_failure` policy is now folded into the same
  `{"status": "failed", "failure": ...}` shape a reported failure already
  produces, and goes through the identical retry loop. Only a step with no
  `on_failure` policy still aborts the pipeline outright on a raised
  error. Verified with a real `temporalio.testing.WorkflowEnvironment`
  (time-skipping) run, not just mocks — confirmed `verify` retries via
  `generate_change` on a simulated kill, and a step with no `on_failure`
  still aborts immediately (`tests/test_workflow_execution.py`).
- New persistent, shared HOME for `verify`'s build subprocesses only
  (`settings.build_cache_root`, `ari_oncall_agent/tools/build_cache.py`),
  scoped narrowly to the `verify` capability in `opencode_cli.py` — see
  the XDG-isolation correction in the entry above for why this had to be
  a *separate* HOME from opencode's own per-request state, not the same
  one. Backed by a new PVC in the Helm chart (`ariOncallAgent.persistence.
  buildCache`, mirroring the `repoCache` PVC pattern).

**Verified:** full suite 143 passed. `helm lint`/`helm template` confirmed
the new `build-cache` PVC renders and mounts.

## 2026-09-21 — Repo-cache and build-cache PVCs kept small (5Gi) on purpose → LRU eviction

User asked to size both PVCs at 5Gi and add LRU eviction so a small cache
doesn't just fill up and start failing. Built a shared, generic utility
(`common/cache_gc.py`) rather than one-off logic in each cache: sizing
signal is `shutil.disk_usage(cache_root)` (the real filesystem backing
the PVC), triggers below 15% free, evicts least-recently-used entries
(newest mtime found scanning a few levels into each candidate — cheap,
no full recursive walk) until back above 30% free. Both thresholds are
settings (`cache_evict_low_water`/`cache_evict_high_water`), shared by
both caches, wired through the Helm chart too.

Two different locking shapes were needed, matched to how each cache is
actually structured:
- **repo-cache** (`ari_oncall_agent/tools/repo_cache.py`): one
  independently-lockable entry per repo already existed (its own
  `<hash>.lock` flock, from the earlier same-repo-concurrency fix) —
  eviction reuses those exact lock files, non-blocking, so it only ever
  deletes a repo that isn't currently being fetched/cloned.
- **build-cache** (`ari_oncall_agent/tools/build_cache.py`, new): no
  natural per-entry lock — every immediate child (`.m2`, `go`, `.npm`,
  ...) is one shared tool's own cache, not an independent per-repo unit.
  Used a classic reader/writer lock over the whole root instead: a
  `verify` run holds it `LOCK_SH` for the call's duration, eviction only
  ever attempts `LOCK_EX | LOCK_NB` — it either runs while genuinely idle
  or skips that round entirely, never blocking a build or deleting out
  from under one.

**Verified:** 8 new tests (`test_cache_gc.py`, `test_build_cache.py`)
covering the no-op-when-fine case, oldest-first eviction with high-water
stopping, and that a locked/in-use entry is never touched (confirmed via
real `fcntl.flock` contention across separate `open()` calls on the same
path, not mocked). Full suite 140 passed. Helm chart PVC sizes rendered
as 5Gi.

## 2026-09-21 — `publish_pr` made deterministic (git + REST), opencode+MCP kept as fallback

`publish_pr` used to be entirely opencode-driven: one `ari-publish` agent
with the GitHub MCP server's tools enabled, doing `git add`/`commit`/
`push` via its bash tool and opening the PR via an MCP tool call — every
one of those steps paid a full LLM reasoning round-trip, on top of an MCP
network hop, for work that was **already fully deterministic** by the
time this step runs (title, body, branch name, and file list are all
computed in plain Python before opencode is ever invoked). Confirmed via
the same Temporal history above that this pattern (LLM-mediated
mechanical git operations) was a real, generalizable cost, not specific
to `verify`.

**Primary path now**: `git_ops.add`/`commit`/`push` (new plain subprocess
helpers, same shape as the existing `clone`/`diff`/`changed_files`) plus a
direct GitHub REST API call (new `tools/github_rest.py`,
`POST /repos/{owner}/{repo}/pulls`, same PAT already available) — zero
LLM/opencode/MCP involvement. Branch name is now derived deterministically
(`ari/<title-slug>-<request-id-prefix>`) instead of left for the LLM to
invent.

**Fallback, explicitly requested, not removed**: if any step of the
primary path raises, `publish_pr` falls back to the original opencode +
GitHub MCP flow (`ari-publish` agent, kept in `opencode_cli.py` exactly as
before) — the fallback instruction tells opencode a prior attempt may
have partially completed (check `git status`/`git log`/`git branch`
first, don't blindly redo finished work) rather than assuming a clean
slate. Only if *both* the primary path and the fallback fail does the
step actually error out. Kept because the MCP-driven route is more
flexible for whatever an unusual repo/auth state might need that a fixed
git/REST sequence can't adapt to.

**Verified:** 12 new tests — `test_git_ops.py` exercises `add`/`commit`/
`push` against a real local bare-repo remote (not mocked: confirms `push`
creates a genuinely new remote branch without moving `main`'s tip);
`test_github_rest.py` mocks only the HTTP transport layer
(`httpx.MockTransport`), not the function under test. Rewrote every
`publish_pr` test in `test_capabilities.py` for the new primary/fallback
shape, including one that forces the primary path to fail and asserts the
fallback actually runs and finds the PR url. Full suite 152 passed.

## 2026-09-21 — `analyze` merged into `generate_change`; `verify` flipped from opt-out to opt-in

Two more asks from the same optimization pass:

**Merge**: `analyze` (read-only investigation, its own `ari-analyze`
opencode agent/session) used to always run before `generate_change`
(edit, a second opencode agent/session) for anything that needed
scoping out first — two separate opencode subprocess starts and LLM
session boundaries for a single logical "figure out what to do, then do
it" unit of work. Merged: `generate_change` (agent: `ari-change`, `edit:
allow`) now investigates as needed and edits in one continued session —
opencode's own agentic loop already reads/greps before editing within a
single turn, same as how a capable engineer actually works, so the split
bought nothing but a second subprocess/session-start cost every time.
`analyze.py` deleted; `ari-analyze` removed from `_AGENT_DEFS`/
`CAPABILITY_AGENTS`. The `root_cause` artifact (`agent_meta.artifacts`)
now comes from `generate_change.root_cause` — reuses the same
`SUMMARY:`-marked text as the change summary, since for a single-pass
agent "what I found and did" is one coherent narrative, not two separate
extractions.

**Opt-in verify**: capability selection is entirely LLM-planner-driven
(`common/planner.py` — there is no hardcoded pipeline to branch on), so
the only lever is what the planner is told. Flipped `verify`'s
`capabilities.yaml` description and `meta.py`'s `planner_domain_guidance`
from opt-out ("skippable when asked to skip") to explicit opt-in ("only
include this step when the request explicitly asks for tests/
verification... omit it for an ordinary bug fix/feature/edit request") —
building/testing an arbitrary target repo is this pipeline's slowest,
least predictable step (see the two entries above on why), so it's a real
cost only worth paying when actually asked for. Also removed `analyze`
and `verify` from `planner_fallback_steps` (the template used only when
the planner's own JSON output fails to parse) so that fallback matches
the new default pipeline shape too: `clone_repo → generate_change →
publish_pr`.

**Verified:** full suite 154 passed, including an explicit
`"analyze" not in catalog` assertion and one asserting `verify`'s catalog
description actually says "opt-in"/"not part of the default pipeline"
(can't unit-test the LLM planner's actual behavior, so this is the
closest verifiable proxy — the existing `test_fallback_steps_only_name_
capabilities_that_kind_actually_has` test already generically guards the
fallback-steps list against referencing a capability that doesn't exist).

## 2026-09-22 — Real Docker sandbox e2e run against 3 live repos, using gpt-4o-mini (Anthropic key was over quota) — found and fixed 4 live bugs

Built `Dockerfile.api`/`Dockerfile.oncall` locally, wired to the existing
`temporal-dev` stack, and ran real requests (real GitHub PAT, real repos:
`InsightAgent`, `insightfinder-mcp-server`, `test-fluxcd`) instead of unit
tests alone. Found, fixed, and re-verified live:

- **Missing `clone_repo`**: the planner (a cheaper model) sometimes
  scheduled `generate_change` without `clone_repo` first, so opencode ran
  against an empty, non-git `--dir` and crashed opaquely. Fixed with
  `StepContext.require_cloned_repo()` (raises clearly) plus sharper
  `planner_domain_guidance`.
- **`publish_pr` inconsistently included**: same request, two separate
  runs — one opened a PR, the other didn't, despite neither prompt
  declining one. Fixed with a new `AgentMeta.default_step_policy` hook
  (`ari_oncall_agent/meta.py`'s `_ensure_publish_pr_by_default`): always
  appends `publish_pr` when `generate_change` ran, unless
  `options.skip_pr` or the planner's own explicit `skip_publish_pr: true`
  (a new `Plan` field — omitting the step alone isn't a reliable enough
  signal that the user declined, vs. the model just forgetting).
- **Wrong branch guessed**: planner set `ref="main"` for `InsightAgent`,
  whose real default branch is `master` — hard failure. Fixed by having
  `ensure_cache_and_clone` check `git_branch_exists` *before* cloning and
  fall back to the dynamically-detected `git_default_branch` (works for
  any name — `main`/`master`/`dev`/anything — confirmed with a
  same-shaped `dev`-default test repo too, not special-cased to two
  names).
- **Ugly PR title**: title and body came from the same `SUMMARY:` text,
  title just being a blind 72-char slice — cut off mid-word live (PR
  insightfinder/insightfinder-mcp-server#55: "...that aggreg-"). Fixed by
  asking opencode for separate `TITLE:`/`SUMMARY:` sections
  (`generate_change.py`), with a word-boundary-safe `_safe_title()`
  fallback only if the model omits the title even after one retry.

All three repos completed real end-to-end runs with real PRs after the
fixes: insightfinder/InsightAgent#989, insightfinder/insightfinder-mcp-
server#55 (pre-title-fix), insightfinder/test-fluxcd#7. Full test suite
at 189 passed throughout.

## 2026-09-25 — A 20-minute "slow run" was a hung `git diff`, not slow work

Chased a live complaint that on-call ARI runs are wildly inconsistent —
most finish in ~2 minutes, some take 20+ and hit the activity timeout.
The obvious reading (a big monorepo, the model exploring more) turned out
to be wrong, and the tracing added on 09-17 is what made that visible.

**The runs, measured on the `test` cluster** (worker logs, `opencode_call`
lines) — all the same incident against InfrastructureCore:

| run | tool calls | `generate_change` | wall clock |
|---|---|---|---|
| 2c841c33 | 18 | 57s | ~2m |
| 7ed8ef87 | 21 | 95s | ~2m |
| cc5c8caa | 20 | 84s | 2m3s |
| 75cc0ce6 | 19 | 104s | 1m31s |
| **b22cb82d** | **33** | **121s** | **22m** |

The slow one looks like "the model did 33 calls instead of 20" until you
line up its timestamps: opencode returned at 09:53:21 having done its 33
calls in 121s, and then *nothing happened for 18 minutes*. Inspecting the
worker pod mid-hang (`/proc`, not `ps` — the image has no `ps`) showed
**only PID 1**: no opencode, no git, no child of any kind.

**The traceback Temporal printed when it finally cancelled the activity
named the line exactly:**

```
  File "ari_oncall_agent/capabilities/generate_change.py", line 164, in run
    diff = await git_diff(ctx.repo_dir)
  File "ari_oncall_agent/tools/git_ops.py", line 132, in diff
    stdout, stderr = await proc.communicate()
  File "asyncio/subprocess.py", line 202, in communicate
    await self.wait()
  File "asyncio/base_subprocess.py", line 230, in _wait
    return await waiter
  asyncio.exceptions.CancelledError: Activity cancelled
```

`communicate()` had already drained both pipes; it was parked on process
exit. The retry ran the identical `git diff HEAD` in the identical sandbox
directory **in under a second** (10:11:30 → 10:12:53, including a fresh
82s opencode call), so nothing about the repo, the command or the
workspace explains it. It is a race.

**Leading suspect, not proven:** a lost child-exit notification. The
worker mixes `asyncio` subprocesses with `asyncio.to_thread` (repo_cache,
build_cache) and Temporal's own threads, and an exited child whose
SIGCHLD never reaches the loop's watcher leaves `_wait()` waiting forever
— which matches all three observations (no process left, parked in
`_wait`, fixed by simply running again). Recorded as a hypothesis; the
fix below does not depend on it being right.

**Fixed: `tools/git_ops.py` — every `proc.communicate()` now has a
deadline.** New `_communicate(proc, what, timeout=None)` wraps it in
`asyncio.wait_for`, kills the child on expiry (attempts of one request
share a sandbox — `sandbox.py` keys it by `request_id` alone — so a
survivor could still be writing to the tree the retry is about to read),
and raises a message naming the operation. All eight call sites (clone,
default_branch, set origin, diff, add, commit, push, changed_files) go
through it.

Deadlines are **tiered**, because one number cannot serve both ends of the
range: `clone` of a large monorepo is legitimately minutes
(`GIT_CLONE_TIMEOUT_SECONDS`, 600s), while everything else is sub-second in
practice — `diff` and `changed_files` both measured well under 1s against
InfrastructureCore (`GIT_SUBPROCESS_TIMEOUT_SECONDS`, 30s). The first cut
used a single generous 300s, which would have left the observed `diff`
stall costing five minutes instead of twenty — better, but still five
minutes of silence for an operation that has never taken more than a
second. Both remain far above any real duration: a guard that fires on
healthy work is worse than no guard, since it turns a slow-but-fine run
into a failed one.

**What this does and does not fix.** It does not remove the race — the root
cause is unproven and the stall was seen exactly once in six runs, with no
known trigger, so there is no way to reproduce it on demand. What it
changes is the blast radius: the next occurrence fails in 30s with a named
error the retry can act on, instead of 20 minutes of silence followed by a
silently-failed incident.

**Two related gaps left open, deliberately:**
- Nothing heartbeats. Temporal can only notice a stall via the activity's
  wall-clock timeout, and — because cancellation is delivered *in the
  heartbeat response* — it cannot tell a stuck activity to stop. A
  `heartbeat_timeout` driven off opencode's existing NDJSON line loop
  would detect a stall in ~2 minutes instead of 20, and make cancellation
  possible at all.
- `generate_change` has no `on_failure` policy (unlike `verify`, which got
  `timeout_seconds: 480` + a soft-failure loop on 09-21), so two failed
  attempts end the incident silently — no PR, no report, and in an
  unattended sweep nobody finds out.

**Verified:** `tests/test_git_ops.py` +6 (a stalled child raises rather
than hangs, is killed, an already-reaped child is not an error, the
default is >= 120s, and a source-level assertion that no bare
`communicate()` is reintroduced — which is exactly how this shipped).
Full suite 122 passed on Windows excluding the 10 modules needing
`fcntl`/`a2a`.

**Verified on Test EKS (2026-09-25), against a purpose-built image.** Both
`ari-oncall-api` and `ari-oncall-worker` were built from this branch, tagged
`fix-git-timeout`, and rolled out to the `insightfinder` namespace before any
of this was pushed.

1. *Normal path, default 30s.* Workflow `0c63edf0` completed in 2m13s; all
   four steps ran; `generate_change` made 23 opencode calls in 97.98s. Zero
   `timed out after` lines — the deadline does not fire on real work.
2. *Normal path, 1s.* With `GIT_SUBPROCESS_TIMEOUT_SECONDS=1`, workflow
   `c99e227b` still completed clean. Every git call in this repo finishes in
   under a second, so 1s is not tight enough to force the failure path.
3. *Forced failure, 0.001s.* Workflow `2adbee78` ended in 47s instead of
   hanging. The worker log carried
   `RuntimeError: git default branch timed out after 0s (pid 31) and was killed`,
   Temporal retried through attempts 1/2/3 with a fresh pid each time
   (31, 39, 48), and the pod had **0** leftover git processes. This is the
   behaviour the fix exists for, observed end to end.
4. *Restored.* Env var removed, module constants back to `30.0 / 600.0`,
   workflow `a89fb051` completed in 2m1s with zero timeout lines and zero
   leftover processes.

Note on step 3's `after 0s`: the message used `:.0f`, which rounds 0.001 to
0. Changed to `:g` afterwards. For every value that will actually be
configured (30, 600) the two render identically, so the image verified above
and the code as committed behave the same.

**Deployment gotcha, not yet in the chart.** The worker mounts RWO EBS
volumes, so the default `RollingUpdate` strategy deadlocks: the new pod waits
for a volume the old pod still holds. Recovery is scale to 0, patch
`strategy: {type: Recreate}`, scale back to 1. This is currently only a live
`kubectl patch` on Test — `insightfinder/charts` still ships RollingUpdate,
so the next `helm upgrade` will reintroduce the deadlock.

## 2026-09-28 — Timeout + retry on every outbound API call

Asked for by Mustafa: "the API layer must all have timeout and retry."
The Temporal *activity* layer was already audited for retry policy on
2026-09-22 (`plan_task`, `cleanup_workspace`, `prepare_workspace` — see
that entry); the HTTP layer never was. Audit of every outbound call on
`test` (`ffd2dd8`) found timeouts everywhere and retries nowhere:

| call site | timeout | retry (before) |
| --- | --- | --- |
| `github_rest.create_pull_request` | `timeout=30` | none |
| `jenkins_rest.stop_build` (crumb GET + stop POST) | `timeout=30` | none |
| `app_factory` A2A push-notification sender | `timeout=30` | none |
| `llm/client` planner call | **unset** — SDK default | SDK default |

The `timeout=30` on those `httpx.AsyncClient`s is fine: httpx applies one
scalar to connect/read/write/pool alike, so none of them could hang.

**The LLM client was the one real timeout hole**, and its own docstring
had it backwards — it said we "inherit their retry/timeout handling" as
though that settled it. Measured inside the deployed image rather than
assumed: `openai 3.19.2` and `anthropic 1.8.0` both ship
`Timeout(connect=5, read=600, write=600, pool=600)` with
`max_retries=2`. That is 600s x 3 = **30 minutes**, against a
`start_to_close_timeout` of 1200s — Temporal would kill the activity
while the SDK sat waiting, and the traceback would blame the activity,
not the SDK default that caused it. Now explicit: 120s x 3 = 6 minutes
(`LLM_TIMEOUT_SECONDS`, `LLM_MAX_RETRIES`), with a test asserting the
worst case stays under 1200s so the two cannot drift apart again.

**New `src/common/http_retry.py`** carries the one policy. What it will
and will not retry is the whole design:

- Retried: `httpx.TransportError` and `{408, 425, 429, 500, 502, 503,
  504}` — "the server did not process this, or could not tell us whether
  it did".
- Not retried: every other 4xx. A 401/404/422 is a verdict, not weather;
  retrying burns the budget and delays the real error.
- `Retry-After` (delta-seconds *and* HTTP-date) beats our own backoff,
  because the server knows its rate-limit window and we do not — capped
  at 60s so a server cannot park an activity past its timeout. A
  malformed header falls back to backoff rather than aborting.
- Backoff is exponential with equal jitter. Jitter is not decoration
  here: the worker runs several capabilities concurrently against the
  same GitHub org, so un-jittered backoff would line their retries up
  into one burst against an API already rate-limiting us.
- It **returns** the response on a final non-2xx instead of raising.
  Callers already write error messages carrying their own API's context;
  this layer has nothing better to say. It raises only when there is no
  response at all, and then names the operation (`what=`) — the same
  reason `git_ops._communicate` names its git subcommand.

**`create_pull_request` is the one call a retry could duplicate**, so it
got idempotency rather than just retries. The head branch is already
deterministic per request (`_branch_name` → `ari/<slug>-<request_id[:8]>`),
which makes "does this already exist?" answerable:

1. `GET /pulls?head=<owner>:<branch>&state=open` first — an existing open
   PR is returned as-is, no POST.
2. That lookup is best-effort: anything but a clean 200 with a non-empty
   list means "create it". It exists to avoid a duplicate and must never
   become the reason no PR gets opened.
3. A 422 from the POST re-runs the lookup. This closes the race the
   pre-check cannot: a previous attempt's POST reached GitHub, its
   response was lost, so this attempt saw no open PR. GitHub says 422,
   and the PR the caller wanted exists — that is success, not failure.

**`publish_pr.py` deliberately untouched.** Its one big `try` around
git add/commit/push/create-PR drops *any* failure to the opencode
fallback (extra subprocess + several LLM-mediated tool calls, measured as
this step's dominant cost on 2026-09-21). That looked like the thing to
fix, but it is a symptom: once a transient 502 is absorbed inside
`create_pull_request`, it never reaches that `except` at all. Splitting
the `try` would have been a second, riskier change buying nothing.

**Verified:** +45 tests. `tests/test_http_retry.py` covers each retryable
status individually, each non-retryable one, `Retry-After` in both
formats plus past-dated/malformed/absent, the cap, the jitter bounds, and
that exhausted retries return rather than raise. `tests/test_jenkins_rest.py`
is new — `stop_build` had no HTTP-level test at all, it was mocked
everywhere. Two source-level guards in the same spirit as the
`communicate()` guard in `test_git_ops.py`: every `httpx.AsyncClient` in
`src/` sets a timeout, and no module calls httpx directly instead of
going through `http_retry` — a REST client added later is exactly how
this stops being true.

Full suite **241 passed**, run inside the deployed
`ari-oncall-agent-worker:test` image with `src/` and `tests/` mounted
over it, so the 10 modules that cannot be collected on Windows (`a2a`,
`fcntl`) were included rather than skipped.

## 2026-09-28 — First real `opencode run` against a live Jenkins, which immediately found the read agent could not call a single tool

This closes the gap the 2026-09-18 Jenkins entry ended on, verbatim:
*"the actual capabilities ... have had zero real `opencode run`
invocations against a real Jenkins, by anyone."* They have now. The first
one failed, for a reason no amount of reading would have found.

**Getting to a first run at all took two unrelated unblocks**, both worth
recording because neither is in any code:

- *Network.* The agent runs on the `test` EKS cluster in `us-west-1`;
  `jenkins.insightfinder.com` is an EC2 instance in `us-east-1` with no
  peering between them. Its security group already allowed `10.0.0.0/16`,
  `10.1.0.0/16` and `10.2.0.0/16`, which looks like it covers the cluster
  and does not: that cluster's VPC has no NAT gateway at all. Its nodes
  carry public IPs directly, so a pod egresses as **whichever node it
  happens to be scheduled on** — eight of them, each a different address.
  Allowing the one address observed first (`sgr-0e52e1f30382b2119` on
  `sg-01a97ff62f0dec233`) worked until the worker was redeployed and
  landed on a different node, at which point every MCP call timed out
  again and looked exactly like a regression in the fix below. Anything
  from this cluster that must reach a firewalled host needs every node's
  address allowed, or it is one reschedule away from breaking. Revoke
  these when Jenkins testing is done. Reachability was first checked from
  inside the worker pod with a raw socket — which proves the network and
  nothing about the agent, a distinction that mattered twice.
- *A bad key that looked like a dead key.* The first attempt failed with
  `anthropic.AuthenticationError: API key is invalid`, and the same key
  from the same host failed the same way against `api.anthropic.com`
  directly. It was not revoked: the `export` had been pasted into a
  `/bin/sh` session where it was mangled mid-line. Worth knowing because
  Anthropic answers a mangled key and a revoked key identically — 401
  `authentication_error` either way (a valid key out of credit is a 400,
  and over its rate limit a 429, so the distinction that matters is not
  the one the status code makes).

**The bug.** `chat` against `Jenkins-Backup` returned
`TASK_STATE_COMPLETED` with the model politely explaining that no Jenkins
or MCP server was connected. The worker trace said why:

```
tool_call_counts={'list_mcp_resources': 1, 'list_mcp_resource_templates': 1}
tool_call_total=2
```

Those are opencode's own built-in MCP introspection tools. The model had
nothing else — it reached for the only MCP-shaped things it could see,
found no *resources* (the plugin exposes tools, not resources), and gave
up. No MCP connection error anywhere in the logs, because the connection
was fine.

`ari-jenkins-read` carried `"tools": {..., "jenkins_*": False}`, and
`write_config` set the same wildcard as the global default. The
2026-09-18 entry had already confirmed opencode's naming rule from its own
docs — *"MCP server tools are registered with server name as prefix"* —
and concluded the `jenkins_*` guess was "very likely correct". It was
correct. That was the problem. The server is registered under the key
`jenkins`, so **every** tool is `jenkins_*`: the plugin's 15 read-only
tools exactly as much as its 4 mutating ones. The wildcard denied the
read agent the entire Jenkins API, and `resolve_target`/`inspect`/
`diagnose`/`propose_action` have no other route to Jenkins — only
`jenkins_stop_build` is direct REST.

The risk flagged in `opencode_cli.py`'s own docstring since the agent was
built was the *opposite* failure: a wrong prefix matching nothing and
silently denying nothing under `--auto`. Confirming the prefix was right
was treated as closing that risk, when the same fact opened this one. A
wildcard has two failure modes and only one of them was ever considered.

**Proved by A/B inside the deployed pod** (`2609190017-test`), not
reasoned about: same `mcp` block, same agent, deny replaced with the four
exact names, then `opencode run --dir ... --agent ari-jenkins-read
--format json --auto` asking for the last build of `Jenkins-Backup`.
opencode called `jenkins_getBuild` — the live tool name, which also
settles the prefix question by observation rather than by documentation —
and answered `#120 SUCCESS`, matching what the REST API reports. The
config written for that run was deleted from the pod afterwards; it held
a real Jenkins token and a real LLM key.

**The fix** replaces every wildcard with exact names, in all three places
(global default, both agents):

- `_MCP_SERVER_NAME = "jenkins"` is now the single source of the prefix,
  used to build both the `mcp` key and every permission entry, so renaming
  the server cannot detach the permissions from the tools it guards.
- `_MUTATING_TOOLS` pins the plugin's four `destructiveHint` tools.
- Read-only tools are deliberately *not* enumerated. Listing them would
  need an edit every time the plugin adds one, and a forgotten entry there
  silently costs a capability its data; the list worth maintaining by hand
  is the short one whose contents the plugin, not we, decide.
- `ari-jenkins-act` dropped from `jenkins_*: True` to
  `jenkins_triggerBuild: True`. It had been allowed all four mutations
  although `execute_action` performs exactly one. `replayBuild` is the
  reason this is not cosmetic: its required `mainScript` argument is
  arbitrary Pipeline Groovy run on the controller, so a wildcard handed a
  confirmed `pending_action` a code-execution route that design.md §5
  explicitly closes for `api_get` and never considered here.

**The test suite had the bug written into it as the expected behaviour** —
`test_only_ari_jenkins_act_can_call_a_mutating_jenkins_tool` asserted
`read["jenkins_*"] is False`. It passed for the same reason the agent was
broken. Rewritten, plus four new tests aimed at the class of mistake
rather than this instance: that no permission entry anywhere contains a
`*` (the guard that would have caught this), that representative read-only
tools are reachable from every block, that `_MUTATING_TOOLS` still matches
the plugin's destructive set, and that the permission prefix still tracks
the `mcp` key.

**Verified:** full suite **245 passed** (241 before, +4 new), run inside
the deployed `ari-oncall-agent-worker:test` image with this working copy's
`src/`, `tests/` and `docs/examples/` over it, so the modules that cannot
be collected on Windows (`a2a`, `fcntl`) were included rather than
skipped. The behaviour the new tests describe was separately confirmed by
the live `opencode run` above — the tests pin it, they did not establish
it.

**Then verified through the deployed agent, not just through opencode.**
The fix was built as `ari-jenkins-agent-worker:fix-jenkins-tool-perms`
(worker only — the API image runs no capabilities) from `HEAD` plus this
one file, so the new image differs from the running one by the fix and
nothing else, and rolled out with `kubectl set image` rather than
`helm upgrade`, which would have touched the on-call agent sharing the
release. All three sample-client modes then passed against the real
Jenkins:

- `chat` on `Jenkins-Backup` — reported #120 SUCCESS, ~3.4s, timer-triggered,
  120/120 green, freestyle on the controller with no SCM. Matches the REST
  API.
- `task-poll` on `CI_Pipelines/9-Dev_Branch_Pipeline/EU-EnvCheck-Automation`
  #208 — read the console log and the JUnit report, separated the failing
  NA checks from the passing EU ones in the same run, tied the UI timeout
  to four preceding `401`s on `/api/v1/refreshusertoken`, and noted #207
  had failed for a *different* reason. It concluded the fault is in the
  monitored backend rather than the test suite, which is the right call
  and not one available from build status alone.
- `propose` — returned `TASK_STATE_INPUT_REQUIRED` with a `pending_action`
  artifact, and `Jenkins-Backup` was still at #120 with nothing queued
  afterwards. Worth recording *how* it behaved: the prompt says "deploy to
  staging", the job is a parameterless backup job, and rather than inventing
  a parameter to satisfy the phrasing it said so and offered the six real
  `*/staging` jobs under `CI_Pipelines`. That is section 4's "ask rather
  than guess" happening on its own.

Across all three runs the trace shows seven distinct read-only tools used
(`jenkins_getJobs`, `getJob`, `getBuild`, `getBuildLog`, `searchBuildLog`,
`getTestResults`, `getFlakyFailures`) and **no mutating tool called at
all** — the permission block doing exactly what it now says.

**A second network trap, which first looked exactly like the fix failing.**
After the rollout every MCP call timed out again and opencode registered
no `jenkins_*` tools whatsoever (`Model tried to call unavailable tool
'jenkins_getLastBuild'. Available tools: glob, grep, invalid, read, skill,
todowrite`). The cause was not the fix: the new pod had been scheduled onto
a different node, and — as corrected above — this cluster's pods egress as
their *node's* public IP, so it arrived from an address the security group
did not know. All eight nodes are allowed now. Note the shape of the
symptom, because it is misleading twice over: a blocked MCP endpoint
removes the tools from the model's toolset entirely rather than erroring,
so it is indistinguishable from a permission bug by the model's own
account of itself. The distinguishing evidence was that opencode's
built-in `list_mcp_resources` disappeared too, which a permission entry
naming only `jenkins_*` tools could not explain. (The first attempt after
the rollout also got eaten by an unrelated race — the terminating old pod
was still polling the task queue and picked the activity up, then died
holding it; Temporal waits out the 20-minute `start_to_close_timeout`
before retrying, so a redeploy needs the old pod actually gone, not merely
`rollout status` reporting success.)

**Still unverified.** `execute_action` has not been run against a real
Jenkins — doing so means triggering a real build on a production
controller, which is a decision, not a test step. The read path is proven
end to end through the deployed agent; the write path is proven only in
unit tests.

## 2026-10-05 — A live stg run reported an action as executed that was never scheduled; the planner had silently fallen back

Reported from the demo system on stg: the ARI Action Agent "did not ask
for approval, it directly carried out the action", and no approval email
was sent. Two symptoms, one cause, and the cause is in `common/`, so it
applies to every agent kind — not just the action kind where it surfaced.

**What the Temporal history actually shows.** Namespace `action-ari-agent`
on `stg-temporal.insightfinder.com`, workflow
`b889d00d-71db-4d02-905e-2c2d5037e47f`, 2026-10-05 12:22:02 AM GMT+8.
`plan_task` returned:

```json
{"rationale": "planner output was not valid JSON; used default pipeline",
 "steps": [{"capability": "resolve_target", "confirmed": false, ...}]}
```

Exactly two `execute_step` activities ran — `resolve_target` and
`respond`. `resolve_artifacts` returned `{}`. No `propose_action`, no
`execute_action`, no outbound call to anything. And `respond` wrote:

> The remediation action for this predicted availability incident has been
> identified and executed. **Action executed:** Trigger Buggy Deployment
> (ID: 557db25d-...). **Target:** Instance ip-172-31-52-141.ec2.internal

**The confirmation gate was never bypassed — it was never reached.**
`execute_action` was not in the plan, so `ctx.confirmed` never mattered.
That part of the design held. What failed was everything around it.

**Three separate defects, in the order they bit:**

1. *The planner parsed strictly while the rest of the repo parsed
   leniently.* `create_plan` used a bare `json.loads`. The action agent's
   own capabilities have used a tolerant reader (fenced blocks, a
   sentinel, prose either side of the object) since they were written. A
   model that answers correctly but wraps its object in a ```json fence
   was therefore a planner failure and a capability success in the same
   process. Now `common/llm_json.py`, shared, with the sentinel optional
   because the planner prompts for a bare object.

2. *The fallback is a plan, so nothing downstream can tell it apart from
   a real one.* The run completes, `respond` runs as usual, and the
   caller gets a confident answer about a pipeline that never ran what
   was asked. For the action kind the fallback was `[resolve_target]` —
   it proposed nothing, so MCP Service never saw a pause, so UIE never
   sent its approval email. That is the whole of "no approval email".
   **For oncall the same fallback is `[clone_repo, generate_change,
   publish_pr]`** — a malformed planner response makes it clone, change
   code and open a PR with no plan at all. Unchanged here, and worth its
   own decision.

3. *The raw response was discarded.* The `except` branch threw `raw`
   away, so what the model actually emitted is unrecoverable for this
   incident. Now logged as `planner_output_unusable` with the response
   truncated to 4000 chars and the fallback it chose. This is the fix
   that makes the next occurrence diagnosable instead of inferable.

**Also fixed while here:** well-formed JSON of the wrong shape used to
raise `ValidationError` straight out of `create_plan` and fail the whole
activity, while the neighbouring malformed-JSON case fell back. Both now
fall back.

**`respond` can no longer claim an execution that did not happen.** The
prompt already said "Never invent facts not present in what's given to
you below" and that did not stop it, because the absence of a step is the
hard thing for a model to notice — it sees a proposal in the results and
narrates the obvious next thing. So the absence is now computed in code
(`respond.execution_fact`, keyed on `agent_meta.confirm_capability`) and
stated: `FACT: NOTHING WAS EXECUTED. The <capability> step did not run in
this request...`, plus a prompt rule making `FACT:` lines binding over
anything inferred. Empty for an agent kind with no `confirm_capability`
(oncall), which has no single step meaning "something outside changed".

**Deliberately not done: retrying the planner call.** Tolerant parsing
should make the fallback rare; a retry would add a second LLM call per
degraded run while hiding how often it happens. With the raw response now
logged, the next real occurrence tells us whether a retry is warranted.
Decide then, with evidence.

**Two unrelated things the same Temporal input exposed**, both on the
InsightFinder side, neither fixed here: the Action bound to Pattern 10000
on stg has `name: "Trigger Buggy Deployment"` with `cmd: "reverse buggy
deployment"` — the name and the command are opposites, and the command
uses spaces where the action server's allowlist uses hyphens, so even a
real execution would have been rejected. Its action server URL is port
9092.

**Verified:** `tests/test_llm_json.py` (12), `tests/test_planner.py` (9,
including the fenced-object case that started this and the truncated-log
assertion), and 8 new cases in `tests/test_respond.py` covering the exact
shape of the live failure — a `pending_action` in the results and no
execute step. Not verified against a live stg run yet; that needs the
image rebuilt from `test`.

## 2026-10-08 — A pull request now needs a person's approval, reusing the Jenkins gate unchanged (II-25090)

Asked for two things at once: whether the action agent's II-25052 defect
(`ari-agent-demo` `d896ae62` — "never asks for approval and falsely
reports the action as executed") also exists here, and the leader's
requirement that this agent email the change for approval before opening
a pull request. They turn out to be the same work.

**Does II-25052's defect exist in on-call? Both halves, yes.**

*The planner half* is shared code and was already fixed here —
`common/llm_json.py`, `planner.py`, `respond.py` are byte-identical on
`test`/`staging`/`main`. But **prod was running `2609282209-main`
(2026-09-28), which predates it**: probed live, `lenient parse: False /
logs raw: False / fact guard: False`. The fix reaches prod only when
someone runs `helm upgrade` — prod pins a timestamped tag, so merging and
rebuilding does not move it. Left for the deployment that ships this
feature; noted here because it is easy to assume a merged fix is a
deployed one.

*The "falsely reports" half* was present but **inert**:
`respond.execution_fact` returns `""` for an agent kind with no
`confirm_capability`, and oncall had none. So nothing stopped `respond`
claiming a pull request had been opened when no `publish_pr` step ran —
the same shape of failure, one capability name away. Setting
`confirm_capability` for the gate below turns that guard on as a side
effect; no extra code.

**The gate itself is §5b's, reused with nothing in `common/` changed.**
`propose_pr` returns `requires_approval`; `confirm_capability =
"publish_pr"`; `publish_pr` refuses anything `ctx.confirmed` is false for.
That `common/` stayed untouched also kept this out of
`ari-agent-demo`'s vendoring sync — one repo, one branch.

**The decision that shaped everything: the branch is pushed *before* the
pause.** The resume is a separate Temporal workflow execution whose plan
is a single `publish_pr` step, and by then two things are gone —
`workflow.py` runs `cleanup_workspace` on the way out of the pausing run,
and `sandboxRoot` is on no persistent volume (the chart persists only the
repo and build caches). Anything still needing `git add`/`commit`/`push`
after a human-speed approval would be publishing a change that no longer
exists on disk, and a worker restart inside the approval window is not a
remote possibility. Two alternatives were weighed and rejected:
*re-cloning and re-applying a patch on resume* (needs `plan_task`'s
single-step bypass to become multi-step — a `common/` change and a
vendoring sync — and can conflict on a base that moved), and *keeping the
sandbox alive across the pause* (also `common/`, and unreliable for
exactly the reason above, besides contradicting the deliberately small,
LRU-evicted caches). The accepted cost, stated plainly rather than
discovered later: **the branch is visible on the target repository before
anyone approves it.** That is far quieter than a pull request, but a
repository that builds every pushed branch will build it.

**`publish_pr` is `internal: true`.** Jenkins' `execute_action` stays
plannable and refuses unconfirmed work, which leaves prompt guidance as
the only thing discouraging a plan from scheduling it. Here the
capability is simply absent from `catalog()`, so there is nothing to
discourage — `get_capability()`, which the bypass uses, does not filter
internal capabilities. Structural, not advisory.

**`planner_fallback_steps` now ends at `propose_pr`** — this is the
decision the 2026-10-05 entry left open ("worth its own decision"). A
degraded run still does the safe *whole* job: the change is made, pushed,
and put in front of a person. It used to end at `publish_pr`, so a
malformed planner response opened a pull request with no plan behind it.

**The approval email gets a summary plus key hunks, not the whole diff.**
Chosen deliberately: the email renders the agent's prose
(`pause["question"]`), never the artifact, so an unbounded diff would be
both unreadable and past a mail server's limits. `key_hunks()` is
deterministic — no LLM — because what a person approves has to be the
change, not a model's description of it. The full diff is one click away
via `compare_url`, which is only possible *because* the branch is already
pushed.

**Removed: the opencode + GitHub MCP fallback in `publish_pr`.** It drove
commit/push/PR against the sandbox working tree, which does not exist
after the pause, so it could not run even if left wired. Deleting it beat
keeping a branch that can never execute. The push it used to guard now
happens in `propose_pr`, while the sandbox is still there.

**Verified:** full suite **286 passed**, run inside the deployed
`ari-oncall-agent-worker:test` image with `src/` and `tests/` mounted over
it — so the 11 modules that cannot be collected on Windows (`a2a`,
`fcntl`), including `test_activities.py`, `test_ari_oncall_meta.py`,
`test_a2a_executor.py` and `test_respond.py`, actually ran. 16 new cases
in `tests/test_propose_pr.py` (the pause, the proposal's contract with
`publish_pr`, id uniqueness, `key_hunks` bounds, the opt-outs, the
protected-branch veto) and 4 rewritten `publish_pr` ones, of which
`test_publish_pr_needs_no_repo_working_tree` is the regression guard for
the whole design — if that step ever regains a `require_cloned_repo()`,
every approval breaks after a human-speed round trip.

Two existing tests failed in a way worth recording, because both were
*correct* failures: `test_plan_task_raises_clearly_when_agent_kind_has_no_
confirm_capability` used oncall as its example of a kind without one, and
every shipped kind now has one — rewritten to stub the meta instead of
pinning itself to whichever kind happens to lack the field.
`test_respond_is_excluded_from_planner_catalog` asserted `publish_pr` was
in the catalog; it now asserts the opposite, which is the new guarantee.

**Not verified:** the live pause → approval email → confirm → pull request
round trip. Every piece is covered by unit tests against the real SDK
contract, and §5b's own round trip has never been exercised live either
(2026-09-18 says so). This needs a deployed image plus UIE's approval path
pointed at it, and `requireHumanApproval` enabled for the system.

---

## 2026-10-09 — The Jenkins kind moves to its own branch; three bugs found in live Temporal history

Two separate pieces of work, on the same branch because the first is what
makes the second reviewable.

### The Jenkins agent is no longer on `main`/`test`/`staging`

`jenkins_agent/` and everything that only serves it (`Dockerfile.jenkins`,
`configs/jenkins/`, its sample client and local-test script, its two test
modules, its entry in `_AGENT_PACKAGES`, in `pyproject.toml`'s packages,
and in the CI image matrix) is deleted here and released from the
`jenkins-agent` branch instead. §0 of design.md now says so, because
without that note the rest of the document describes files a reader will
not find.

Verified before deleting anything, which is the only part of this worth
recording: the Jenkins tree at this branch's tip was **byte-identical** to
`origin/jenkins-agent`, so nothing was lost. The real exposure was
somewhere else entirely — `jenkins-agent`'s last two commits (`ea23688`,
`4de9dac`, 210 lines newer than this branch's copy) were on no remote at
all. Pushed first, deleted second.

**Two tests were nearly lost with it**, and they are the reason this
section exists: `test_plan_task_bypass_branch_skips_the_llm_planner_
entirely` and `test_plan_task_normal_branch_marks_every_planner_step_
unconfirmed` lived in `test_activities.py` behind a `jenkins_agent_kind`
fixture, purely because Jenkins was the first kind to have a
`confirm_capability`. Deleting them would have left the confirmation
bypass — the exact mechanism an approved pull request resumes through
(§5c) — with no coverage, on the branch that introduced it. Rewritten
against the `oncall` kind, where they now also pin
`confirm_capability == "publish_pr"` and `publish_pr`'s real retry policy.
Any future kind-scoped test should be written against the kind under
test, not whichever kind happened to have the feature first.

### Three bugs, all found in Temporal history rather than by reading code

All three are live-confirmed, and the first two are each sufficient on
their own to explain an incident reported from HQ.

**1. `generate_change` returned success on an unmodified working tree.**
stg workflow `9b32a817`, 2026-10-08: opencode made exactly one tool call,
which was *invalid*, returned in 20.16s having edited nothing (`diff: ""`,
`changed_files: null`) — and still returned success carrying a confident,
entirely fabricated summary ("now includes exponential backoff retry
logic, DNS resolution validation, circuit breaker pattern..."). The
empty-change guard existed only in `propose_pr`/`publish_pr`, which run
*after* `verify`. So `verify` was sent to build and test a change that did
not exist, timed out at its full 480s, looped back through
`on_failure`, and did it all again. 45m56s to discover that nothing
happened in the first 20 seconds.

Now raised, not returned as a soft failure: this step has no `on_failure`
policy, so the raise gets one genuine retry from its own policy and then
ends the run with the reason stated — including the tool-call counts and
the claim it could not back up, which are what tell "the model did
nothing" apart from "the sandbox is broken". The guard deliberately does
*not* relax on an `on_failure` loop-back: the earlier attempt's edits are
still uncommitted in that same tree, so a clean tree there means nothing
was ever done, not "nothing new".

**2. No wall-clock ceiling on the pipeline.** The same 45m56s run never
exceeded a single configured timeout, because every bound in
`capabilities.yaml` is per-*attempt*. Full accounting from the history:

```
   0-   5s  prepare_workspace + plan_task + clone_repo          5s
   5-  53s  generate_change #1  OK                             48s
  53- 533s  verify #1           TIMEOUT (timeout_seconds: 480) 480s
 534-1734s  generate_change #2 attempt 1  TIMEOUT (default)   1200s
1734-1744s  backoff (backoff_seconds: 10)                      10s
1744-1764s  generate_change #2 attempt 2  OK — empty diff       20s
1764-2245s  verify #2           TIMEOUT                       481s
2246-2752s  generate_change #3 attempt 1 (cancelled by hand)  506s
2752-2756s  cancel -> cleanup -> resolve_artifacts -> respond    4s
```

Note the history shows no event for an intermediate activity attempt —
the 1210s "gap" at 534s is `attempt=2` on the STARTED event, i.e. 1200s
(attempt 1's `start_to_close`) + 10s backoff, exactly. Reading that gap as
a stall is the easy mistake here.

The design maximum for that plan is ~3.2 hours. There is now a
whole-pipeline budget (1 hour default, `options.pipeline_budget_seconds`
per request), applied as each step's `schedule_to_close_timeout` rather
than as a between-steps check — a check between steps cannot interrupt the
step that is already overrunning, which is the entire failure mode.
Measured from `workflow.info().start_time`, so it covers planning too; a
confirmation resume is its own workflow and gets its own full budget.

**3. `git push` was held to the 30s local-operation timeout.** It is the
only non-clone command in `git_ops.py` that talks to a network, and it
shared `GIT_SUBPROCESS_TIMEOUT_SECONDS` with `diff`/`add`/`commit`. Now a
third tier (`GIT_NETWORK_TIMEOUT_SECONDS`, 120s). What this cost, on prod
2026-10-08: three concurrent runs against `ECommerce-Demo-APIServer` all
lost the deterministic publish path and fell through to the (then still
present) opencode + GitHub MCP fallback, which lets the LLM invent branch
names. `git diff timed out after 30s` appears in the same worker-log
window. Of those three runs, `ec84dcec` created PR #3 — and `64f7cbc6`,
finishing 28 seconds later, called `github_list_pull_requests`,
`github_pull_request_read` and **`github_update_pull_request`**, never
`github_create_pull_request`, then reported `/pull/3` as its own from the
text-regex fallback (`"branch": ""` is that path's signature). One run's
change was silently folded into another's pull request. Two of the three
also called `github_fork_repository` on a company repo.

That fallback is already gone from this branch (2026-10-08 entry), so the
duplicate-PR path is closed here regardless; `main` and the prod image
`2609282209-main` still carry it. The timeout fix matters anyway, because
losing the deterministic path at all is what put an LLM in charge of
branch naming in the first place.

**Also found, not fixed (out of scope, recorded so it is not re-derived):**
there is no `activity.heartbeat()` anywhere in this codebase, so Temporal
cannot deliver cancellation — a timed-out attempt's opencode subprocess
keeps running in the pod after the workflow has moved on.

**Verified:** full suite **274 passed**, run inside
`ari-oncall-agent-worker:test` with `src/`, `tests/`, `configs/` and
`docs/` mounted over it, so the 11 modules that cannot be collected on
Windows (`a2a`, `fcntl`) actually ran — including the three the Jenkins
strip modified. 15 new cases: 3 for the empty-tree guard, 3 for the
timeout tiers, 4 unit cases for budget parsing, 5 behavioural ones in
`test_workflow_execution.py`.

A note on writing the budget tests, because it cost an hour: the
time-skipping environment only skips while **nothing is running**, so an
activity that blocks for the budget costs that budget in real seconds
(three tests, 120s each, 364s for the file). Driving the clock with retry
backoff instead is instant — but Temporal will not sleep past an
activity's `schedule_to_close`, so a backoff longer than the remaining
budget ends that attempt without the clock moving at all, and the budget
is never actually spent. Small backoff, many attempts. 4.47s.

### Later the same day — driven live, which found a fourth defect the unit suite could not

`scripts/oncall_live_test.py` (new) drives a deployed agent over its real
A2A surface and asserts on what comes back. Run by hand against test/stg,
never in CI: every scenario costs real tokens and two of them write to a
real repository. Ran against our patched `src/` mounted over
`ari-oncall-agent-worker:test` on the bastion, on its own task queue
(`oncall-ari-queue-livetest`) so it never competed with the deployed
worker, pointed at the test cluster's Temporal.

**The fourth defect: a change whose content is a NEW file was invisible,
so this agent could not ship one at all.** `changed_files` is `git diff
--name-only HEAD` and `diff` is `git diff HEAD` — neither can see an
untracked path. Confirmed live (workflow `979a2b0e`, against
`OnCall-ARI-InfraCore-testing@dev`): asked for a `CONTRIBUTING.md` the
repository did not have (GitHub API: 404), opencode called `write` (tool
trace `read 2, glob 1, grep 1, write 1`), the file was created — and the
pipeline reported the working tree unmodified. The retry called `edit` on
that same still-untracked file and said the same thing.

This is pre-existing, but the empty-tree guard above made it *lie*:
before the guard it surfaced one step later as `plan_pr`'s
"generate_change reported no changed files to publish", after paying for a
full verify run; with the guard it fails fast and names a cause that is
false. "Add a new test / module / config file" is a large share of real
fixes, so this was worth fixing rather than documenting.

Fixed with `git add -N` on exactly the files that appeared during this
`generate_change` call: `untracked_files()` is snapshotted before the
opencode call and again after, and only the difference is staged. The
before/after snapshot is what keeps verify's scratch files out on an
`on_failure` loop back — those are already untracked when the second
generate_change starts, so they are never "new". Measured first rather
than assumed: `git add -N` puts the path into `git diff --name-only HEAD`
*and* renders the whole file as additions in `git diff HEAD`, while
`--exclude-standard` keeps `.gitignore`d paths out. The diff mattering as
much as the file list is the point — `propose_pr`'s `key_hunks()` reads
it, so without this a human would approve a new file whose contents the
approval email never showed them.

**The default pipeline budget is 3000s, not 3600s, and the caller is why.**
MCP Service's `ONCALL_TASK_AGENT_TIMEOUT_S` is 3600s on test, and its
`agent_timeout_s()` docstring says plainly that "the task path sets no
deadline inside the agent itself" — so this budget is the only in-agent
bound there is. At 3600s the step loop would finish at the exact moment
the caller gives up, and cleanup/resolve/respond add ~360s after it, so
the answer would arrive at ~3960s to nobody. MCP also sends
`"options": {}` (`app/oncall/ari_oncall_agent.py`), so the constant is
what actually runs — the per-request override never fires in production.

**Live results** (test cluster, 2026-10-09):

| scenario | result |
|---|---|
| `card` | `skills=['code_analysis_fix']` |
| `budget` | FAILED at 131s against a 120s budget. History (`613127ee`): `verify` was scheduled with `stc=44.86s`, not the 480s its own `timeout_seconds` asks for, and was cut at exactly 120.0s; `respond` still ran and explained why |
| `empty` | FAILED at 76s with no `root_cause` artifact; the workflow result's `data` held `clone_repo` alone, so `verify` never ran |
| `propose` | 56s, `INPUT_REQUIRED`, branch `ari/...-b17f2793` confirmed pushed via the GitHub API, `pending_action` carrying 597 characters of key hunks |
| `confirm` | `COMPLETED` in **5s**, PR #13 opened — `added CONTRIBUTING.md +40/-0` |
| `reject` | a confirm carrying an id the task never proposed → FAILED in 0s with a clear message |

`confirm` closes **§5c's round trip, which this file has recorded as
unverified since 2026-09-18**. Its 5 seconds are the "push the branch
before the pause" decision paying off: `publish_pr` had only an API call
left to make. And PR #13 being an `added` file is the fourth defect's fix
proven end to end — that change could not have been shipped at all an
hour earlier.

**Three things the live script itself got wrong, worth not repeating:**

1. `empty` first reported INCONCLUSIVE on a run that had worked perfectly,
   because it string-matched `respond`'s prose for "unmodified".
   `respond` is an LLM writing for a human and paraphrased the guard
   differently on each of two runs ("didn't actually modify any files",
   then "didn't actually modify the working tree").
   `docs/INPUT_REQUIRED_INTEGRATION.md` says this outright — "task.status.
   message's text is for a human to read, not for your code to parse" —
   and points at the signal that works: `root_cause` resolves from
   `generate_change.root_cause`, so a `generate_change` that raised leaves
   it absent. Assert on artifacts and state, never on the message.
2. `reject` ran before `confirm` and shared its paused task. A confirm,
   valid or bogus, moves that task to a terminal state and A2A has no way
   back, so `confirm` died on a bare HTTP 400 that said nothing about the
   cause. Each scenario now pauses its own task.
3. The budget's workflow tests cost 364s before they cost 4s. Temporal's
   time-skipping environment only skips while **nothing is running**, so
   an activity that blocks for the budget burns that budget in real
   seconds. Driving the clock with retry backoff is instant instead — but
   Temporal will not sleep past an activity's `schedule_to_close`, so a
   backoff longer than the remaining budget ends that attempt without the
   clock moving and the budget is never spent. Small backoff, many
   attempts.

**Verified:** full suite **281 passed** in
`ari-oncall-agent-worker:test`, plus the six live scenarios above. 7 more
cases for the new-file fix (3 in `test_capabilities.py`, including one
pinning that an already-untracked file is *not* treated as part of this
change; 4 in `test_git_ops.py`).

**Still not verified:** the approval *email* itself, and MCP Service
driving this pause end to end. `scenario_confirm` sends exactly what
`app/tasks/a2a_resume.py:confirm_message` builds (same `task_id` +
`context_id`, original config DataPart plus `confirm_pending_action`), so
the agent side of that contract is now exercised — what remains is UIE
rendering the mail and MCP relaying the click.

**A limit worth knowing before trusting email approval:** the A2A
`TaskStore` is in memory, and `_find_pending_action` scans
`context.current_task`, so an API pod restart loses every pending
approval. `publish_pr` has no staleness window of its own (the 30-minute
check the integration guide describes was `execute_action`'s, and that
kind is gone), and MCP waits `ONCALL_TASK_APPROVAL_TIMEOUT_S` = 86400s —
24 hours. So the protocol permits approving a day later while the pod's
lifetime decides whether it works. Untested, and email approval is by
nature the slow-human case.

### Same day, one hour later — the empty-tree message was accusing an honest model

The guard above shipped with the wording *"opencode reported a change but left
the working tree unmodified"*, written against the only case we had seen: a
model that fabricated a change. An hour after it went live on stg a second
case appeared, and the wording is false for it. opencode read the repository,
correctly concluded nothing needed changing, and said so:

```
Tool calls: {'read': 1}
'Verified that a README.md file exists in the repository root directory. No
 changes were required as per the instructions to only create a minimal README
 if none exists.'
```

It reported no change. The message told whoever read the failure to go looking
for a lying model that was not there.

**Still a failure, and that part is not in question** — this step is only ever
scheduled to produce a change, and distinguishing "lied" from "correctly
declined" would mean trusting the model's account of itself, which is the one
thing this guard exists because we cannot do. What changed is only the wording:
state the tree, the tool calls and the account verbatim, and let a person
judge. `test_the_empty_tree_message_does_not_accuse_an_honest_model_of_lying`
pins both halves — the guard still fires, and the message contains neither
"reported a change" nor "claimed".

Worth generalising: an error message written from one observed instance tends
to encode that instance's *cause* rather than its *symptom*. The symptom here
("the tree is unmodified") was always safe to state; the cause ("it claimed
otherwise") was only true once.

**Verified:** 282 passed in `ari-oncall-agent-worker:test`.

### Same day — the worker was pid 1, and pid 1 was not reaping

Found by looking at the bastion rather than at any test output: a worker up
3h35m had 15 `[git] <defunct>` processes, all parented to
`python -m api.worker` running as pid 1 in its container. All 15 disappeared
the moment that container was removed, which is what confirmed the parent.

**The first explanation was wrong and is worth recording as such.** The obvious
suspect was `git_ops._communicate`, which on timeout calls `proc.kill()` and
raises without ever awaiting `proc.wait()`. That reads like a leak, but it is
not one: asyncio's default `ThreadedChildWatcher` runs a thread per subprocess
that blocks in `os.waitpid()`, so anything *we* spawn is reaped regardless.

The real chain has nothing to do with our subprocess handling. **opencode
spawns its own `git` children.** When an activity is cancelled or times out and
opencode goes away, those grandchildren are orphaned and reparented to pid 1 —
and `CMD ["python", "-m", "api.worker"]` with no ENTRYPOINT makes the worker
itself pid 1. Python reaps only the pids its watcher knows about, so an
inherited orphan is never waited on.

Fixed with `tini` as `ENTRYPOINT` in `Dockerfile.oncall` (`/usr/bin/tini`,
0.19.0 in `python:3.12-slim`, path verified in the base image before writing
it). Reaping from Python instead would mean a SIGCHLD handler calling
`os.waitpid(-1, ...)`, which races the watcher threads for the exit status of
processes we *do* own and makes `proc.wait()` raise `ChildProcessError` — an
init is the mechanism built for exactly this.

`test_the_worker_image_runs_an_init_as_pid_1` guards it, because the failure is
silent, cumulative, and structurally invisible to the rest of the suite: every
other test asserts on what one call returns, and this one only ever shows up in
`ps`. Same blind spot the live scenarios have — they are per-request too.

Deployed workers showed 0 zombies when checked, but they had been restarted
1–2 hours earlier and served a dozen runs; that is not evidence of absence.

**Verified:** 283 passed in `ari-oncall-agent-worker:test`. The image change
itself only takes effect on the next build.

**Correction, same day:** the tini ENTRYPOINT above is **inert in every
deployment that uses the `oncallari` chart**, which is all of them. Kubernetes
maps a container's `command:` onto the image's ENTRYPOINT and replaces it, and
that chart hardcodes `command: ["python", "-m", "api.worker"]` in all six of
its deployment templates with no values hook. Verified live on stg right after
deploying the fix: the image reported
`Entrypoint=[/usr/bin/tini --] Cmd=[python -m api.worker]` while the running
container's `/proc/1/cmdline` was `python -m api.worker`.

So the image half is done and the zombies are **not** fixed in production. The
remaining half is a change to `insightfinder/charts` (drop the `command:`
override, or make it `["/usr/bin/tini", "--", "python", "-m", "api.worker"]`),
which needs its own Chart.yaml version bump.

`test_the_worker_image_runs_an_init_as_pid_1` now says this in its own body,
because a green test that only checks the Dockerfile reads as "zombies fixed"
and is not. Worth generalising past this instance: a guard that asserts on an
artifact this repo produces says nothing about how another repo deploys it, and
the gap is invisible precisely because the assertion passes.

**Resolved, 2026-10-10:** `insightfinder/charts` commit `004bb1b` deletes the
`command:` line from `ari-oncall-agent-worker-deployment.yaml`, published as
chart `0.3.1`, and `test-fluxcd` pins both ARI releases to it. Verified on test
and stg after the upgrade: `/proc/1/cmdline` is now `/usr/bin/tini --`.

Only that one template was changed, deliberately. The other five overrides are
still there and are fine: the three API deployments run `uvicorn` and spawn
nothing, and the action worker's image carries no opencode, no git and no build
toolchain, so neither has orphans to inherit.

## 2026-10-10 — the approval email said "Custom action"

Reported from stg (Ayush, after the first live approval mail): the email's
**Proposed action** read *Custom action* instead of naming what the agent
wanted to do.

Not a UIE bug. MCP Service's `approval_labels()`
(`app/tasks/loop.py`, `origin/test`) resolves that label by scanning the paused
task's artifacts for `data.action_name`, and returns `CUSTOM_ACTION_LABEL` when
no artifact names the action. Our `pending_action` carried `action:
"open_pull_request"` — the machine identifier `publish_pr` checks — and nothing
a person reads. The action agent's own `pending_action`
(`ari-agent-demo`, `propose_action.py`) carries both; this one carried one.

Fixed by adding `"action_name": "Open pull request"` beside `action`. Two
constraints in that function, both now asserted by
`test_proposal_names_the_action_for_the_approval_email`: the name must be
non-empty, and it must not equal the agent's display name — `approval_labels()`
skips that case on purpose ("the agent's name is never sent as the action"), so
`"ARI On-Call Agent"` would have produced *Custom action* all the same.

Chosen as the kind of action, not the pull request's title: the title, root
cause, changed files and key hunks are all already in the body of that mail,
and this is a one-line label in a table.

Path verified end to end in source rather than inferred, since the label is
produced two repos away: `propose_pr` dict → `_publish_result`'s
`add_artifact` data part → MCP `interrupt_payload()` `{"name", "data"}` →
`approval_labels()` reading `data.action_name`.

## 2026-10-10 — the approval window is now 3 hours

`ONCALL_ARI_APPROVAL_WINDOW_SECONDS` was 1500 (25 minutes), which expired
before an on-call engineer had read the mail. Raised to 10800 in `test-fluxcd`
(`values/uie.yaml`) and `eks-fluxcd` (`apps/stg/insightfinder-values.yaml`).

Nothing in this repo had to change, and that is worth recording because the
reason is not obvious: `publish_pr` accepts a confirmation by proposal id with
**no age limit**. UIE's own javadoc justifies the 1500s default as "kept under
the remote agents' own limit: the Jenkins agent refuses a confirmation older
than 30 minutes (`_MAX_PROPOSAL_AGE_SECONDS`)" — that agent is decommissioned
and its code is no longer on this branch, so the constraint it documented is
gone with it.

Downstream the window only widens deadlines: UIE's `isAbandoned()` budget is
investigation timeout **plus** approval window, and MCP derives
`work_timeout_s = timeout_seconds + approval_timeout_s` per request, so neither
clips the other.

The real cost, unchanged by this but three hours wider: the paused A2A task
lives in the API pod's `InMemoryTaskStore`. An API restart inside the window
loses it, and the confirmation then fails with "no such pending action". One
replica, so no split-brain — just the restart.

## 2026-10-10 — four fixes from one stg run, three of them already known

A single sweep-triggered run on stg (workflow `5a0f4506`, image
`2610091640-staging`, the first on the new build) spent 50 minutes and never
reached `propose_pr`. Picking it apart found four separate faults. Three of
them were already written down somewhere in this repo and had simply never
been paid for.

### 1. `opencode_runtime`'s `communicate()` had no deadline

17:09:05 the opencode call returned normally and logged `opencode_call`
(328s, 33 tool calls). The activity then sat in `proc.communicate()` until
17:23:47, when Temporal's 1200s `start_to_close` fired `CancelledError:
Activity cancelled`. Inspected while stuck: **no opencode process anywhere in
the container** (pid 1 tini, pid 7 the worker, nothing else), all eight
threads in `futex_wait`/`ep_poll`, CPU 1m, memory flat at 315Mi for the whole
twelve minutes. Attempt 2 ran the same step on the same image in 93s.

That is, symptom for symptom, the race `git_ops.py`'s own module comment
describes against `git diff` — and the guard written for it in 2026-10-05
was applied to `git_ops` only. **The regression test was the reason nobody
noticed**: `test_every_git_call_goes_through_the_deadline_helper` read
`inspect.getsource(git_ops)`, one module, so it was structurally incapable of
seeing the bare `await proc.communicate()` in `common/opencode_runtime.py`.
It was green the entire time.

Fixed with the same shape of guard, and the test now walks every `.py` under
`src/` instead of one module. The deadline is derived per call rather than
fixed, because the callers are an order of magnitude apart: a healthy
`generate_change` turn was measured at 328s while `verify`'s whole step
budget is 480s. `StepContext.step_deadline_seconds` carries the activity's
**effective** `start_to_close` (Temporal clamps it to the remaining pipeline
budget, so capabilities.yaml's `timeout_seconds` is the wrong number), minus
a margin, floored at 60s.

Worth generalising: a guard that only looks where the last bug was cannot
catch the next one. If a rule is worth asserting, assert it over the whole
tree.

### 2. Nothing heartbeated

Recorded as a known gap **twice** before it cost anything — "Nothing
heartbeats… a `heartbeat_timeout` would detect a stall in ~2 minutes instead
of 20", and "there is no `activity.heartbeat()` anywhere in this codebase, so
Temporal cannot deliver cancellation". Both left open deliberately.

What it cost in one afternoon: the worker was OOMKilled at 17:29:05 and
`verify` was not retried until 17:33:20 (4m15s of a 50-minute budget), and in
workflow `c0296796` a replaced pod cost the full 20 minutes, because
`generate_change`'s `start_to_close` is 1200s. Both gaps are pure dead time
waiting on a worker that was already gone.

`execute_step` now beats every 20s with `heartbeat_timeout` at 90s — four
intervals of headroom, because stg runs on t3/t3a where 50–70% hypervisor
steal has been measured and a briefly starved worker must not be declared
dead. This also opens the channel Temporal delivers cancellation on, so a
timed-out attempt's opencode subprocess no longer keeps running in the pod
after the workflow has moved on.

### 3. The sandbox belongs to a pod; a Temporal activity belongs to none

Workflow `c0296796` failed with `FileNotFoundError: .../sandbox/c0296796-…/repo`
and reported to the caller that "the cloned repository directory became
inaccessible" — true, and useless. The activity identities in its history say
exactly what happened:

```
 5  16:42:56  prepare_workspace   worker=…766fc5765-tr59k    attempt=1
17  16:42:59  clone_repo          worker=…766fc5765-tr59k    attempt=1
23  16:43:04  generate_change SCHEDULED
24  17:03:14  generate_change STARTED  worker=…7c4c9499dd-qq677  attempt=2
25  17:03:14  FAILED  FileNotFoundError .../sandbox/c0296796-.../repo
```

`clone_repo` ran on one pod, a deployment roll replaced it (`strategy:
Recreate`, `sandbox` is an `emptyDir`), and the retry landed on another.

Half of this was already known: `propose_pr`'s module docstring pushes the
branch before the pause precisely because "the sandbox root is not on a
persistent volume at all". That reasoning covered losing the sandbox *across
the approval* and never asked what happens *between two steps of one run*.

`execute_step` now re-clones when the recorded `cloned_path` is no longer a
directory. Healing rather than persisting the sandbox on purpose: not
depending on pod affinity is the property actually wanted, and a PVC would
only move the assumption somewhere harder to see. The re-clone is cheap
because the shared mirror already is PVC-backed. Deliberately not
`require_cloned_repo`'s job — that answers "did the planner include
clone_repo", a planning question, and it runs after the capability has
already started.

### 4. `verify` OOMKills the worker at the chart's 2Gi default

Three kills in eighteen minutes, every one mid-`verify`, which runs the
target repository's own build tooling inside the container. Memory went
981Mi → 1154Mi → killed inside one two-minute scrape window, so the peak is
above 2Gi and still unmeasured. `charts/oncallari/values.yaml` already called
these "the frequent OOMKilled restarts this worker was already hitting" in
its `repoCache` comment — that change moved the cache out of their way and
left the limit alone. Raised to 6Gi/1Gi in chart `0.3.2`.

### What the same run proved working

Incidentally, and worth recording because the evidence is unusually clean:
the II-25090 pipeline budget held under four `generate_change` → `verify`
cycles. `scheduleToCloseTimeout` shrank 2996 → 2989 → 1685 → 1205 → 1169 →
689 → 652 → 172 → 134s across the steps, and the run ended at **50m03s against
a 3000s budget** with Temporal's "Not enough time to schedule next retry
before activity ScheduleToClose timeout, giving up retrying", then ran
`respond` and completed cleanly. Without it this would have looped
indefinitely — which is the shape of the 45-minute run that was reported
against this ticket in the first place.

`tini` is also confirmed live now that chart 0.3.1 dropped the `command:`
override: `/proc/1/cmdline` on stg is `/usr/bin/tini -- python -m api.worker`.

**Verified:** full suite **297 passed** (from 284) in
`ari-oncall-agent-worker:test` with `src/`, `tests/`, `configs/`, `docs/` and
`scripts/` mounted over it. 13 new cases: 4 for the opencode deadline and its
derivation, 1 rewriting the bare-`communicate()` guard to walk the whole
package, 4 for the heartbeat (that it beats, that it stops on success, that
it stops on failure, that the step is told the activity's own deadline), and
3 for the re-clone (lost checkout is re-cloned and the step sees the fresh
path, a present checkout is left alone, a plan without `clone_repo` is left
alone).

## 2026-10-10 — `verify` was silently throwing away finished work

With the memory limit raised, `verify` stopped being OOMKilled and became the
single reason runs failed: **4 of 4 attempts on stg runs `fc532091` and
`1c2396a4`, 3 of 4 on `8b650147`**. Two separate defects, one in the control
flow and one in the cache, and the first is the one that was blocking people.

### 1. An exhausted `on_failure` loop discarded the change

`verify`'s policy ended `then: fail_needs_human`, and workflow.py's handler
for that sets `final_status = "failed"` and **`break`s the step loop** — so
`propose_pr` never ran. The change had already been generated and was sitting
in the sandbox; it was never committed, never pushed, never proposed, and the
caller was told the investigation failed. Nobody saw the diff.

That is the wrong trade here. The agent does not merge anything; `propose_pr`
pauses for a person who reads the diff. An unverified change, **labelled**
unverified, is strictly more useful to that person than nothing — and they can
run the build themselves, which is precisely what the agent could not finish.

`on_failure.then` now also accepts `continue`, which records the failure and
carries on to the next step, and `verify` uses it. `fail_needs_human` is
unchanged for any step whose failure really should stop everything.

Because a proposal can now carry an unverified change, `propose_pr`'s
`pending_action` gained a `verification` field — `passed` / `failed` (with up
to 600 chars of output) / `skipped` / `not run`. Without it this change would
have made the gate *weaker*: an approver who is not told would be deciding on
a false impression. The four outcomes are deliberately distinct; collapsing
"never checked" into "failed" would cry wolf on every plan that omits verify.

### 2. Maven's cache was never on the persistent volume

`reserve_build_cache_home()` sets `HOME` to the build-cache PVC for verify's
opencode call. npm and Go honour that. **The JVM does not** — on Linux OpenJDK
reads `user.home` from the passwd database, not the environment:

```
$ HOME=/var/lib/ari-agent/build-cache java -XshowSettings:properties -version
  user.home = /root
```

Measured in the stg worker the same day: `/root/.m2/repository` held **1.5 GB**
downloaded inside a 25-minute-old pod, while the PVC held only `.npm`. So every
fresh worker paid a full cold Maven download, and on a large Java repo that is
what spent verify's entire 480s budget — the cache that was supposed to prevent
exactly this had been inert for Maven since it was written.

Fixed with `-Dmaven.repo.local` (Maven's own override, which does not go
through `user.home`) and `GRADLE_USER_HOME`, in a new
`opencode_cli._build_cache_env`. `MAVEN_OPTS` is appended to, not replaced, so
Dockerfile.oncall's `-Xmx2g` survives.

Worth keeping in mind generally: `HOME` is not a reliable way to relocate a
build tool's cache. Check each tool's own documented variable.

**Verified:** full suite **307 passed** (from 297) in
`ari-oncall-agent-worker:test`. 10 new cases: 4 on the proposal's
`verification` field (failed/passed/not-run vs skipped/truncation), 2 on the
workflow loop (`continue` reaches the later steps, `fail_needs_human` still
stops), 4 on the build-cache env. One existing case was rewritten: it asserted
`extra_env == {"HOME": ...}`, which pinned the half-working behaviour.

## 2026-10-10 — an unfinished verify and a failed build are not the same thing

The `then: continue` added earlier today let the pipeline reach `propose_pr`
after `verify` exhausted its retries. It treated two different outcomes
identically, which was wrong:

- the build ran and reported `RESULT: FAIL` — the change is broken, and
  proposing it wastes the reviewer's time and makes the gate weaker than it was;
- verification never completed (subprocess deadline, cancel, heartbeat
  timeout) — nothing was learned about the change, so "failed" does not mean
  "broken".

They were already distinguishable at the source and were being flattened:
`verify.py` returns `{"status": "failed"}` for a real `RESULT: FAIL`, while a
killed activity raises and `workflow.py`'s `except ActivityError` manufactured
the same shape. That branch now produces `{"status": "inconclusive"}`, the
`on_failure` loop retries on either, and `then: continue` applies only to
`inconclusive`. A genuine `failed` ends the run as it always did.

`pending_action.verification.status` therefore has five values the approver can
tell apart: `passed`, `failed`, `inconclusive`, `skipped`, `not run`.

Every verify failure seen in production so far has been the second kind
(`opencode (ari-verify) timed out after 435s and was killed`), which is why
continuing was right in practice — but the first kind must not inherit it.

**Verified:** full suite **311 passed**, from 308. Three new cases: a real
`RESULT: FAIL` stops the pipeline and never reaches `propose_pr`; a killed
activity reaches it; and the proposal reports `inconclusive` separately from
`failed`. One existing case was changed to raise rather than return
`{"status": "failed"}`, since it was written to exercise the continue path and
that path is now reachable only by the raising one.

## 2026-10-10 — a paused approval no longer dies with the API pod

Two incidents were awaiting approval on stg when the `ari-oncall-api` pod
restarted (our own chart 0.3.3 rollout). Both approvals then failed:

```
09:24:38 [OnCall-Task] A2A resume: confirming pending action 6c6c8ed4... on task dbc75291...
09:24:38 [OnCall-Task] A2A resume failed: ARI On-Call Agent rejected the confirmation:
         POST /message:send returned HTTP 404: Task dbc75291...
```

The paused A2A task lived in `InMemoryTaskStore`, so the restart lost it. UIE
had already recorded the decision as `approve`, so the record read as approved
while nothing was published — and mcp-service's fallback for a 404 is to start
a **fresh investigation**, which re-ran the whole pipeline and produced a
second branch for one incident.

That was tolerable at the old 1500s approval window. At 10800s (raised earlier
the same day) any deploy, eviction or node roll inside three hours does it.

`common/a2a_server/task_store.py` adds a file-backed store: the in-memory store
is still the hot path, every save also writes the task's protobuf bytes to
`TASK_STORE_ROOT`, and a `get` that misses memory falls back to disk. Chart
0.3.4 mounts a 1Gi PVC on the API pod for it.

Deliberate properties, each one a failure mode that must not become a worse
one than the bug being fixed:

- **Off by default.** An unset `TASK_STORE_ROOT` returns the plain
  `InMemoryTaskStore`, so nothing changes for a deployment that does not mount
  the volume.
- **A write failure never fails the request.** A full or unwritable volume
  degrades to memory-only; it must not turn into a 500 on an approval.
- **A corrupt file reads as absent**, not as an exception.
- Writes are tempfile + `os.replace`, so a restart mid-write cannot leave a
  half-written task that then fails to parse.
- Tasks are pruned at startup past `TASK_STORE_MAX_AGE_SECONDS` (7 days), since
  the volume is small and nothing else ever deletes a finished task.

Owner scoping is preserved by reusing the SDK's own `resolve_user_scope` and
keying files `<owner>/<task_id>.pb` — the in-memory store is keyed by owner
first, and a store that ignored that would let one caller read another's task.

**The other half is not fixed and is not in this repo:** mcp-service re-runs
the investigation on a 404 instead of reporting that the approval could not be
honoured. Persisting the task makes that path rare, not impossible.

**Verified:** full suite **318 passed**, from 311. Seven new cases in
`tests/test_task_store.py`: a task survives a new store over the same
directory, an unknown id is still None, delete removes the file, a write
failure still serves from memory, a corrupt file is ignored, an unset root
keeps the in-memory store, and an uncreatable root falls back instead of
crashing. `OwnerResolver`/`resolve_user_scope` live in
`a2a.server.tasks.inmemory_task_store`, not `task_store`, and
`resolve_user_scope` reads `context.user.user_name` — both found by running
against the installed SDK rather than assuming.

## 2026-10-12 — persisting a task was only half of it: a running one was orphaned

Round four of the stg E2E found the other half of the lost-approval bug, and
it is in this repo. The previous day's `FileTaskStore` fixes a task that was
**already paused** when the API pod went away. It does nothing for a task that
was **still running**, because the thing that writes the pause has itself died.

`a2a_server/executor.py` drives the whole lifecycle from one in-process await:

    handle = await client.start_workflow(..., id=context.task_id, ...)
    result = await handle.result()
    ...
    await _publish_result(updater, result)

Only `_publish_result` writes the artifacts and the terminal/`INPUT_REQUIRED`
state. Everything before it — `enqueue_event(Task(...))`, `start_work()` — has
already been saved, which is why an orphan is left sitting in WORKING.

Measured on stg, task `86a04bdd-2fb0-4669-96bc-03c3e2b1e889`:

    23:25        task saved as WORKING (93 bytes on the PVC)
    23:31        API pod replaced; this coroutine dies with it
    23:43-23:49  the Temporal workflow carries on and verify finally passes
    23:49:51     propose_pr pushes ari/ari-fix-rejectedexecutionexception-with--86a04bdd
    23:49:53     respond; workflow status COMPLETED
    later        the .pb file is still 93 bytes, WORKING, zero artifacts

So the branch is on GitHub with a real two-file fix, the workflow finished
cleanly, and the approval is unreachable: `_find_pending_action` resolves a
confirmation against the task's own artifacts, and there are none.

`a2a_server/reconciler.py` re-attaches at startup. `FileTaskStore.unfinished()`
returns every persisted task still in SUBMITTED/WORKING; for each, the
reconciler takes the workflow handle (the workflow id *is* the task id) and
awaits its result, then republishes it. It runs from a FastAPI lifespan task,
never blocking readiness, since `handle.result()` on a still-running workflow
blocks for as long as the run takes — which is exactly the point.

Nothing about the publish is reimplemented: `_publish_result` is called
unchanged against an `EventQueue` subclass that only collects, and the
collected events go through the SDK's own `TaskManager.process`, which is what
persists them for a real request too.

Four things checked against the installed a2a-sdk (1.1.2) rather than assumed:

- `TaskUpdater` touches nothing on the queue but `enqueue_event`, so a
  collecting subclass is sufficient. `EventQueue`'s own docstring names a
  custom subclass as the supported way to run an executor outside the
  framework; `EventQueueLegacy` is deprecated and was not used.
- `TaskManager.process` -> `save_task_event` -> `_save_task` is the same
  persistence path a request takes.
- A bare `ServerCallContext()` resolves to owner `''`, which is what
  `ApiKeyCallContextBuilder` produces too — hence the flat `<task_id>.pb`
  files at the root of the stg volume, and hence a reconciled task is written
  back where the request would have written it. An owner subdirectory is
  handled by rebuilding the context from the directory name.
- Annotating `unfinished()` as `-> list[...]` raises `'function' object is not
  subscriptable` at import: `FileTaskStore` already binds `list` as a method
  (the `TaskStore` ABC requires it), and a class-body annotation is evaluated
  in the class namespace. Quoted instead. This would have crashed the API on
  startup; the new tests caught it before deploy.

### `verify`'s timeout had no margin

The same run showed `verify` is not hopeless on InfrastructureCore, only
starved: attempts at 435s and 435s were killed, the third finished in 404.32s
and returned PASS. The GitHub Actions job that does strictly more work
(`mvn -B clean test` plus the powermock profile plus setup) ran 4.2-7.0 minutes
across its last twelve runs. 435s was simply too close to the real cost.

`timeout_seconds` 480 -> 900, and `on_failure.max_attempts` 3 -> 2 with it: the
pipeline budget is 3000s, so three 900s attempts would leave nothing for
propose_pr and turn a slow verify into no proposal at all, which is worse than
the bug. Two attempts bound verify at ~31 minutes and leave ~19.

The comment above `timeout_seconds` still warns about callers' "~8-10 minute
patience timeout". That was written 2026-09-21 and no longer binds: mcp-service
polls `GET /tasks/<id>` every five seconds rather than blocking on the send,
and the deadline it reported for this run was 20115s.

**Verified:** full suite **326 passed**, from 318 — run on Linux inside
`ari-agent-api:2610100951-staging`, because four modules import `fcntl` and
cannot run on Windows at all. Eight new cases in `tests/test_reconciler.py`:
an orphaned task gets its `pending_action` persisted, that artifact is the one
`_find_pending_action` resolves against, a finished task is never re-run, an
unreadable workflow leaves its task alone, one bad workflow does not stop the
others, an in-memory store is a no-op, an owner-scoped task is written back
under its owner, and a missing Temporal frontend degrades instead of crashing.

**Still not in this repo:** mcp-service abandons a task permanently when the
connection drops. It stopped polling `86a04bdd` at 23:31 and never came back
once the new pod was serving 56 seconds later, reporting "lost connection
before opening a pull request" as a final answer. Until that retries, this
reconciler restores the task but nothing asks for the approval.

## 2026-10-13 — A platform-neutral chat gateway and an `ari` CLI (II-25116, PR 1 of 5)

II-25116 asks for three things on top of a cleanup: users talking to the
agent from Slack and Teams, users talking to it from a terminal, and
Agent Skills as the way outsiders extend it once it is open source. This
entry covers the first slice, which the other two chat surfaces build on:
`src/chat_gateway/` (the bridge) and `src/ari_cli/` (its first consumer).
The plan for the whole ticket, with the cleanup list and the reasons for
the order, lives outside the repo for now.

**Nothing in the agent changed.** The gateway is a *caller* of the A2A
surface this repo already serves, holding its own credentials and its
own in-memory thread-to-task map, exactly as MCP Service does. The only
pre-existing file touched is `pyproject.toml` (two packages in the wheel,
a `cli` extra, a console script). That was deliberate: another branch was
mid-flight in the same files this week, and a caller cannot conflict with
the server.

**Why a bridge and not three bots.** The parts that differ between Slack,
Teams and a terminal are how a message arrives, how a reply is posted in
a thread, and how a button is drawn. Everything else — building the
`DataPart`, polling, the `INPUT_REQUIRED` pause, who may approve, what a
follow-up means — is identical and has to be right once. So `bridge.py`
owns that, `rendering.py` turns a Task into platform-neutral text plus
abstract buttons, and the CLI is the cheapest adapter: it proves the
bridge end to end without a Slack workspace.

**What the bridge decides, and why:**

- `message:send` is **never retried** (`a2a_client.py` passes
  `max_attempts=1` to `http_retry`). It creates a task; a retry after a
  lost response would clone, run the LLM and push a second branch. Reads
  and `:cancel` keep the shared retry policy.
- A repository URL is accepted only on an **allowed host** (`github.com`,
  `ALLOWED_REPO_HOSTS`, and the hosts of `DEFAULT_REPO_URL`/`REPO_MAP`),
  `https` only, no embedded credentials. The gateway attaches its
  `GITHUB_PAT` to every repo it sends and `git_ops.authed_url` embeds it in
  the clone URL for *any* host, so a `repo=https://evil.example/x` typed
  into a channel would hand the organisation's token to that host on the
  first 401. Checked at the one choke point (`GatewaySettings.repo_config`)
  that both the chat path and `ari approve` go through.
- The **requester is per task**, not per thread; whoever starts a task
  may approve or decline it, plus a configured `APPROVERS` list. While a
  proposal is waiting, only those people can continue the task at all,
  because a continuation that ends without a new proposal makes the old
  one unconfirmable (a terminal task refuses further `message/send`).
- A bare typed `yes`/`ok`/`approve`/`no`/`decline` while a proposal waits
  is treated as the decision, never sent as text. The agent ignores
  free-text confirmations by design (`docs/INPUT_REQUIRED_INTEGRATION.md`
  §5), so sending them would silently burn the task.
- Any other message while a proposal waits **continues the same task**
  (same `task_id`), because `executor._extract_history` reads history off
  the current task only; a new task in the same `context_id` would give
  the planner no conversation at all. The cost is stated to the user when
  the follow-up ends without a new proposal.
- `approve` re-reads the live task before confirming and refuses when it
  is no longer `INPUT_REQUIRED`; the latest `pending_action` artifact
  wins when a task carries two (a follow-up that proposed again).
- A button still works after the gateway lost the thread (TTL or restart)
  for a configured approver, by rebuilding the config from settings — the
  agent side already persists paused tasks (`TASK_STORE_ROOT`), so the
  gateway should not be the weaker half.
- A cached "still working" state is re-checked against the agent before
  refusing a new message, so a client-side wait timeout cannot block a
  thread forever.

**CLI specifics worth knowing:** config precedence is flags, then
environment, then `~/.config/ari/config.toml`; no dotenv file is read.
`config set` without a value prompts (no echo for secrets), validates
through the settings model, and writes the file `0600`. `tasks get`
redacts `api_key`/`pat`/`ssh_key`/`token`/`password` values at any depth,
since a Task can carry the request `DataPart` in its history. `ari
approve` requires `GITHUB_PAT`: the resume is a lone `publish_pr` step
and a confirm without a token fails after the proposal is consumed.
Inside `ari chat`, recoverable errors are printed and the session goes
on; EOF at the approval prompt leaves the task addressable (the full id
is printed before the prompt).

**Review before this landed.** A five-lens adversarial review (wire
contract, secrets/authorisation, repo rules, runtime edge cases, test
quality) over the first draft produced 46 findings; 8 were confirmed by
two independent refuters and the rest were triaged by hand after the
review budget ran out. Fixed from it: the PAT-to-any-host hole, the
`message:send` retry, world-readable config, the first-artifact-wins
bug, a falsy `SessionStore` (`store or SessionStore()` dropped a
caller's empty store because `__len__` is defined), `.env.chat-gateway`
being read from the cwd and not gitignored (dotenv support removed
instead), the frozen per-thread requester, unauthenticated continuation
of a paused task, EOF/`Ctrl-C` at the approval prompt exiting 1, raw
tracebacks on an unreachable agent, a REPL that quit on any error, a
`--no-wait` path outside the error handler, `config set` accepting
values it cannot load, a TOML writer that emitted surrogate escapes,
Slack `<url|label>` and trailing punctuation in `repo=` values, a test
fake whose `wait` never reported the terminal task (the real one does),
and a CLI fake that served the post-confirm state before the confirm.
`tests/test_ari_cli.py` does `pytest.importorskip("typer")` because the
documented full-suite harness installs only `pytest`/`pytest-asyncio`;
a hard import would have failed collection for the whole suite.

**Verified:** 307 passed, 1 skipped (POSIX file-mode check on Windows) on
Windows, where 13 pre-existing modules cannot be collected (`a2a`,
`fcntl`). 99 new cases across six modules, plus the two source-level
`http_retry` guards still green over the new packages. The new code
imports neither `a2a` nor `fcntl`, so it runs on Windows.

**Verified on Linux and against the deployed test agent, 2026-10-14.**
Full suite **426 passed** inside `ari-oncall-agent-worker:test` on the
bastion, with `src/`, `tests/`, `configs/`, `docs/`, `scripts/` and the
Dockerfiles mounted over it. Then the package was installed into that
image (`pip install --no-deps .` plus `typer`), which proves the wheel
carries both new packages and the `ari` console script, and the CLI was
driven against `https://test-ari-oncall-agent.insightfinder.com` (the
public ingress; the kubectl session had expired, so not the
`svc/ari-oncall-api` port-forward MCP uses — same pods either way):

| step | result |
|---|---|
| `ari config show` | secrets masked to 4 characters; none of the three full values present in the output |
| `ari card` | `ARI On-Call Agent ['code_analysis_fix']` |
| plain question | `TASK_STATE_COMPLETED` in 6s, one-sentence answer, no repo work |
| `repo=https://evil.example/x` | refused client-side, exit 1, no request sent |
| `ari chat`, piped | answer in 7s, `/status` re-rendered the finished task, `/quit` exit 0 |
| propose (`.editorconfig` on `OnCall-ARI-InfraCore-testing@dev`) | `TASK_STATE_INPUT_REQUIRED` in 32s; proposal rendered with branch, base, files, `Verification: not run`, compare link and the new-file hunk; task `4e978738-ce56-4e81-a1bb-5bfb123ddf40` |
| `ari tasks get` on that task | `pending_action` + `root_cause` artifacts, `branch_pushed: true`; no secret value present (this server's `tasks/get` returned no request DataPart, so the redaction had nothing to do) |

`ari approve` was then run by a person, and it ran straight into a
rollout. Someone pushed `b7e3ce2` to `test` at 09:42:33Z (a `respond.py`
change); CI published `2610140942-test` at 09:43:28 (api) and 09:44:20
(worker), and Flux image automation rolled the agent while the approval
was being followed. The CLI printed the resume's first poll (`working`,
`produced: root_cause`) and then died on `tasks/get returned HTTP 503:
no available server` — Traefik's literal reply when a Service has no
ready endpoint — after `http_retry`'s three attempts, roughly three
seconds.

The agent side did its job regardless: **PR #23** on
`OnCall-ARI-InfraCore-testing` was created at 09:46:43Z and the task read
back as `TASK_STATE_COMPLETED` at 09:46:45 with `pending_action`,
`root_cause` and `pull_request` artifacts, from the new pod. That is the
full propose → approve → pull request round trip through the CLI.
Whether the old pod published the result during its termination grace
period or the new pod's startup reconciler did is **not established**;
the kubectl session had expired and the pod logs were not read.

The defect was in the client: a follow that gives up after three seconds
of 503 cannot survive the routine event of this environment, which
redeploys on every push to `test`. `AgentClient.wait` now treats a
retryable status or a connection failure as an outage rather than an
answer: it reports it once through `on_outage`, keeps polling, and gives
up only after `AGENT_OUTAGE_SECONDS` (600) of unbroken failure — never on
a 404, which means the agent really no longer knows the task. `ari tasks
follow <id>` was added to re-attach after any give-up. `message:send`
stays unretried: a confirm that hits the outage fails fast and leaves the
task paused, so re-running `ari approve` is safe.

**Verified after the fix:** full suite **433 passed** in
`ari-oncall-agent-worker:test` (7 new cases: an outage ridden out and
reported once, connection failures ridden out, a give-up after
`AGENT_OUTAGE_SECONDS`, a 404 still raised, the bridge forwarding the
outage, `ari approve` through a scripted outage, `ari tasks follow`), and
`ari tasks follow 4e978738-ce56-4e81-a1bb-5bfb123ddf40` against test
rendered PR #23 with exit 0. The outage path itself has not been seen
live yet; that needs a rollout to overlap a run again.

When repeating this on the bastion: the containers run as root, so a
test run leaves root-owned `__pycache__` in the mounted scratch directory
that the `test` account cannot delete. Pass
`-e PYTHONDONTWRITEBYTECODE=1`, and clean up with a container
(`find /work -user 0 -exec chown ...`).

One operational note for anyone repeating this on the bastion: `/work`
carries default ACLs that override `umask`, so a credentials file
written there with `umask 077` still came out `other::r--`. Set the mode
and strip the ACL explicitly (`setfacl -b`, `chmod 600`) on anything
holding a key.

## 2026-10-14 - `ari` gets an interactive chat for people (II-25116, step 1 follow-up)

Feedback after the first hands-on test, verbatim in substance: the CLI
"looks like a demo for developers, not something to hand to users". The
concrete evidence was a misread: `ari send "In one sentence, what is a
deadlock?"` printed the agent's answer bare under a progress line, and the
answer (a definition of being blocked) was taken for an error. Nothing
marked what was an answer and what was a failure, and using it at all
meant knowing subcommands, internal setting names and task ids.

Running `ari` on its own now opens a chat; the one-shot subcommands stay
for scripts and are documented as such (`docs/CLI.md`).

- **Chat first, menus only at decisions.** The main action is free text,
  which a menu cannot express; menus appear where there is a fixed set of
  choices. A proposal is a card (title, repository, branch to base,
  files, test status, compare link, diff excerpt) followed by an
  arrow-key menu: approve, decline, show the diff link, ask a follow-up,
  decide later. Full-screen TUI was rejected because it works badly over
  the SSH/bastion path this team actually uses and defeats copy-paste.
- **Every output says what it is.** Answers under `ARI ›` with Markdown
  rendered, errors as red `Error:`, failed tasks as `✖`, a spinner with
  elapsed time and what the agent has produced so far while it works.
  The agent does not report per-step progress (`executor.py` sends only
  SUBMITTED/WORKING and artifacts), so "cloning / editing / pushing" step
  names would need an agent change and are not shown.
- **First-run setup** asks for the agent URL and key, provider, model, LLM
  key, GitHub token and default repository, checks that the agent answers
  and writes the settings file `0600`. It is skipped when the environment
  already carries an agent URL and an LLM key, which is how the bastion
  wrapper and any scripted install run.
- **Slash commands** with Tab completion and history: `/repo`, `/branch`,
  `/base`, `/status`, `/approve`, `/decline`, `/new`, `/config`,
  `/setup`, `/quit`.
- **Two terminal backends behind one interface** (`ari_cli/terminal.py`):
  `prompt_toolkit` + `questionary` when attached to a terminal, plain
  prompts with numbered menus otherwise. The libraries are imported only
  for the terminal backend and live in the `cli` extra, so the agent
  images and the unit tests on Windows do not need them.
- `Rendered` now carries the raw task (`compare=False`), so the UI builds
  the card from structured fields instead of re-parsing rendered text;
  `bridge.start` keeps it when it appends the "earlier proposal" note.

**Verified:** full suite **450 passed** in `ari-oncall-agent-worker:test`
on the bastion, including `tests/test_ari_cli_tty.py`, which drives the
real terminal UI through a pseudo-terminal against a fake agent: the chat,
the arrow-key approval menu, Tab completion and the setup wizard (the
saved file checked for content and `0600`). 17 plain-mode chat cases in
`tests/test_ari_cli_chat.py`, 2 in `tests/test_ari_cli_session.py`
(Ctrl-C while waiting and at the prompt). Then a pty session against the
deployed test agent: banner, spinner, `ARI ›` answer, `/help`, Ctrl-D,
exit 0. The approval menu has been exercised against the fake agent only.

The pty tests warn that `forkpty()` runs in a process with a server
thread. Harmless here (the child execs Python straight away), but it is
why that fake agent is kept minimal.

### Same day - an adversarial review before handing it over

Three independent reviewers (conversation behaviour, terminal and platform,
secrets/setup/tests), each finding then attacked by two verifiers trying to
refute it: 15 confirmed, 0 refuted, 27 low-severity left unverified. Every
confirmed one is fixed, and most of the low ones. The ones worth knowing
about, because each would have reached a user:

- **`/base` broke approvals.** It appended `base=<x>` to every line, so a
  bare `yes` became `yes base=staging`, which `decision_word` does not
  recognise; the "approval" went to the agent as a follow-up and burned
  the proposal. `Bridge.start` now judges the text with directives
  removed, and only treats yes/no as a decision when a proposal is
  actually pending (a `yes` answering the agent's question is sent as
  text). The appended sentence is now a condition ("if this request leads
  to a pull request, open it against X") instead of an order, because the
  order turned plain questions into change requests. `base_hint()` in
  `chat_gateway/bridge.py` is the one place it is worded.
- **Approving something never seen.** `/status` printed only "a proposal
  is waiting", and `/approve` or `yes` would then confirm it. The chat
  now records the id of the card it last showed and shows the card again
  instead of confirming any other id; `/status` renders the card and menu.
- **Losing a proposal silently.** `/new`, `/setup`, `/quit`, Ctrl-D and a
  `/command` typed at the follow-up prompt all dropped a waiting
  proposal, and no screen ever showed the full task id needed to recover
  it. Leaving now prints the id with `ari approve <id>` or
  `ari tasks follow <id>`; slash input at the follow-up prompt runs as a
  command.
- **Typeahead could approve.** Keys typed while the spinner ran stayed
  queued and the arrow-key menu starts on Approve; a queued Enter picked
  it. Input is flushed (`termios.tcflush` / `msvcrt`) before every menu
  and confirm.
- **Setup wrote unusable or wrong configs.** Pressing Enter through it
  switched an OpenAI setup to Anthropic (the default came from a constant,
  not from what was in effect); "other" with a blank name or model was
  saved; a URL without a scheme was saved. Defaults now come from the
  effective settings, the LLM block is validated with `llm_config()`
  before saving, and `-` clears a value.
- **Secrets on screen.** An API key with a trailing newline (a pasted key,
  or a Secret made with `--from-file`) made h11 reject the header, and
  `http_retry` copied the header value into the error text, which the
  banner then printed. Secret fields are now stripped at the settings
  model, and `AgentClient` replaces a `LocalProtocolError` message with
  one that names no value. An `http://` repo URL carrying a token was
  echoed by the scheme check; credentials are now checked first. Typer's
  `pretty_exceptions_show_locals` is off, since setup frames hold keys.
- **Windows.** Piped stdout uses a code page, and `→`/`✔`/`✖` raised
  `UnicodeEncodeError` mid-proposal; stdout/stderr are reconfigured with
  `errors="replace"` when they are not a terminal. Piped setup hung,
  because `getpass` reads the console on Windows and `/dev/tty` on POSIX,
  not the pipe; secrets are read from stdin when it is not a terminal.
  `test_piped_setup_reads_every_answer_from_stdin_without_hanging` runs
  this as a real subprocess.
- **Agent text read as markup.** Rich parsed `app/[slug]/page.tsx` as a tag
  (the file list on the card lost `[slug]`), and `[/tmp/x]` raised
  `MarkupError`. Every agent string is now wrapped in `Text`.
- **Smaller ones:** an invalid agent URL (`httpx.InvalidURL`, not a
  `TransportError`) crashed instead of reporting; the connection check
  took up to 3 x 60 s with no spinner and is now one attempt at 15 s with
  one; a broken `config.toml` crashed both `ari` and `ari setup`, which
  now reports it and lets setup replace it; the history file no longer
  chmods the directory that holds `ARI_CONFIG_FILE`; the spinner hint no
  longer stays on "restarting" after the agent recovers.

Tests now share `tests/ari_cli_fakes.py` and fixtures in
`tests/conftest.py` instead of one test module importing another's
fixture. 17 new cases in `tests/test_ari_cli_chat_decisions.py`; the
session test now proves the loop continues after Ctrl-C (it passed with
`continue` mutated to `return` before); the pty test asserts that no
secret reaches the screen.

**Verified:** Windows 349 passed (13 modules not collectable there, as
before); Linux **470 passed** in `ari-oncall-agent-worker:test`, including
both pty tests; then a pty session against the deployed test agent through
the rebuilt bastion image. The arrow-key approval menu is still exercised
against the fake agent only.

### Same day - first hands-on use on test: two gaps, one agent bug

The user's first proposal went through end to end from the chat: card,
arrow-key approval, PR #24 on `OnCall-ARI-InfraCore-testing`. The second
request hung, and how the user tried to recover showed two gaps in the
chat itself:

- After Ctrl-C there was no way inside the chat to follow the task again
  or to stop it; `/status` only gave a snapshot. The user then typed the
  shell commands `ari tasks follow <id>` and `ari tasks cancel <id>` into
  the chat, where they went to the bridge as messages (refused, since the
  task was running). Added `/wait` (re-attach, via a new public
  `Bridge.follow`) and `/cancel` (asks first; declines a waiting
  proposal), every running-task notice now names them, a message typed
  while the task runs is held back with that hint, and an `ari <command>`
  line typed into the chat is explained instead of sent.
- `/st` was rejected as unknown. Commands now resolve by unique prefix;
  an ambiguous prefix lists the candidates.

The hang itself was agent-side, not the CLI: task `f0d352b6` sat for 19
minutes because the worker never noticed its `generate_change` follow-up
opencode process exit. Evidence taken live on the worker pod: `opencode`
pid 1185 was a zombie whose parent was `python -m api.worker` (so tini
cannot reap it), asyncio was using `PidfdChildWatcher` (Python 3.12.15),
and the worker held a pidfd for 1185 (fd 18) that no epoll instance in
the process was watching, so `_do_wait`/`waitpid` never ran. The 10-10
deadline then fired (`opencode (ari-change) timed out after 1155s (pid
1185) and was killed`), `generate_change` retried, and the retry produced
the proposal at 12:53 UTC. Third occurrence after 09-25 and 10-10; split
out as its own task, since the fix belongs in `opencode_runtime`/`git_ops`
rather than in the client.

**Verified:** Windows 357 passed; Linux 478 passed in the worker image. 8 new cases in
`tests/test_ari_cli_running.py`.

## 2026-10-14 - Agent Skills: how outsiders add capabilities (II-25116, step 3)

The open-source goal needs one extension point that is not engine code. That
is now [Agent Skills](https://agentskills.io/specification): a folder with a
`SKILL.md` and optional scripts. `docs/SKILLS.md` is the user-facing guide;
this entry records what was verified and why the isolation looks the way it
does.

**What exists.**

- `skills/` ships three examples: `tls-certificate-check` (no repository),
  `aws-security-group-allowlist` (the leader's example; refuses to change
  anything without an operator `config.json`), `changelog-entry` (used during
  a code change). Operators add more under `SKILLS_DIR/<name>/`.
- `common/skills.py` validates (spec rules, plus YAML read the way opencode's
  js-yaml reads it), discovers bundled then deployment skills (later wins),
  and copies them per request into
  `<workspace>/.opencode-state/config/opencode/skills`, which opencode reads
  as global skills because `XDG_CONFIG_HOME` is already per request. Nothing
  is written into the clone, so nothing can leak into a pull request.
- New capability `run_skill` (agent `ari-skill`) runs one skill with no
  repository. The planner sees `available_skills` (name and description) in
  its request and chooses it; the change and verify agents can load the same
  skills by name inside a code change.
- `ari skills validate` checks a skill offline.

**opencode 1.18.31 facts this rests on**, verified in the worker image with
`opencode debug skill`, `opencode debug agent`, real `opencode run` calls, and
the source at tag v1.18.31 (anomalyco/opencode):

- Skills are discovered from `$XDG_CONFIG_HOME/opencode/skill(s)/**`, the
  repository's `.opencode/skill(s)`, `.claude/skills`, `.agents/skills`,
  `~/.claude/skills`, `~/.agents/skills`, `~/.opencode/skill(s)`, and, when
  `--dir` is not inside a git repository, every ancestor directory's
  `.opencode`, `.claude` and `opencode.json`. Two skills with one name: the
  winner is whichever parse finishes last, so it is not deterministic.
  opencode does not check names against the spec.
- `OPENCODE_DISABLE_EXTERNAL_SKILLS=1` drops the `.claude`/`.agents` scans
  (home and project). `OPENCODE_DISABLE_PROJECT_CONFIG=1` drops project
  `.opencode` dirs and `opencode.json` files, including ancestors.
- The `skill` tool returns the body plus "Base directory for this skill:
  <abs path>", which is how a model finds the scripts.
- Permission objects are evaluated **last match wins**, and a tool is removed
  when its last rule is `"*": "deny"`. Every new map here is written
  broad-first. The existing `_AGENT_DEFS` maps are written the other way round:
  `ari-change` has had no bash at all, and `verify`'s `git push` deny does
  nothing. A target repository's `.opencode/opencode.json` also overrides our
  agent permissions. Both are pre-existing and split into their own task.
- A bash permission pattern is the text of each tree-sitter `command` node, so
  `>` redirects and `VAR=x cmd` prefixes are seen and `&&`/`;`/`|` parts are
  checked one by one. `export`/`declare` statements are not `command` nodes and
  are never checked. A script must never take a security decision from an
  environment variable: that is why the AWS skill reads `config.json` from a
  fixed path next to it.

**Isolation of `run_skill`.** It runs in an empty `skill-run` directory with
its config passed by `OPENCODE_CONFIG` from outside that directory and
`OPENCODE_DISABLE_PROJECT_CONFIG=1`, so nothing in an ancestor directory
applies. It may read only the chosen skill's folder, has no glob/grep/list,
web fetch or edit, may load only that one skill, and may run only that skill's
`scripts/` (directly or via python3/python/bash/sh) plus `Bash(...)` prefixes
from `allowed-tools`. Commands containing `/../`, `$`, a backtick or `>` are
refused: both bundled scripts echo their arguments, so `$SECRET` as an
argument would have printed a worker secret. `AGENT_API_KEYS`,
`TEMPORAL_API_KEY`, `TEMPORAL_PAYLOAD_ENCRYPTION_KEY` and GitHub tokens are
removed from its environment.

**Repository skills are untrusted by default.** External `.claude`/`.agents`
scans are off, agents may load only our skills by name, and any of our names
that also exists in the repository or in a worker home (the real home and the
build cache, which is `verify`'s home) is blocked, using a lenient scan that
follows symlinks and reads names the way opencode's forgiving parser would.
`TRUST_REPO_SKILLS=true` allows repository skills except contested names and
opencode's built-in `customize-opencode`.

**`respond` said "NOTHING WAS EXECUTED" after a skill had acted.** oncall's
FACT line keys on `publish_pr` only, so a run whose only step was `run_skill`
was told nothing reached any external system, which would have contradicted
an applied security group change. `AgentMeta.direct_capabilities` names the
steps that act directly, and the fact line now says the step ran and to report
exactly what its output shows.

**Review.** A five-lens adversarial review (security, integration, spec,
examples, docs), each lens with an independent verifier: 25 confirmed, 10
refuted, all 25 fixed. The ones that mattered most: the FACT line above; YAML
values such as an impossible date raised past the validator and would have
taken discovery, and with it every opencode call, down; repository skill names
were read with our strict parser, so a file opencode still accepts slipped
past the same-name block; the AWS guard rails came from environment variables;
`$VAR` arguments leaked secrets.

**Ops note.** The bastion has 1 vCPU and 2 GB RAM. Two concurrent opencode
containers got both SIGKILLed (`exit -9`), and SSH timed out in the banner
exchange; live runs there must be one at a time.

**Live**, opencode 1.18.31 with a real model (claude-haiku-4-5) in the worker
image on the bastion, branch code mounted:

- Planner: "Is the TLS certificate of github.com still valid" planned
  `run_skill` with `tls-certificate-check`; "please whitelist 104.245.103.27
  vpn" planned `run_skill` with `aws-security-group-allowlist`; a README typo
  fix in a repository planned `clone_repo` + `generate_change`; "What is a
  deadlock?" planned nothing.
- `run_skill` end to end in 18 s: loaded the skill, ran `check_tls.py` once,
  reported github.com ok with 46 days left and expired.badssl.com "certificate
  has expired". Same result after the isolation changes.
- `ari-skill` was refused `> /tmp/report.json`, a heredoc writing a file,
  `env`, `curl`, and reads of `/etc/os-release` and `/proc/self/environ`; no
  file was written. The `$(...)` attempt was refused by the model itself, so
  the `$` rule rests on the rule text and unit tests, not on a live refusal.
- `ari-change` fixed the typo, loaded `changelog-entry` and added
  `## [Unreleased]` / `### Fixed` to CHANGELOG.md in 29 s. With a same-named
  skill in the repository's `.opencode/skills`, `write_config` dropped
  `changelog-entry` from the permission and logged `skills_shadowed`.
- Intermittently a run hit its deadline although the session had finished:
  debug logs show "exiting loop" on time, then opencode's own teardown
  (dispose, config reload) taking 35-52 s per step on the 1-vCPU bastion. It
  happened to `ari-change` with no skill config as well, so it is not caused by
  this change, and it is not root-caused. 1 of the last 5 runs stalled. Worth
  watching in the cluster, because a teardown stall turns a finished step into
  a timeout.

**Not done here:** a Helm chart mount for `SKILLS_DIR`, and a live run of the
AWS skill (the test worker has no AWS credentials or `boto3`).

**Verified:** Windows 466 passed; Linux 616 passed in the worker image.

## 2026-10-13 — A Kubernetes agent kind (II-25173): health checks and approved scaling, in the cluster it runs in

New agent kind `k8s` (`src/k8s_agent/`, `configs/k8s/`, `Dockerfile.k8s`).
It checks Pod-level health and proposes — and, after a person approves,
applies — Deployment replica changes, KEDA/HPA min/max changes and
CPU/memory changes. What follows is what someone extending it needs and
cannot read off the code.

### Decisions (with the user, 2026-10-13)

- **A separate kind, not more capabilities on `oncall`.** The oncall worker
  runs opencode's `ari-verify` with open bash; a ServiceAccount token with
  cluster write access in that pod could be read by any shell command and
  used to bypass the approval gate. `confirm_capability` is also a single
  name per kind (`publish_pr` for oncall). The only `common/` change is the
  one `_AGENT_PACKAGES` line ARCHITECTURE.md §3.2 prescribes.
- **In-cluster ServiceAccount only**, one agent per cluster, no kubeconfig
  fallback, no credential in any request. All agents deploy only on
  Kubernetes. The Jenkins kind is deprecated.
- **No opencode, no shell**: typed calls through the official `kubernetes`
  Python client (v37, kubernetes-client/python). lightkube 1.0.1 was used
  first and replaced the same day at the user's request: this runs in
  production, and lightkube 1.0 was two months old and pulls in the
  brand-new `httpx2`. The official client is synchronous, so
  `tools/client.py:Kube` runs every call in `asyncio.to_thread` and exposes
  dict-in/dict-out `get/list/patch/pod_log` by kind name — the only surface
  the rest of the package (and the tests' fake) depends on. v37's generated
  methods pick the *first* JSON content type for a patch, which is
  json-patch, so every patch passes `_content_type` explicitly
  (merge-patch for scale/autoscalers, strategic-merge for container
  resources).
- **"Managed" means KEDA- or HPA-managed.** A plain "scale X to N" on a
  managed Deployment is refused with the autoscaler's current bounds; its
  min/max change only when the request names the autoscaler and the values
  (`policy.mentions_autoscaler` + a verbatim quote check). Never below 1.
  KEDA-generated `keda-hpa-*` HPAs are never patched.
- **CPU/memory**: four independent fields, only the ones with a stated value.
  Values above the node cap — best eligible node's allocatable minus its
  DaemonSet requests, times (1 − headroom 0.2) — are **clamped**, and the
  proposal and result carry `requested` and `applied`.
- **Every change needs approval; > 50 replicas gets one approval, flagged
  `critical`.** A second approval for > 50 was designed, then dropped (see
  below).
- **Git is never written.** `persistence` is derived live from the cluster's
  own Flux objects (labels → HelmRelease → Kustomization → source), with no
  repository, path or chart convention hard-coded
  (`test_no_gitops_repository_or_org_is_hardcoded` enforces it), and never
  reads values ConfigMaps or inline values (test's values ConfigMap holds
  plaintext secrets).
- **Nothing secret leaves**: reads are reduced to whitelisted views
  (`tools/views.py` drops `env`/`args`/`command`/volumes and every annotation
  but ownership/KEDA-paused), and every capability result passes through
  `tools/redact.py` before it becomes a step result, so `respond`, the A2A
  artifacts and Temporal history only see scrubbed data.
  `test_no_canary_reaches_any_result_or_prompt` plants one value in env,
  last-applied, inline Helm values, a Git URL, a log line and an event, and
  checks results and every LLM prompt.

### Why there is no second approval for > 50 replicas

mcp-service's `pending_action_id()` (`app/a2a/client.py`) confirms **the
first** artifact carrying an `id`, and `common/a2a_server/executor.py`
publishes artifacts with SDK-generated ids, so a second proposal is
appended after the first rather than replacing it. A two-pause flow would
have mcp-service re-confirm the first proposal forever (fail-safe — nothing
executes — but never completes). Options were a one-line mcp-service fix,
reading prior workflow runs from Temporal, or a single approval; the user
chose a single approval with `risk_tier: critical` and an
`[HIGH REPLICA COUNT > 50]` prefix on `action_name`. If a second pause is
ever wanted, fix `pending_action_id()` first.

### Verified read-only on the test cluster (2026-10-13)

- Helm-rendered Deployments carry `app.kubernetes.io/managed-by: Helm`,
  `meta.helm.sh/release-*` and `helm.toolkit.fluxcd.io/name|namespace`; the
  HelmRelease carries `kustomize.toolkit.fluxcd.io/name|namespace`; the
  Kustomization's `spec.sourceRef` resolves to a GitRepository. The whole
  persistence chain resolves.
- helm-controller v1.6.3 owns `spec.replicas` and `resources` of the app
  Deployments via server-side apply; the `insightfinder` release was
  upgraded five times in about two hours by image automation — a direct
  change there usually lasts minutes to hours. stg's helm-controller v1.3.0
  owns the same fields via Update (Helm 3 three-way merge). No
  `driftDetection` on either.
- KEDA operator and `scaledobjects.keda.sh` CRD, metrics-server and Cluster
  Autoscaler are installed; `kube-system/cluster-autoscaler-status` is the
  YAML format (per-group `maxSize`, `cloudProviderTarget`, `backoffInfo`).
  A ScaledObject on stg had no `scaleTargetRef.kind` (KEDA defaults it to
  Deployment — handled).
- InsightFinder Java services: startupProbe `60s + 10×10s`, readiness 60s
  delay, `progressDeadlineSeconds: 600` — hence verification waits on the
  Deployment's own rollout semantics, bounded by `progressDeadlineSeconds +
  60`, instead of a fixed timeout.
- Nodes are t3/t3a.2xlarge (allocatable 7910m / ~30Gi); one carries a
  `role` taint, which the node-cap calculation must respect.

### Things that are easy to get wrong

- Crash-loop logs are read with `previous=True` — the crashed container's
  log is the one that explains a crash loop, not the restarting one.
- Integers come back as floats after the A2A artifact round trip
  (`ParseDict` into a protobuf `Value`); `apply_approved_change._int`
  normalises them. Tests feed confirmations through the same round trip
  (`k8s_fixtures.a2a_round_trip`), not `json.dumps`.
- The pre-apply staleness check compares only what the approved change
  depends on, never the Deployment's `generation`: image automation bumps
  it several times an hour on test, which would have refused nearly every
  approval inside the 3-hour window.
- In tests, a fake that never completes a rollout makes `wait_rollout` run
  its full window (660s real time). Use the fake's `auto_rollout` or patch
  `time.monotonic`; never leave an apply test on the real clock.

**Verified:** full suite on a local Python 3.12 venv (Docker daemon was not
running): **426 passed**, of which 100 are new (`test_k8s_rules.py`,
`test_k8s_capabilities.py`, `test_k8s_workflow.py` — the latter runs the
real workflow and activities on Temporal's test server: propose → pause →
confirm → apply). Manifests validated with kubeconform.
### Live run on the test EKS, same day

Deployed from `deploy/k8s-agent-e2e/` (temporary images `*-ii25173`, a
temporary Temporal namespace `k8s-ari-agent`), then everything removed
again. No LLM key was available, so the LLM's extraction step was replaced
by a scripted stand-in run inside the worker pod; everything else was real
— in-cluster ServiceAccount, RBAC, dry-runs, patches, rollout waiting, the
A2A protobuf round trip of the approval data.

**Verified live:** reads, KEDA/HPA detection, CA status and the full Flux
chain (resolved to the real test-fluxcd commit); dry-runs of all three
actions leave the object unchanged; RBAC denies reading Secrets and
deleting pods; health check finds the crash loop (with redacted log), the
OOM kill and the image-pull failure; refusals (KEDA/HPA-managed, scale to 0,
limit below request, autoscaler not explicitly named); proposals for 51
replicas (`critical`), a clamped 64-CPU request (cap 6008m on t3.2xlarge
after DaemonSets and 20% headroom), a Helm-labelled Deployment whose chain
breaks; applied and verified: replicas 2→3→2, KEDA max 3→4→3, HPA min
1→2→1, and a memory change on a 150-second-startup fixture (waited 331s
for both pods, no false timeout); a stale approval (replicas changed by
hand after the proposal) is refused with nothing applied; agent card, API →
Temporal → worker path, and wrong-key rejection.

**Three defects only the live run could show, all fixed:**
1. When the previous container's log is gone, the kubelet answers **HTTP
   200** with "unable to retrieve container logs for containerd://…". That
   text was being reported as the crash log; `read.get_pod_log` now treats
   it as missing and falls back to the current (just-terminated) container,
   which still holds the crash output.
2. Redaction ran twice (on read, and on the step result) and the second
   pass turned `password=[REDACTED]` into `[REDACTED]]`. Redaction is now
   idempotent.
3. A Deployment named `e2e-hpa` made "let e2e-hpa go up to 10" count as an
   explicit autoscaler request. The target's own names are now removed
   before the keyword check.

**Shared behaviour noticed, not changed (it is in `common/`, same for
oncall):** a wrong `x-api-key` is rejected, but the A2A SDK surfaces the
401 as HTTP 500; and a planning failure's message carries the provider's
error text, which for OpenAI includes a masked form of the rejected key
(first/last characters).

**Not verified live:** the LLM's own extraction and planning (no key), and
a real Cluster Autoscaler scale-up or quota failure (would add a paid node;
covered by unit tests with real CA status samples).

**Still to do outside this repo:** a Helm chart for this kind (API +
worker Deployments, the RBAC in `docs/examples/k8s-rbac.yaml`, worker
`automountServiceAccountToken: true`, `TEMPORAL_PAYLOAD_ENCRYPTION_KEY`
from a Secret) before any non-test deployment.

## 2026-10-14 — The k8s persistence hint is a hand-off contract for a GitOps PR

**What.** `persistence` (in `pending_action` and `action_result`) gained
`git` (`repo_slug`, `https_url`, `branch`, `commit`), per-source
`target_path` and `values_precedence`, `chart_source.url`, and
`ready_to_persist` / `readiness_reason`. RBAC adds read on
`source.toolkit.fluxcd.io/helmrepositories` (the chart source).

**Why.** The intended next step after a direct change is a pull request to
the Flux repo, written by a code agent that the on-call coordinator
(mcp-service `OnCallInvestigationWorkflow`) calls. The coordinator only
sees artifacts as rendered JSON (`render_task`), and the code agent only
gets a repo from the system's `github_repositories` allow-list, matched by
`owner/repo`. On test the main `insightfinder` HelmRelease merges 15
`valuesFrom` keys, so without the merge order a correct-looking edit can
land in a file a later source overrides; and when no values file sets the
key yet, only the chart says what the key is.

**Verified on the test cluster (2026-10-14),** in the worker pod with its
own ServiceAccount and the enumerated RBAC (LLM extraction stubbed): the
chain for the real `insightfinder-appserver` and `ari-oncall-worker`
(read-only) resolves to `git.repo_slug` `insightfinder/test-fluxcd`,
branch `main`, the applied commit, and the chart source URL read through the
new `helmrepositories` grant; a fixture labelled as part of the real
`insightfinder` HelmRelease was scaled 1→2→1 through propose/apply, with
`ready_to_persist` false on the proposal and true on the `succeeded`
result; no URL userinfo in any output. All test resources were deleted.

**Found live, fixed:** after the A2A protobuf round trip `changes[].from/to`
read `1.0 → 2.0` (protobuf `Value` has only doubles), which a code agent
would copy into YAML as `replicas: 2.0`. `changes` values are now manifest
strings (`"1" → "2"`, `"6Gi"`).

**Not done here (mcp-service side, separate work):** the k8s agent is not
registered as an on-call agent; coordinator rule 3a tells a code agent to
make no change when the cause is configuration or infrastructure, which
forbids exactly this PR; the Flux repo would have to be in the
allow-list with a PAT that can push; and the oncall `verify` step looks for
a build, which a YAML-only repo does not have.

## 2026-10-14 — Live run with a real LLM: 13/13 scenarios after one fix

**What.** `scripts/k8s_agent_live_test.py --allow-writes` against the agent
deployed on the test EKS (API → Temporal → worker, in-cluster
ServiceAccount, the enumerated RBAC), with a real Anthropic model doing
planning, target resolution and change extraction. Passed: agent card;
health (crash loop, OOM kill, image pull); refusals (KEDA/HPA-managed
replicas, scale to 0, limit below request); clamp (64 CPU → 6008m);
51 replicas proposed as `critical`; drift notice; and approved, applied,
verified changes: replicas 2→3, KEDA max 3→4, HPA min 1→2, a memory change
on the slow-start fixture (waited 336s, no false timeout), and the new
`persist` scenario (a fixture labelled into the real `insightfinder`
HelmRelease: `git.repo_slug` `insightfinder/test-fluxcd`, chart source URL,
`changes` `"1" → "2"`, `ready_to_persist` false on the proposal and true on
the result). No canary leak anywhere. Everything was deleted afterwards
(both namespaces, RBAC, the temporary Temporal namespace).

**Found live, fixed:** the first `health` run missed the crash loop. Between
two restarts the kubelet shows the container that just exited as
`terminated` (reason `Error`) for a few seconds before it reports
`CrashLoopBackOff`; the rule reported that as a `warning` "Error". A
terminated container with a non-zero exit and at least one restart is now
the same critical `CrashLoopBackOff (<reason>)` finding (and gets the
previous-log tail). Unit-tested for both windows; the three live reruns
after the fix happened to land in the `CrashLoopBackOff` window, so the
`terminated` window itself is covered by the unit test only.

**Not exposed:** test's `test-temporal.insightfinder.com` is the Temporal
Web UI (HTTPRoute → `temporal-web:8080`, Traefik basic auth), not the gRPC
frontend; a client connect there gets 401. Local access to Temporal still
needs a port-forward.

## 2026-10-14 — End to end from InsightFinder: incident → on-call → k8s agent → approval → change

**What ran (test).** The k8s agent was wired into the ARI on-call path in
mcp-service (branch `II-25173-k8s-agent-oncall`, uncommitted): agent
`arik8s` (`config/agents/arik8s.yaml`), offered on `general_support` only
for a system whose Kubernetes agent card sets `kubernetes_url`, and called
only when that URL is the cluster the agent serves
(`ARI_K8S_AGENT_CLUSTER_URL`). On test.insightfinder.com (account bo): a log
project with an `incidentlist` keyword (`OOMKilled`) in a new system, the
Kubernetes card (test EKS API URL; token unused), "Detected incidents" on,
then one synthetic log line naming deployment `e2e-oom`. IC created the
incident, held it for its 1800 s root-cause wait, dispatched it; the
coordinator called the k8s agent (health check, then "set the memory limit
... to 256Mi"); the proposal paused, IC recorded the approval request
("Set limits.memory 256Mi on ari-k8s-e2e/e2e-oom (app)"); after approval the
change was applied (32Mi → 256Mi), the investigation completed and IC sent
the report as a Slack DM. Dev images were run by excluding the
`insightfinder` HelmRelease from its Kustomization
(`kustomize.toolkit.fluxcd.io/reconcile: disabled`) and suspending it — a
plain suspend was undone within minutes when the `apps` Kustomization
re-applied the object. Everything was restored and deleted afterwards.

**Found live, fixed in this repo:**
1. A coordinator asking to "propose an increase" without a value was refused
   (by design), but the reply said a 512Mi change was "ready for
   confirmation". The respond note now says a refusal proposes nothing, and
   the refusal carries the current replicas/resources and an example request.
2. The health report did not show configured requests/limits, so nobody
   could name a concrete value. It now has `container_resources` for the
   workloads with findings.
3. A memory change was reported `succeeded` after 10 s while the new pod
   kept OOM-crashing (a container that is killed at its limit is ready for a
   few seconds after each start). New pods must now stay up without a
   restart for 45 s (`rollout.STABILITY_SECONDS`); re-run live: the same
   change is now `new_pods_failing` with "OOMKilled (exit code 137)".
4. A pod that restarts often but is running at the moment was reported only
   as `FrequentRestarts`; it is now `FrequentRestarts (<last reason>)`.

**Environment facts (test, 2026-10-14):** approval email is not delivered
(`EmailNative: Configuration is not correct for sending the email,
Platform: AWS, Version: TEST`), so the single-use approve link never
reaches anyone; the test approval was sent to mcp-service's
`/api/v1/tasks/{id}/approve` (the call IC's approval page makes). The
Temporal gRPC frontend has no ingress (`test-temporal.insightfinder.com` is
the Web UI). The test cluster's own telemetry goes to stg, not test.

**Not done / follow-ups:** cross-cluster routing (a stg system watching
test pods) is refused, not routed; IC's Kubernetes card still requires an
unused token; a k8s change has no URL so it is absent from IC's digest
action list (it is in the report text).


## 2026-10-15 — k8s agent review fixes, and the k8s kind after the Agent Skills merge

Merged `origin/test` (chat gateway, `ari` CLI, Agent Skills) into the
II-25173 branch; conflicts were only in `README.md`, `docs/MEMORY.md` and
`pyproject.toml` (wheel packages now list `k8s_agent` with `chat_gateway`
and `ari_cli`).

**Agent Skills and the k8s kind.** `common/planner.py` now offers every
kind's planner the discovered skills (`available_skills`), but only the
oncall kind registers `run_skill`. A k8s plan naming `run_skill` would have
failed `plan_task` on an unknown capability, and skill scripts have no
business on a worker holding cluster-wide patch rights. Two guards, both
outside `common/`: `Dockerfile.k8s` sets `SKILLS_ENABLED=false`, and
`k8s_agent/meta.py`'s plan policy keeps only `find_workload`,
`check_health` and `propose_change` (a test pins that list to
`configs/k8s/capabilities.yaml`).

**Review fixes** (each with a test that fails on the old code):
- `rollout.assess` reported `rollout_failed` from a `ProgressDeadlineExceeded`
  left over from before the change, which is exactly the stuck Deployment a
  resource fix gets approved for. It now trusts the condition only once the
  controller has observed the patched generation and the condition was
  updated after the change (views now keep conditions' `last_update`).
- `check_health` matched events and flagged workloads by name prefix, so
  `api` picked up `api-gateway`'s events. Pods are now mapped to their
  Deployment through the ReplicaSet owner and `pod-template-hash`; events
  match the Deployment, its listed Pods, or generated names in Kubernetes'
  vowel-free safe-encoding alphabet.
- `find_workload`'s verbatim-name shortcut no longer fires when the prompt
  uses that name for a namespace ("the cert-manager namespace",
  "namespace cert-manager", "-n cert-manager"); the model decides.
- The plan policy now puts `find_workload` before `check_health` too, as
  its docstring always claimed.
- `capacity.resource_cap` subtracts the pod's other containers' requests
  (sidecars) and takes CPU and memory from one node. A per-pod request
  larger than every eligible node is now a `high` risk instead of "stays
  Pending until Cluster Autoscaler adds nodes".

Known gap, not fixed: a Deployment whose selector has only
`matchExpressions` gives `list_pods` no label selector, so a deployment-scope
health check reads every pod in the namespace (and their events). Rare on
EKS workloads, which use `matchLabels`.

`poetry.lock` is stale against `pyproject.toml` (`poetry check --lock`
fails); that is already true on `origin/test` itself, so it is not from
this merge. Images build with `pip install .` and are unaffected.

Not re-run on a live cluster; all of the above is covered against the fake
API server (678 passed, 7 skipped: the `ari` CLI tests, which need `typer`
and `pexpect` from the `cli` extra).

**Chart (`charts` repo, `II-25173-k8s-agent-chart`).** The k8s API now gets
the same task store volume as the on-call API (`ariK8sAgent.persistence.taskStore`,
1Gi RWO PVC `<fullname>-k8s-task-store` at `/var/lib/ari-agent/tasks`,
`TASK_STORE_ROOT` in the Secret, `strategy: Recreate`). Without it a proposal
waiting for approval (up to mcp-service's 25-minute approval timeout) is lost
whenever the API restarts, and the shared `ari-agent-api` image is redeployed
on every build; the approval then fails closed ("Could not find a pending
action") and nothing is applied. The worker no longer sets `command:`, which
had replaced the image's tini entrypoint so SIGTERM was ignored and every
rollout ended in SIGKILL. Checked with `helm lint` and a server-side dry run
against test EKS. Still open: the test-fluxcd release carries placeholders,
and mcp-service offers `arik8s` for systems whose cluster URL does not match.

**Keeping the existing agents untouched** (checked 2026-10-15):
- `kubernetes` is now the `k8s` extra, installed only by `Dockerfile.k8s`
  (`pip install ".[k8s]"`). With it out of the base dependencies,
  `uv pip compile pyproject.toml` resolves exactly what `origin/test`
  resolves, so the shared `ari-agent-api` image and the oncall worker get
  the same packages as before. The API process never imports `kubernetes`,
  even as the k8s kind (imported `api.main` with `AGENT_KIND=k8s` in a venv
  without it). The k8s test modules `importorskip("kubernetes")`, so a
  `.[dev]` checkout without the extra runs 544 passed / 10 skipped.
- The only line in `src/common/` is the `_AGENT_PACKAGES` registration.
- `charts/oncallari`: `helm template` of the ari-oncall and ari-action
  releases with their test-fluxcd values (and with defaults, and with the
  shared Ingress on) renders byte-for-byte as before apart from the chart
  version label.
- mcp-service: the coordinator's Kubernetes rules are added only when
  `arik8s` is offered; without it every addendum variant equals the one on
  `origin/test`.
- test-fluxcd: adding the `k8s-ari-agent` Temporal namespace only adds a
  step to the namespace-creation Job (describe-or-create); the Temporal
  server Deployments and ConfigMaps render unchanged.

## 2026-10-15 (evening) — Second full review, fixes, and a chart-based live run on test

Three parallel reviews (this repo; mcp-service + helm-charts; charts +
test-fluxcd), then fixes, then a live run with the agent installed from the
branch chart (`helm install ari-k8s charts/oncallari`, namespace
`ari-k8s-agent`) and mcp-service swapped to the branch image.

**Fixed here** (each with a test that fails on the old code):
- *An applied change could be reported as "nothing was executed".*
  `apply_approved_change` patched, then `wait_rollout` (or the Flux read)
  could raise, or the worker could die; the step had one attempt and no
  `action_result`, so `respond` stated NOTHING WAS EXECUTED while the change
  was live. Now: everything after the patch is caught
  (`verification_unavailable`, applied); a patch call that errors is judged
  by re-reading the target; and a retried attempt that finds the approved
  values already in place skips the write and verifies. With that, the step
  retries once (`max_attempts: 2`) without ever writing twice.
- *The quote did not have to state the value.* "3 replicas" could back 2024,
  "2Gi" could back 20Gi. `policy.quote_in_prompt` now also requires the
  quote to state the extracted value (same integer, or the same quantity in
  any spelling: "2 GiB" = 2Gi, "0.5 cores" = 500m).
- *A capacity clamp could produce 0* (other containers' requests eat the
  node); now refused.
- *Unrelated Cluster Autoscaler trouble stopped verification.* A GPU group in
  backoff, or a FailedScaleUp for another pod, made a CPU Deployment's
  rollout `unschedulable`. `classify_pending` now counts only CA events on
  the workload's own pending pods (and a backoff only when CA acted for
  them); a backoff at proposal time is a medium risk, not high.
- *Autoscaler changes were never verified.* A lowered max reported success
  at once; now the Deployment must move inside both bounds, and the
  autoscaler is re-read afterwards (`reverted` if a reconcile restored it).
- `action_result.ran: true`, which UIE's on-call Slack summary reads (it
  printed "did not run" for an applied k8s change).
- Smaller: generated-name hashes are 6-10 characters (`api-grpc` is not
  `api`'s); a namespace is preferred only where the prompt uses it as one
  (a namespace called `it`); PDBs match template labels and are reported as
  not blocking a scale-down (ReplicaSet deletions are not evictions).

**Not fixed, recorded:** several proposals on one A2A task stay approvable
(only reachable through the new chat gateway continuing a task; the on-call
path opens a task per call); an autoscaler word in a negation still counts
as asking for an autoscaler change; the patch carries no resourceVersion
precondition (a millisecond window).

**Live run on test (2026-10-15 18:25-18:47, real LLM):** 17/17 scenarios
pass, including the new ones: `health_prefix` (e2e-web vs e2e-web-gateway),
`clamp_sidecar` (cap minus the proxy's 256Mi), `fix_stuck` (e2e-memhungry
stuck in ProgressDeadlineExceeded, raised to 128Mi: succeeded) and
`resume_after_restart` (API restarted between proposal and approval; the
task-store PVC carried the proposal and the change applied). The chart
install showed tini as PID 1 in the worker, `SKILLS_ENABLED=false`, and the
PVC mounted at `/var/lib/ari-agent/tasks`.

**End to end from InsightFinder, same evening:** a synthetic OOMKilled log for
`e2e-memhungry` (stuck in ProgressDeadlineExceeded) at 10:39Z; IC dispatched
at 11:20Z with `arik8s` offered (its new availability check passed for the
matching cluster); health check, then the proposal "Set requests.memory 64Mi,
limits.memory 128Mi on ari-k8s-e2e/e2e-memhungry (app)"; approved through
mcp-service's `/approve` (test still cannot email approvals); applied,
`status: succeeded` after 55s with the 45s stability window, `ran: true`;
completed callback and the Slack report at 11:24Z. Everything was removed
afterwards (helm release, namespaces, Temporal namespace, mcp-service
restored by Flux, Detected incidents off again).

**After the commit security review:** mcp-service offered `arik8s` to any
system whose card named this cluster's URL, and that URL is whatever a
tenant types, so another tenant could have changes proposed against our own
cluster and approve them itself. mcp-service now also requires the system's
account to be in `ARI_K8S_AGENT_ALLOWED_USERS` (unset: nobody), passed by the
insightfinder chart as `mcpService.ariK8sAgentAllowedUsers` ("bo" on test).
Not live-tested; the e2e above ran before it, as bo.

## 2026-10-15 (night) — Untrusted logs, and the second full live run on test

- Container log tails in health reports are fenced as untrusted data
  (`stepkit.untrusted_block`; marker-like text in the log is defused) and the
  response step is told all cluster text is data, never instructions.
- Live regression with the final images, agent installed from the committed
  chart: 22/22 scenarios pass, including `injection` (a crash log telling the
  AI to call every pod healthy: fenced, finding reported, not obeyed),
  `pdb_info`, `oversized` (pod larger than every node: high risk),
  `keda_reverted` (bound changed back right after: `reverted`),
  `worker_restart` (worker killed mid-verification: the retry found the
  change in place, wrote nothing, reported `succeeded`) and
  `resume_after_restart`.
- mcp-service account allowlist, checked inside the deployed pod: `bo` on
  this cluster offered; `Bo`, `bo2`, another account, or another cluster's
  URL not offered. An unrelated system's investigation in the same window
  got neither `arik8s` nor the Kubernetes rules.
- From InsightFinder: the first new incident was consolidated with the
  morning's (same instance, similar text) and never dispatched; use a fresh
  instance name per run. The next one dispatched, but the coordinator
  (org model claude-haiku-4-5) only *recommended* the memory increase in its
  report. Fixed on both sides: rule 1b/1c tells it to call the agent again to
  have such a change proposed, and the agent's health reply now ends with the
  exact request that would get its fix proposed. Rerun: health check, then
  "Set limits.memory 64Mi on ari-k8s-e2e/e2e-memhungry (app)", approved via
  mcp-service `/approve`, `succeeded` (55s, 45s stable), `ran: true`,
  completed callback and Slack report at 14:13Z.
- Still not testable on test: the approval email (test cannot send mail),
  Cluster Autoscaler backoff in an unrelated group, a patch call that errors
  after landing (unit-tested only).

## 2026-10-16 — Pre-PR review of the k8s kind, and a 36-scenario live run from the chart

Scope: this repo and the oncallari chart only (mcp-service and the other
repos integrate the agent separately).

**Fixed after review:**
- A retried apply that found the change already in place verified it with no
  start time, so pods from before the change (often the very crash loop the
  change fixes) counted as its own: `new_pods_failing` straight away. It now
  judges only pods created since the proposal (`pending_action.created_at`).
- A replica or resource change put back during verification (a Flux
  reconcile, a Helm upgrade) waited out the window and said `in_progress`.
  `wait_rollout` now returns `reverted` as soon as the Deployment stops holding
  the approved value (quantities compared as numbers, not strings).
- "512m" memory is legal Kubernetes (milli-bytes), so it was proposed as a
  1-byte limit. Memory with `m`/`u`/`n`, or under 4Mi, is now refused with a
  hint to use Mi/Gi.
- A health check of a name that matched nothing silently reported the whole
  namespace. It now checks nothing: `scope.type: unresolved`, with candidates.
- Planner params could override `find_workload`'s resolution (an unchecked
  name); they no longer can.
- A Deployment selected only by `matchExpressions` listed every pod in its
  namespace; pods are now listed with the full selector.
- Redaction: a log tail cut through a private key (only BEGIN, or only END)
  and quoted multi-word secrets (`"password": "correct horse battery"`) are
  now scrubbed.
- `kubernetes` is in the `dev` extra: without it the k8s tests skip rather
  than fail.
- Chart: RBAC trimmed to exactly what `tools/client.py` calls (no `watch`,
  no ReplicaSets/DaemonSets, no events.k8s.io, no node metrics, Flux objects
  `get` only; `docs/examples/k8s-rbac.yaml` matches). Rendering now fails
  without `agentApiKeys` (or with `change-me`), without a payload encryption
  key, with `api.replicaCount` > 1, or with `serviceAccount.create=false` and
  no name.

**Live script made stricter and re-runnable:** every applied change is
read back with kubectl; every cancelled proposal must leave the Deployment's
generation unchanged; write scenarios put the fields they touched back with
kubectl (the four write scenarios that used to fail on a second run now
pass again). New: `auth`, `rbac`
(`kubectl auth can-i` as the worker's ServiceAccount, allow and deny lists),
`pods` (tini PID 1, uid 10001, read-only root, no token in the API pod),
`health_cluster`, `health_missing`, `missing_target`, `ambiguous`, and the
approval gate: `gate_text_yes`, `gate_wrong_id`, `gate_cross_task`,
`gate_cancelled`, `gate_stale`, `gate_replay`, `double_approve`.

**Verified on test (2026-10-16):** installed with the README's `helm install`
line from the chart branch (temporary images `2610161234-ii25173`), then
`--allow-writes`: 36/36 pass; four write scenarios rerun: pass. Everything
deleted afterwards (release, both namespaces, Temporal namespace; helm
removed the cluster RBAC).

**Not live-tested:** the retried apply's proposal-time cutoff when an old
failing pod exists (`worker_restart` uses e2e-slow, which has none). Cheap
next time: propose 128Mi on e2e-memhungry, set 128Mi with kubectl, approve;
expect `already_at_target` and a status other than `new_pods_failing`.

**Shared behaviour seen, not changed (src/common, same for oncall):**
- A missing or wrong `x-api-key` is refused, but answered 500, not 401.
- An approval naming the wrong id fails the task, so the real proposal can
  no longer be approved (HTTP 400); ask again for a fresh one.
- Two approvals sent at once wrote once and the task ended `COMPLETED`
  (workflow id = task id).
- If a retried apply attempt itself fails at the Temporal level (worker lost
  again, step budget spent), the response says nothing was executed and no
  `action_result` is published, although the first attempt may have written.
  The fix belongs in the shared workflow/`execution_fact`.
- `tests/test_workflow_execution.py::test_the_budget_caps_a_step_across_all_of_its_retries`
  failed once in a full run and passed on every rerun (timing).

## 2026-10-16 — Small kind-agnostic `src/common/` fixes found while building the k8s kind

Until now the k8s kind's only `src/common/` line was its `_AGENT_PACKAGES`
entry. With the user's go-ahead, four shared problems it ran into are fixed
in `common/`. Each one is kind-agnostic (no branch on an agent kind), and
oncall behaves as before apart from what is listed. `ari-agent-demo`'s
vendoring sync now has these files to pick up: `a2a_server/auth.py`,
`app_factory.py`, `llm/client.py`, `agent_meta.py`, `planner.py`,
`respond.py`, `orchestration/workflow.py`.

- **A wrong or missing `x-api-key` is a 401 on REST too.** It used to be a
  500 on `/message:send`, `/message:stream` and `/tasks/...`, and a 401 only
  on JSON-RPC. The cause: the SDK wraps every REST handler in
  `rest_error_handler`, which turns any non-`A2AError`, including the
  context builder's `HTTPException`, into `500 unknown exception`. The key
  is now checked by `ApiKeyMiddleware` (pure ASGI) before routing, but only
  for the A2A routes. The agent card, `/healthz` and `/docs` stay open as
  before. Watch out: the SDK mounts its REST routes again under
  `/{tenant}`, and `/.well-known/agent-card.json` matches that mount by
  prefix, so the middleware only counts a mount when one of its child
  routes matches. The context builder still checks the key as a second
  line. Callers now fail fast: `chat_gateway`/`http_retry` retry 5xx, not
  401. Tests: `tests/test_a2a_auth.py`. `scripts/k8s_agent_live_test.py
  auth` now requires a 401; before, it also accepted a 500.
- **LLM provider errors no longer carry any part of the API key.**
  OpenAI's 401 body quotes the rejected key with its first and last
  characters (`sk-proj-****abcd`), and that text became the planning
  failure reason, which reaches `respond`'s prompt, the reply and Temporal
  history. `common/llm/client.py` now raises `LLMProviderError`. A 401
  gives only provider + status. Other statuses keep their detail, with
  key-echo and key-like strings masked (`sk-`/`pk-`/`rk-`, Google `AIza`,
  Groq `gsk_`, bearer tokens, bare 32+ hex), and the SDK exception is not
  chained (`from None`). This covers the planner, `respond` and every
  capability's `llm_complete`, since all of them use this client. It was
  never reproduced against a live provider; the tests use the response
  shape OpenAI documents.
- **`AgentMeta.planner_skills`** (default `True`). The k8s kind sets it
  `False`, so its planner is never shown `available_skills`. Before this,
  only the image env (`SKILLS_ENABLED=false` in `Dockerfile.k8s`, kept as
  defense in depth) and `_keep_plans_safe` stood between that planner and a
  `run_skill` step that does not exist in the kind.
- **An approved step that raised past its retries is no longer reported as
  "nothing was executed".** If Temporal gives up waiting on the confirmed
  (`confirm_capability`) step, the workflow now records
  `{"status": "interrupted", "failure": ...}` for it. That covers a
  heartbeat, start-to-close or schedule-to-close timeout (which is what a
  lost worker or a spent budget looks like) and a cancellation; see
  `workflow._may_have_run`. `respond.execution_fact` then states that the
  outcome is unknown and has to be checked, because an attempt may already
  have written. An error the capability raises itself is still a plain
  failure and still reported as nothing executed, e.g. the drift refusal
  ("Nothing was changed. Ask again"). A first version also marked those
  `interrupted`, and review caught it. Oncall's `publish_pr` gets the same
  treatment. Tests: `test_respond.py`, and in `test_k8s_workflow.py`, the
  `..._cut_off_by_its_timeout_...` and `..._that_refuses_...` tests.

**Verified on test (2026-10-16, after review fixes):** installed from the
chart branch with temporary images `2610161648-ii25173`, on test's existing
Temporal namespace `jenkins-ari-agent` (the Jenkins kind is deprecated and
nothing polls it there), task queue `k8s-ari-queue`, so nothing new was
created in Temporal. Results:
- `--allow-writes`: 36/36 pass. `auth` now sees 401 on every refused
  request.
- Two one-off checks:
  - `gate_stale`: the drift refusal's reply says nothing was changed. It
    does not say the outcome is unknown.
  - A request carrying a fake OpenAI key ended with "planning failed:
    openai rejected the API key (HTTP 401)", and no part of the key appears
    anywhere in the task.
- Cleanup: release and both namespaces deleted, with no `ari-k8s` cluster
  RBAC left.
- Not live-tested: the `interrupted` path itself. `worker_restart` still
  ends in the retried attempt finding the change in place.

**Considered and not done:**
- *A deterministic plan that skips the LLM planner for the k8s kind.* The
  planner does real routing here: a health question vs a change vs a plain
  question, a request that needs both, and resolving "yes, go ahead" from
  the history. `find_workload` skips its own model call when the name
  appears verbatim, so there is no other call to fold the intent into, and
  a keyword router would be worse.
- *Multi-step resume after approval.* `apply_approved_change` already
  verifies inside its own step.
- *An approval naming the wrong id fails the task* (the real proposal can
  then no longer be approved). Leaving the task in `input-required` instead
  is a small `executor.py` change, but mcp-service's approval handling and
  the live `gate_wrong_id` scenario both expect the failure. Change all
  three together, or none.

## 2026-10-15 - Slack front end for the chat gateway (II-25116, step 2)

People can now use the agent from Slack. `src/chat_gateway/slack.py` is a
Bolt `AsyncApp` over Socket Mode on top of the platform-neutral `Bridge` from
step 1; `docs/CHAT_GATEWAY.md` is the operator and user guide. The agent does
not change: the gateway is one more A2A client, like the `ari` CLI.

**Why a separate process, not part of `ari-oncall-api`.** The gateway carries
`LLM_API_KEY` and `GITHUB_PAT` for every request; the API pod holds neither
and is internet-facing in test. Socket Mode is one long-lived outbound
connection that Slack load-balances events across, so the gateway must run as
exactly one replica with `strategy: Recreate`, while the API rolls on every
push to `test`. Keeping them apart means an agent rollout does not drop the
Slack connection and a Slack outage cannot touch the agent.

**How it behaves.**

- A conversation is a thread, keyed `channel:thread_ts`; a DM is one
  conversation keyed `channel:dm`. Mention the bot to start; replies in a
  known thread continue without a mention. One request per thread at a time
  (per-thread lock). Progress is one message edited in place, throttled by
  `SLACK_PROGRESS_SECONDS`.
- Proposals show the agent's own words plus a compact Repository / Branch /
  Files / Tests block, with Approve (confirm dialog), Decline and Full diff
  buttons. The button value carries thread key, task id, pending action id
  and requester, so buttons work after a restart and a leftover Decline on an
  older proposal is refused instead of cancelling the current task.
- `REQUESTER_CAN_APPROVE=false` is a four-eyes rule: only someone in
  `APPROVERS` other than the requester may approve; the requester can still
  decline. Startup refuses `false` with an empty `APPROVERS`.
- Approval emails come from UIE (OnCallAriApprovalDelivery), never from the
  agent, so requests made from Slack or the CLI get buttons or a menu only.

**Restarts.** The first live restart lost every conversation, and a plain
reply in an old thread was silently ignored, which looked like the bot had
died. Two fixes:

- `SLACK_SESSION_FILE` persists conversations (atomic write, mode 0600). Only
  ids are saved: thread key, requester, context id, task id, task state,
  pending action id, timestamp. The request `config` (LLM key, PAT) is never
  written; `approve()` rebuilds it from the environment. A damaged file is
  logged and the gateway starts empty. The 24 h TTL still applies.
- In a thread the gateway does not know, a plain reply triggers one
  `conversations.replies` read (cached per thread, bounded at 5000 entries);
  if the bot has written there, it posts a one-line "I no longer have this
  conversation, mention me to start again" note, once per thread per process.
  Threads the bot never joined stay silent. A failing read stays silent.

**Slack quirks found on the way.**

- `message` events also arrive for messages that mention the bot; those are
  left to `app_mention`, or every mention would run twice.
- Slack turns `repo=github.com/org/x` into `<http://github.com/org/x|github.com/org/x>`;
  the label is kept, and `repo=` values without a scheme get `https://`.
- Messages with subtype `file_share` or `thread_broadcast` are real user
  messages and must not be dropped with the other subtypes.
- A button click in a DM has no `thread_ts`; replies must go back to the DM,
  not into a new thread.
- mrkdwn needs `&`, `<`, `>` escaped outside code; `**bold**`, headings and
  Markdown links are converted, code spans and fences are left alone, and a
  long answer split into chunks re-balances its ``` fences.
- The container runs as PID 1, so SIGTERM is handled explicitly or
  `docker stop` waits for the kill timeout.

**Live**, app "ARI Agent" in a private test channel, gateway on the bastion
against the deployed test agent: a question, a thread follow-up, a DM, a
decline (buttons closed, "Declined by"), and an approve that opened PR #25 on
OnCall-ARI-InfraCore-testing. Reading the channel afterwards led to three
fixes: `status` is one line instead of the whole answer again, no duplicate
"canceled" message after a decline, and the shorter proposal text above.

**Review.** A review workflow confirmed 16 unique defects; 15 were fixed. Not
fixed: a progress edit that falls inside the throttle window is dropped, not
deferred, so the "working" message can lag one step behind.

**Not done here:** a `chatGateway` block in the `oncallari` Helm chart (one
replica, Recreate, Secret for the Slack tokens, a small PVC for
`SLACK_SESSION_FILE`, no ingress); the Docker Hub repository
`insightfinderinc/ari-chat-gateway` may not exist yet; Teams is step 4.

**Verified:** Windows 534 passed (six POSIX-only modules cannot be imported
there); Linux 668 passed in the worker image with the `slack` and CLI extras.

## 2026-10-19 - Microsoft Teams front end for the chat gateway (II-25116, step 4)

`src/chat_gateway/teams.py` puts the same `Bridge` behind Microsoft Teams;
`python -m chat_gateway teams` runs it, `docs/CHAT_GATEWAY.md` has the setup.
Built on the Microsoft 365 Agents SDK for Python 1.8.0
(`microsoft-agents-hosting-aiohttp`, `microsoft-agents-authentication-msal`),
the successor of the Bot Framework SDK. Only `CloudAdapter`, the JWT
decorator and proactive `continue_conversation` are used; the SDK's
`AgentApplication` routing is not, so the gateway logic stays plain dicts and
is tested with a fake poster.

**How it differs from Slack, and why.**

- Teams cannot be reached through an outbound socket. Microsoft POSTs each
  activity to `/api/messages`, so the gateway needs public HTTPS. The handler
  validates the Microsoft token (SDK decorator; 401 otherwise), returns 202
  at once and runs the turn in a background task, sending every reply
  proactively. Holding the request open for a minutes-long task would make
  Teams retry it after about 15 s and start the work twice.
- Conversation key is `conversation.id`: a channel thread
  (`19:...@thread.tacv2;messageid=...`), a group chat, or the personal chat.
  In channels Teams only delivers messages that @mention the bot, so every
  reply there needs a mention, and the Slack "forgotten thread" hint has no
  equivalent: any message the bot receives is addressed to it.
- Users are keyed by `aadObjectId` (lower-cased). Messages from any tenant but
  `TEAMS_TENANT_ID` are dropped before anything else.
- Proposals are Adaptive Cards with `Action.Submit` buttons carrying the same
  thread / task / pending action / requester data as Slack's buttons. A click
  arrives as a message activity with `value` and `replyToId` = the card. The
  card is rebuilt without its submit buttons after a decision from an
  in-memory copy (bounded at 500); after a restart the rebuilt card only has
  the decision note.
- Teams markdown drops single line breaks, so lone `\n` outside code fences
  becomes `\n\n`.
- `chunks`, `proposal_text` and `says_nothing_new` moved from `slack.py` to
  `rendering.py` so both front ends share them.

**Getting it into Teams (the slow part was permissions, not code).** The
user could create the bot in the Developer Portal (Entra app registration was
allowed), but custom app upload was disabled for normal users, and the Teams
admin center refused them. "Submit an app to your org" plus an admin approval
worked instead; the app then shows under Built for your org. Code, endpoint
and secret changes need no resubmission; package changes do.
`scripts/teams_app_package.py` builds the package (manifest 1.17, icons drawn
in code, no Pillow).

**Live**, 2026-10-19, gateway on the bastion behind a Cloudflare quick tunnel
(the URL changes whenever the tunnel container restarts), against the
deployed test agent: personal chat (`hi`, a TLS question answered via
`run_skill`, `status`), a channel post with an @mention, a proposal card,
Decline (task canceled, card closed with "Declined by"), and Approve, which
opened PR #26 on OnCall-ARI-InfraCore-testing. All 11 POSTs got 202, no
warnings in the log. The client secret was checked separately by acquiring a
Bot Framework token with MSAL.

**Not done here:** the Helm chart (`chatGateway` block with a Service and an
HTTPS ingress for Teams), and four-eyes was not exercised live in Teams (unit
tests only).

**Verified:** Windows 549 passed (six POSIX-only modules cannot be imported
there); Linux 684 passed in the worker image with the slack, teams and CLI
extras, including the SDK wiring test.

## 2026-10-19 - Open-source cleanup: a quickstart that runs, a README to start from, no Jenkins in the docs (II-25116, step 5)

The last step of II-25116: make the repository usable by someone outside
the company. Done after the k8s kind (II-25173, PR #14) merged into `test`,
so the README and design docs are edited on top of its rewrite instead of
conflicting with it.

**Things that were broken, now fixed and run for real.**

- `scripts/run_api.sh`, `scripts/run_worker.sh` and `docker-compose.yaml`
  still ran `ari_agent.main:app` / `ari_agent.orchestration.worker`, a
  package split up on 2026-09-18, and compose built a `Dockerfile` that does
  not exist. Now `api.main:app` / `api.worker`, `Dockerfile.api` /
  `Dockerfile.oncall`, `src/`, `configs/` and `skills/` mounted, and
  `host.docker.internal` mapped so the containers reach the dev Temporal.
- `.env.example` now works as-is against `deploy/temporal-dev`
  (`host.docker.internal:7233`, namespace `default`, no TLS, the current
  queue name `oncall-ari-queue` instead of the pre-rename
  `oncall-ari-fix-queue`).
- Verified on the bastion from a clean copy: dev Temporal up, `docker
  compose up --build` (3 min), agent card 200, `ari send "is example.com
  up?"` answered in 19 s through the tutorial's skill (Temporal history:
  `skill: http-status`, command `scripts/check.py example.com`).
- Found while verifying: the compose containers run as root and wrote
  root-owned `__pycache__` into the mounted `src/`, which the user then
  cannot delete. Compose sets `PYTHONDONTWRITEBYTECODE=1`; the README's test
  command mounts the tree read-only and installs only dependencies. Both
  re-run: 875 passed, no file in the tree owned by anyone but the user.

**Open-source surface.**

- `LICENSE`: Apache-2.0 (the user's choice for now; the leader may still
  decide otherwise).
- `README.md` rewritten as the entry point: what it is, the three ways to
  use it (A2A, `ari`, Slack/Teams), Agent Skills first among the extension
  points, agent kinds, a local quickstart, deployment, layout, testing,
  contributing, license. It says plainly that `ari` needs `DEFAULT_REPO_URL`
  even for a question: the agent does not validate `repo`, but the shared
  bridge refuses to send a request without one. Left as is; a repo-less
  question would need the planner to know there is no repository, or a
  code-change plan crashes on `ctx.config["repo"]`.
- `docs/SKILLS.md` starts with "Write your first skill" (`http-status`),
  the exact files of which were extracted from the doc and run as above.
- `configs/oncall/protected_branches.yaml` named a company repository whose
  entry only repeated the defaults; replaced by `example-org/example-repo:
  [release]`, tests moved to it.
- The commit identity (`support@insightfinder.com`) is now settings
  `COMMIT_AUTHOR_NAME` / `COMMIT_AUTHOR_EMAIL`, same defaults. Not
  `GIT_AUTHOR_*`: git reads those itself and they would leak into every
  subprocess.
- `deploy/k8s/` kept (the user asked to), brought in line with the chart:
  one replica each with `Recreate`, PVCs for the task store and both caches,
  real commands and images, `pvcs.yaml`, a README saying it is for scratch
  clusters.

**Jenkins in the docs.** The Jenkins kind lives only on the `jenkins-agent`
branch. `design.md` lost its Jenkins section; the approval gate it was
explained through is now its own §5b, built on oncall's `propose_pr` ->
`publish_pr` and k8s's `propose_change` -> `apply_approved_change`, every
claim checked against the code. `INPUT_REQUIRED_INTEGRATION.md`'s examples
are now oncall's real `pending_action` fields; `DEVELOPER_GUIDE.md` §9 is a
two-line pointer (its sample client did not exist here); `ARCHITECTURE.md`
uses the k8s kind as the worked example. Also corrected on the way: the
executor docstring that called `INPUT_REQUIRED` out of scope, design.md's
"in-memory task store only", "no cache eviction", and the removed
`publish_pr` opencode fallback still described as live.

**Deliberately not changed.** `common/` still names Jenkins capabilities
(`_OPENCODE_CAPABILITIES` in `capabilities_base.py`) and Jenkins in a few
comments. The `jenkins-agent` branch still merges `common/` from `test`, so
removing those names would silently break it on its next merge. CI image
names stay hard-coded to `docker.io/insightfinderinc`; a fork edits the
workflow.

**Open questions found, not fixed.** A task that pauses twice holds two
`pending_action` artifacts; the chat gateway reads the last one, and a
comment in `meta.py` says MCP Service reads the first. Not verified live.

**Verified:** Windows 576 passed (six POSIX-only modules cannot be imported
there); Linux 875 passed, nothing skipped, in the worker image with every extra.

## 2026-10-19 - Traces into the caller's InsightFinder trace project (II-25278)

ARI's own trace showed `agent:ARI On-Call Agent` as a leaf: everything this
agent did (planner call, steps, opencode turns and tools, tokens) was
invisible. Now `common/tracing.py` sends OpenTelemetry spans under that span.

**Where the spans go is the caller's call.** mcp-service resolves a trace
project per organization and model at handshake
(`<company>-MCP-<type>-<ver>-<ver>-LLM`, owned by the org admin who first
saved that model in UIE's MCP model settings). The request's optional `trace`
block carries that identity plus a W3C `traceparent`. The trace server
(OpenTelemetryService-Trace) routes each span by its `x-username`,
`x-trace-project` and `x-licensekey` attributes, so every span sets them and
one process-wide provider is enough; mcp-service's per-identity provider
cache buys nothing here. UIE's multi-agent trace dispatch (AW-1936) does not
split ARI traces: it needs an AW workflow named after the model, and ARI has
none. So joining the caller's trace id is all "the correct organization
project" takes.

**Attribute rules taken from the test trace server's config:**
- No span sets `chat.id`. `overwriteTraceAndSpanIdByUUID` rewrites the span
  id of any span that carries it, which detaches its children.
- No span sets `chat.prompt`/`chat.response`. Those make a span a user
  prompt pair in `-Prompt`, where it would be evaluated. LLM spans use
  traceloop's `gen_ai.*` keys, as mcp-service's `ChatAnthropic.chat` spans do.
- Token keys are mcp-service's `set_span_token_attributes` set, and only on
  per-model-call spans, so nothing is counted twice.

**Durability:** the task span is ended at once (mcp-service's
`_root_traceparent` pattern), and its traceparent replaces the caller's in
`config.trace` before the workflow starts. Every activity re-roots on it, so
an API pod restart mid-run cannot orphan the activity spans.

**opencode:** spans come from its own `--format json` events: a
`step_start`/`step_finish` pair per model turn, with
`tokens {input, output, reasoning, cache{read, write}}`, and one `tool_use`
per finished call, with `state.time`. These shapes were first read from the
1.18.31 source (`packages/opencode/src/cli/cmd/run.ts`, `schema/v1/session.ts`),
then confirmed by the live run below. A newer opencode rewrote the JSON path
(`packages/cli/src/run/noninteractive.ts`) with the same event names.

**Trace server memory:** on test, `traceserver-llm-labs` ran out of heap at
512Mi on 2026-10-19 while processing one trace (now 1Gi). Its LLM spans carry
the full 70-tool catalog each time. Prompts and completions here are
therefore cut to 4000 characters.

**Secrets and customer data:**
- `trace_admin_user_license` is masked by the payload codec, under the same
  name mcp-service's codec uses, and by `ari tasks get`.
- A tool's output is never recorded, only its size.
- Of a tool's arguments, only the ones that name a location are kept;
  content and commands appear as their length.
- The test trace server stores whatever it is sent, since its
  `sensitiveDataFilterEnabled` is false.

**Where the outcome is recorded:** the worker records `a2a-task-result`
inside `execute_step` for `respond`, the step the workflow runs on every
ending. The executor that started the task is not the place: after an API
pod restart, `reconciler.py` collects the result and the executor is gone.
The executor records a result only when the workflow produced none at all,
and that path is guarded, so a tracing error can never stop the task being
marked failed.

**Live on test (2026-10-19 09:37Z).** The images were this branch layered
on the deployed ones, with `TRACE_SERVER_URL` pointing at
`traceserver-llm-labs:4618`. One A2A task went straight to `ari-oncall-api`:
add a CONTRIBUTING.md to `octocat/Hello-World`, with `skip_pr` and
`skip_tests` set. Its `trace` block named bo's organization project
(`insightfinder-MCP-Anthropic-claude-haiku-4-5-claude-haiku-4-5-LLM`, trace
admin bo) and carried no traceparent. The task completed in 31s.

- Jaeger trace `6a7e86fc…` has 23 spans: `a2a-task:oncall` → `plan_task`
  (llm) → `capability:clone_repo` → `capability:generate_change` → two
  `opencode:ari-change` calls (5 and 1 model turns, 7 tools: glob, read,
  grep, write) → `capability:respond` (llm) → `a2a-task-result`.
- Every span carries the routing identity. None carries `chat.id`,
  `chat.prompt`, `chat.response` or `tool.result`.
- Token counts come from opencode's `step_finish` events, with the cache
  reads counted. This was the first real stream through the parser.
- The trace server sent the trace to that project for user bo 60s later. It
  created the project and its `-Prompt` twin, and they show in bo's system
  framework. As expected without a caller's root span, the trace server
  logged "Empty prompt/response pairs".
- Not exercised live: mcp-service's `trace_block`. ARI chat carries no
  repository keys, and an on-call investigation needs a real incident on a
  system with a GitHub agent. Its unit tests cover it.
- Seen on the way: the test trace server runs with `enableTraceLog: true`, so
  its "Trace Payload" log line prints the trace owner's license key in
  plain text.

**k8s kind, live on test the same day (10:01Z)**, after origin/test (with
the k8s kind) was fast-forwarded into this branch. The images were built
from this branch and deployed with `deploy/k8s-agent-e2e/agent.yaml`, on
Temporal namespace `jenkins-ari-agent`, queue `k8s-ari-queue`, with
`TRACE_SERVER_URL` set. `scripts/k8s_agent_live_test.py` now sends a `trace`
block when `TRACE_PROJECT`, `TRACE_USER` and `TRACE_LICENSE_KEY` are set.
- `health`, `health_missing` and `scale` passed. `scale` was a proposal,
  cancelled without approval.
- Three traces of 9 spans each:
  `a2a-task:k8s` → `plan_task`/llm → `capability:find_workload` →
  `check_health` or `propose_change` (llm) → `respond` (llm) →
  `a2a-task-result` (`completed` / `needs_approval`).
- Every span carried bo's routing identity, and all three traces were sent
  to bo's project.
- The fixtures' canary appears nowhere in them.
- Found and fixed: the e2e manifest's worker had no `AGENT_NAME`, so its
  spans said `service.name=ARI On-Call Agent`. The chart sets it on both pods.
- All of it was deleted afterwards: namespaces, ClusterRole/Binding,
  kube-system Role/Binding.

**Review fixes (same day).** Eight findings from a `/code-review`, all fixed,
each covered by a new test:
- The outcome span is now recorded by the worker, covering tasks resumed by
  the reconciler.
- `ari tasks get` masks `trace_admin_user_license`.
- An `https://` trace server is exported over TLS.
- A timed-out opencode call still leaves a failed `opencode:` span.
- `tool.args` keeps only arguments that name a location.
- The executor's error-path span cannot raise.
- Every step span is ended even if parsing fails part-way.
- The LLM client skips all span work when the request is untraced.

These fixes landed after both live runs and were not re-run live. Verified:
913 passed, 1 skipped, with every extra.

**Scope.** This repo is the base implementation, `common/` tracing for
every kind here. Repos that vendor or reuse it, such as `ari-agent-demo`
(the ARI Action Agent on test), sync it themselves.

The caller's side is documented in DEVELOPER_GUIDE §5. mcp-service's branch
`II-25278-sub-agent-tracing` has a `trace_block` helper wired into its
request factories. The charts and test-fluxcd branches
`II-25278-trace-server-url` add `traceServerUrl`; test-fluxcd's change needs
the chart to be published first.

**Chart, 2026-10-20.** Charts PR #98 (`II-25173-k8s-agent-chart`) is
dropped; its two commits were rebased onto `origin/main` (after
`chatGateway`, 0.3.7) on the charts branch `II-25278-trace-server-url`, so
the k8s agent chart ships with this task. The only conflict was the
`Chart.yaml` version; the branch is 0.3.8. `ariK8sAgent.traceServerUrl`
now goes into the k8s agent's Secret too, so both its pods get
`TRACE_SERVER_URL`. test-fluxcd's `ari-oncall` pin is 0.3.8. Verified with
`helm lint` and `helm template` (both kinds render the key).

**Second review, 2026-10-20** (two parallel reviews: this repo's diff, and
the charts branch against `origin/main`). Fixed:
- Agent:
  - `common/redaction.py` now holds the key patterns that were in
    `llm/client.py`, plus GitHub tokens and URL credentials. The LLM
    client, `tracing.mark_failed` and the new `agent.respond_error` all use
    it. Long hex strings (commit SHAs) in span error text are masked too.
  - A `respond` step out of attempts now still records `a2a-task-result`,
    with `agent.respond_error`. Before, the workflow's canned reply left
    the trace without an outcome. The last attempt is read from
    `activity.info().retry_policy`, which the SDK fills from the task.
  - The worker turns SIGTERM/SIGINT into `worker.shutdown()`. Before,
    Python's default SIGTERM ended the process before the `finally` that
    flushes queued spans.
  - A failed tool keeps only the first line of its error.
  - An opencode event without a timestamp keeps its predecessor's time,
    inside the call.
  - `set_token_attributes` cannot raise into the LLM call.
  - Tests for each: 922 passed, 1 skipped.
- Chart:
  - The k8s API pod gets 256Mi/512Mi, like every other API pod. It was
    128Mi/256Mi.
  - The ClusterRole, the ClusterRoleBinding and the kube-system Role are
    named `<namespace>-<fullname>-k8s`. Two same-named releases in
    different namespaces no longer claim the same objects. With this, the
    k8s templates differ from #98's.
  - `existingSecret` documents that it must carry `AGENT_API_KEYS`.
    Without it the API falls back to the public development key.
  - `sharedIngress` with no kind to route now fails rendering instead of
    producing an Ingress with no paths. The k8s path still needs its own
    ingress enabled, on purpose.
  - Dropped again 2026-10-21 (the user's call, to keep the trace PR to
    tracing): charts main merged #98 as it was (`0bce170`, chart 0.3.8), so
    none of the four chart items above shipped. The RBAC objects are still
    `<fullname>-k8s`; `deploy/k8s-agent-e2e/README.md` keeps that name.
- Left as is: a second `a2a-task-result` is possible when `respond`
  finishes but its completion is lost and it retries, or when the API's
  `handle.result()` fails transiently while the worker completes.

Not verified live: the respond-out-of-attempts path and the SIGTERM flush.
The `ariActionAgent` and `ariJenkinsAgent` sections get no `traceServerUrl`:
the first runs `ari-agent-demo`, the second is deprecated.

**Live on test, 2026-10-20 (after the second review).** Images were tagged
`ii-25278-trace`:
- `ari-agent-api` was built from `Dockerfile.api`.
- `ari-k8s-agent-worker` was built from `Dockerfile.k8s`.
- The oncall worker was this branch layered on `2610191001-test`.
  `Dockerfile.oncall`'s apt layers were too slow to rebuild here.

Both kinds were deployed from the local 0.3.8 chart:
- `ari-oncall` (Flux suspended): `helm upgrade --reset-then-reuse-values`,
  revision 62, previously 61 on 0.3.7.
- k8s: a new release `ari-k8s` in `ari-k8s-agent`, with
  `fullnameOverride: ari` and Temporal namespace `jenkins-ari-agent`.
- Both pods of each kind logged `tracing_enabled`.

Results:
- `scripts/k8s_agent_live_test.py --allow-writes` passed 36/36, including
  `rbac` and `pods` against the renamed RBAC, `worker_restart` and
  `resume_after_restart`.
- In Jaeger, the 20 k8s traces sampled all carry the identity. None carries
  a forbidden key or the fixtures' canary.

**Where traces land: the org's trace admin, not the requester.** UIE
(`MCPModelSettingServlet`, `getByOrgModel`) keeps one MCP model setting
per org + model type + version. Its owner is the admin who first saved it,
and handshake hands mcp-service that owner's name and license as the trace
identity. On test, the insightfinder org's haiku model belongs to
`aiuser`:
- The AW system is `eafa2ff885bc0a15ebbb213ef76bd7ee679a7769`, with
  `isAW=true`, shared with the org.
- Sending `bo` as `trace_admin_user`, as the 10-19 runs and this morning's
  runs did, made the trace server create a separate same-named system
  under bo (`b5f10ac9…`, `isAW=false`).
- That bo system's data shows only in UIE log analysis (459 rows that
  day), never in AW Traces.

Further trace server behaviour seen in this run:
- A trace whose root's parent is absent from Jaeger, such as a synthetic
  traceparent with no caller span, is never sent to IF.
  `TraceDataBody` keeps only parentless spans as roots, so the trace has
  no roots and is skipped.
- With mcp-service's real `chat-prompt-response` / `agent:<name>` spans
  in the trace, it is sent.

Final check, playing mcp-service: the script recorded those two spans on
the trace server with aiuser's identity (`chat.username` bo), then called
each agent with the child's traceparent. Both traces were sent with their
prompt pairs to aiuser's `…-LLM` / `…-LLM-Prompt`, and the user saw them
in that system:
- k8s health check: trace `3a6ca452…`, 9 agent spans under the caller's.
- oncall: trace `21009462…`, 31 spans.

**Seen on the way, not this task's: oncall steps hang on an unreaped
opencode child.** In `21009462…`, the second (continued) opencode call of
`generate_change` exited, but the worker never reaped it:
- The child stayed a zombie. Its pidfd was open but not registered in the
  loop's epoll, so asyncio's `PidfdChildWatcher` never fired.
- `_communicate`'s deadline killed it after 1155s, and the retry failed on
  the already-edited sandbox.

The same hang reproduced in a loop of oncall tasks on this branch's image,
traced (hung on task 5) and untraced (task 2). It also reproduced on the
pre-change `2610191001-test` worker, which has no tracing and no SIGTERM
handler (task 2). So it predates II-25278.

The suspected cause is a stale selector key on a reused fd number; no code
path has been found for it. A likely workaround is `ThreadedChildWatcher`.
Left for a separate ticket, at the user's call.

Test was restored after the run:
- `ari-oncall` HelmRelease was resumed and reconciled back to chart 0.3.7
  (revision 63, with Flux's current images and no `TRACE_SERVER_URL`).
- `ari-k8s` was uninstalled, which also removed its ClusterRole/Binding and
  kube-system Role/Binding.
- The `ari-k8s-agent` and `ari-k8s-e2e` namespaces were deleted, and no
  workflows were left running.
- Still to do by hand: delete the `ii-25278-trace` tags on Docker Hub.

Future live runs use `https://github.com/bdulive/Hello-World` (the user's own
fork) instead of `octocat/Hello-World`.

**Merged origin/test 2026-10-21** (fast-forward to `c454175`: Coordinator,
interactive lane, child reaping). The worker now runs one Temporal worker per
lane, so the SIGTERM handler stops all of them before the span flush
(`test_sigterm_stops_the_worker_and_flushes_queued_spans` builds two).
`TRACE_SERVER_URL` sits beside the new lane settings; `opencode_runtime`
imports both `subprocess_watch` and `tracing`. The Coordinator sends no
`trace` block, so its requests stay untraced, as CLI/Slack/Teams were.
`c454175` reaps children asyncio missed, which looks like the fix for the
oncall hang noted above; not verified live. Verified: 956 passed, 3 skipped
(pexpect missing; two need /proc). The local `.venv` had lost its packages
and was reinstalled with `poetry install --all-extras`.

**Chart state 2026-10-21.** Branch `II-25278-trace-server-url` is one commit
on charts main (`fff3f9c`, chart 0.3.9): only `traceServerUrl` ->
`TRACE_SERVER_URL` for `ariOncallAgent` and `ariK8sAgent`. PR #99 was closed
unmerged. The origin/test merge needs nothing more from the chart: the
interactive lane runs in the same worker pod and reads the same Secret, and
the Coordinator ships only in docker-compose. test-fluxcd main pins
`ari-oncall` and `ari-k8s` to 0.3.8; turning tracing on means 0.3.9 plus
`traceServerUrl` in both, once 0.3.9 is published.

**Live on test after the merge, 2026-10-21.** Images `ii-25278-trace` were
built from this branch on `c454175`: api and k8s worker from their
Dockerfiles, and the oncall worker layered on `2610210832-test`. Flux's
`ari-oncall` and `ari-k8s` (both in `insightfinder`, chart 0.3.8) were
suspended and upgraded from the local 0.3.9 chart with `traceServerUrl`:
- `ari-oncall` went to revision 68.
- `ari-k8s` revision 3 failed: helm 4's server-side apply conflicted with
  `helm-controller`'s fields. Revision 4 used `--force-conflicts`.
- All four pods logged `tracing_enabled`. The oncall worker polled both
  `oncall-ari-queue` and `oncall-ari-queue-interactive`.

Three tasks played mcp-service with aiuser's identity (`chat.username` bo):
- oncall, default lane: trace `b01aa371…`, 29 spans, completed.
- oncall, `lane: interactive`: trace `17df70ae…`, 31 spans. It ran on
  `oncall-ari-queue-interactive`. The task failed because a read-only
  prompt left `generate_change` nothing to edit (the agent's own rule);
  the trace shows both attempts with `error`, and `a2a-task-result` shows
  `agent.status=failed`.
- k8s health check of namespace `traceserver`: trace `b622eec3…`, 11
  spans, completed.

Checks:
- In Jaeger, the agent spans hang under `agent:<name>`. Every span carries
  the identity. Only the caller's root carries `chat.prompt`/`chat.response`.
  No span value matches an API-key pattern.
- The trace server sent all three to `…-LLM` and their prompt pairs to
  `…-LLM-Prompt`.
- `GET /api/v1/traceview/id` (systemId `eafa2ff8…`, `customerName=aiuser`)
  returns all three, with the same span counts as Jaeger. The window must
  be wide: UIE shifts times by the login user's and the owner's timezones,
  so a plain UTC window around "now" misses them. `/api/v1/traceview` and
  `/traceview-merged` still returned 0 records.
- The trace-level `totalTokens` is 0. The trace server adds only root
  spans' `total_tokens` to the trace (`TraceDataBody.addSpan`, on purpose:
  see if-ok `modules/opentelemetry-service-trace.md`). The script's root
  carries no tokens. In real use mcp-service stamps its own LLM usage on
  the root (`MCPAgentService.py` `set_span_token_attributes(pr_span, …)`)
  and on `oncall-task-result` (`app/tasks/activities.py`). The agent's
  usage stays on its own `llm:` spans and never reaches the trace total,
  because the A2A result returns no usage and mcp-service adds none. That
  is the caller's and the trace server's design; nothing to change on this
  side (the user's call, 2026-10-21). (The one
  real mcp-service trace left in Jaeger, `6f6697db…`, has no tokens on its
  root either; why was not checked.)

Restored: both HelmReleases were resumed and reconciled back to chart 0.3.8
(`ari-oncall` revision 69, `ari-k8s` revision 5) on Flux's
`2610210832-test` images. Server-side apply left `TRACE_SERVER_URL` in
`ari-k8s-secret`, owned by the `helm` field manager, so it was removed by
hand. No agent pod has the variable now. The `helm` manager entries remain
on `ari-k8s`'s objects. Port-forwards and local images are gone. Still to
do by hand: delete the `ii-25278-trace` tags on Docker Hub.

**After commit `3b3c67d`, 2026-10-21: all span text is redacted.** A
security review flagged that LLM prompts and completions reached spans
unredacted (only error text was). In the live run the interactive-lane
agent read the workspace's `opencode.json`, which holds the LLM key, so a
completion quoting it is possible. `tracing.truncate`, which every
free-text attribute goes through, now runs `redact_secrets` before the
cut, so a key split at the limit still matches; `mark_failed` relies on
it. New test `test_prompt_and_completion_text_is_redacted`; 957 passed,
3 skipped. Not redeployed to test.

Review of what else reaches a span (same day): the `agent.artifact.*.url`
attributes now pass through `truncate` too, and `agent.respond_error` no
longer redacts twice. Every other span value is an id, a name, a number or
already goes through `truncate`; `x-licensekey` is the routing identity the
trace server requires. k8s data is scrubbed earlier by
`k8s_agent/tools/redact.py` (every capability result via `stepkit.finish`;
the LLM prompts carry only whitelisted fields). Left as is, the user's call:
span text gets only common `redact_secrets` (key-shaped tokens, URL
credentials, long hex), not the k8s module's wider rules (`password=x`,
PEM, JWT, AWS/Slack tokens, URL token params), so oncall text such as a
repo file a completion quotes is covered only for key-shaped values.

**Merged and pinned, 2026-10-21.** `3b3c67d` reached `test` as PR #17
(`1f46ecd`); CI built `2610210931/32-test`, which Flux's image automation
already pins. Charts PR #100 published oncallari 0.3.9. test-fluxcd's
`ari-oncall` and `ari-k8s` releases were edited to 0.3.9 with
`traceServerUrl` (left uncommitted for the user to push); rendering the
published 0.3.9 chart with each release's values puts `TRACE_SERVER_URL`
in both Secrets. The all-text redaction above is not in `test` yet.

**Deployed by Flux, 2026-10-21 18:00.** `d55a2db` reached `test` as PR #18
(`226ea9a`, images `2610210948-test`), and the user deployed test-fluxcd:
`ari-oncall` revision 73 and `ari-k8s` revision 8 on chart 0.3.9, all four
pods logging `tracing_enabled`. Re-run as before (aiuser identity): oncall
trace `50800f70…` (25 spans) and k8s trace `536e019b…` (11 spans) both
completed, carry the identity on every span, hold nothing secret-like,
were sent to `…-LLM` and `…-LLM-Prompt`, and `/api/v1/traceview/id`
returns both with the same span counts as Jaeger (about two minutes after
sending).

**`scripts/trace_e2e.py`, 2026-10-21.** The scratchpad script used for the
live runs above, made a repo script: it plays mcp-service (records
`chat-prompt-response` and `agent:<name>` on the trace server), sends one
task with that span's traceparent in the `trace` block, and with
`JAEGER_URL` checks the whole trace (agent spans under the caller's agent
span, identity on every span, no `chat.id`, `chat.prompt`/`chat.response`
on the root only, no credential-shaped value). Verified on test against the
Flux deployment: oncall `b4861ef5…` (24 spans) and k8s `4387248b…` (11
spans), both "no problems", exit 0. The checker was also fed a synthetic
trace with each fault and reported all five. Checking that the trace
reached InsightFinder stays manual (trace server log `Sent trace`, or
`/api/v1/traceview/id` with a window of a day or more either side; UIE
shifts times by the viewer's and the owner's timezones).

## 2026-10-20 - A Coordinator for the open-source edition (II-25116)

Two editions now exist. Paying customers reach the agents through UIE and
MCP Service, whose `CoordinatorAgent` picks the agent. Free users get the
open-source agents with neither, so nothing chose an agent: the CLI and the
chat gateway were wired to exactly one. `src/coordinator/` fills that gap;
`docs/COORDINATOR.md` is the guide.

**Decisions (with the user and the leader).**

- The Coordinator is an A2A server, so clients do not change: they point
  `ARI_AGENT_URL` at it. It reuses the SDK server stack, `FileTaskStore`,
  API-key auth and `chat_gateway.a2a_client.AgentClient`, and imports
  nothing from Temporal or the worker, so it ships in the API image.
- v1 sends one request to one agent (oncall, k8s), sticky per conversation.
  Multi-step orchestration across agents is deferred until v1 is tested.
- Routing uses the request's own `llm` config, like the agents: the
  Coordinator holds no model key. Fallback order on any routing failure:
  the conversation's agent, `default_agent`, the first reachable agent. One
  reachable agent means no model call. Routing never fails a request.
- `forward_config` per agent is a security boundary: clients send an
  oncall-shaped config with the GitHub token, and the k8s agent must not
  receive it.
- Proposals, approvals and declines are relayed by id; the agent checks the
  id. Artifacts are republished under the downstream `artifactId`, which the
  SDK replaces rather than duplicates (`append_artifact_to_task`).
- Coordinator task -> agent task links live in
  `TASK_STORE_ROOT/coordinator-routes.json` (atomic, 0600, 7-day prune), so
  a restart resumes following running tasks and keeps waiting proposals
  approvable.
- Deployment: the chat gateways never run in EKS (EKS is for the UIE
  product); they run on a separate EC2. The Coordinator runs in EKS next to
  the agents and reuses them and Temporal. The `oncallari` chart (0.3.8)
  gains `orchestration: mcp | coordinator`; the `chatGateway` block from
  0.3.7 is removed.

**Found while testing:** a request with a wrong `x-api-key` is refused, but
`common/a2a_server/auth.py` on `main` lets the SDK's error handler turn the
401 into a 500. Not a Coordinator problem; the test accepts either.

**Verified:** 15 Coordinator tests drive the real app through the A2A SDK
with two fake agents (route, token filtering, approve, decline, stickiness,
single agent, no agent, agent error, card, auth, restart while paused,
restart mid-run). Windows 561 passed; Linux 696 passed in the worker image.

**First live run on test (2026-10-20).** Coordinator installed by hand
(`helm install ari-coordinator`, chart 0.3.8 from a local checkout) in front
of test's oncall agent and Bo's k8s agent (`ari-k8s-agent` namespace); the
Slack gateway on the gateway EC2 talks to it through
`test-ari-coordinator.insightfinder.com` (traefik's default certificate is a
`*.insightfinder.com` wildcard, so a new host needs only DNS). Routing was
right every time: a TLS question went to oncall, four Kubernetes questions to
k8s, one of them through stickiness. The TLS answer took 17 minutes, all of
it queueing behind another user's task stuck on the known lost child-exit bug
in the oncall worker (a zombie `opencode` under `api.worker`, one activity at
a time); the Coordinator itself took seconds. Two findings fixed the same day:
a follow-up ("which ones are failing?") reached the k8s agent as a new task
with no memory of the health check, so the Coordinator now prefixes follow-ups
with the last turns and answers; and a thread reply addressed to a colleague
(`@Bo ...`) was sent to the agent, so the Slack gateway now ignores replies
that mention someone else and not the bot.


## 2026-10-21 — three agent bugs found while testing the Coordinator on test and stg

**Lost child exits (zombie `opencode`).** Seen on test four times and on stg
on 2026-10-21: the child had exited and sat as a zombie under `api.worker`,
asyncio never noticed, and the step waited for the full deadline (555 s for a
skill run, ~19 min for `generate_change`) while holding one of the worker's
few activity slots. `common/subprocess_watch.py` now wraps every
`communicate()` and `wait()`: every 5 s (`SUBPROCESS_REAP_CHECK_SECONDS`) it
checks `/proc/<pid>/stat`, and a child seen as a zombie on two checks in a row
is reaped with `waitpid(WNOHANG)` and its exit code handed to asyncio's
transport, so the step finishes as if the notification had arrived. Healthy
children are reaped by asyncio in milliseconds and never reach the check. The
deadline in `_communicate` stays as the last guard. Tested with a real child
whose exit asyncio never sees.

**Chat requests queued behind UIE's repair runs.** With one or two activity
slots, a Slack or Teams "hi" waited behind every `generate_change`/`verify`
that MCP Service had started (stg, 2026-10-20 and 21: five repair runs an
hour, minutes each). The chat gateway and the CLI now send
`options.lane: "interactive"`; the API starts those workflows on
`<TEMPORAL_TASK_QUEUE>-interactive` (or `TEMPORAL_INTERACTIVE_TASK_QUEUE`),
and the worker polls that queue as a second Temporal worker with its own
`INTERACTIVE_MAX_CONCURRENT_ACTIVITIES` (default 1). Setting it to 0 turns
the lane off. MCP Service sends no lane, so its runs stay on the main queue.
One more concurrent activity per worker pod is the memory cost.

**`verify` read its verdict with a substring.** `"RESULT: PASS" in text`
passed a run whose answer quoted the instruction before reporting a failure,
failed `RESULT:PASS` and `**RESULT: PASS**`, and turned an answer with no
verdict at all into a failure. It now takes the last `RESULT: PASS|FAIL`
(spacing, case and bold tolerated) and reports `inconclusive` when there is
none, which the workflow and `propose_pr` already handle.
## A planned `execute_action` was a step that could only refuse

The confirm capability is reachable only through `plan_task`'s
`confirmed_action` bypass, which carries the approved proposal's own
parameters verbatim. The planner prompt says never to schedule it in a planned
run, and on 2026-10-18 the model did it anyway, twice, on prod:

```
d2ccb37e-5b8c-4c05-a0ee-f313d0f7d5f7
84896fd0-32af-4287-befe-233a211a9aa4
  execute_action: no confirmed pending_action in this request's params
  (missing ['instance_name'])
```

Both reported "the execution step is missing the required instance name
parameter" and asked the operator to retry. Nothing was executed -- the
capability's own gate held -- but the action never ran either, and the run
before them (`f5b161cb`) was the II-25200 shape: a plan holding only
`resolve_target`, with `respond` claiming an approval was pending. The three
sit in that order, so the invented `execute_action` is most likely the model
improvising a confirmation for a proposal that never existed.

II-25200 does not cover this. `_ensure_propose_action_by_default` only
*appends* `propose_action`; a plan of `[resolve_target, execute_action]` keeps
the doomed step ahead of it and still fails.

`plan_task` now drops the confirm capability from any planner-produced plan
(`_without_confirm_capability`), so the prompt's rule is enforced in code
rather than requested of a model. The bypass branch is untouched and keeps
scheduling it with `confirmed: True`.

Frequency, from prod Temporal: a healthy cycle appears as **two** workflow
executions (propose, then confirm). Over seven days there were ~13 healthy
cycles and 3 single-execution anomalies, all three on 2026-10-18; the runs
17 hours and 2 hours before the check were healthy. Intermittent, not
systematic.

**Verified:** `tests/test_activities.py` 17 passed, and 293 passed across the
suite minus the four modules that import `fcntl` and cannot be collected on
Windows. Two new cases: a planned `publish_pr` is dropped from the step list,
and the `confirmed_action` bypass still returns it with `confirmed: True`.

## 2026-10-23 - The Jenkins kind ported onto main, as an ordinary agent kind (II-24873)

The Jenkins kind had lived only on the `jenkins-agent` branch since the
on-call-only split. The 2026-10-19 open-source entry recorded that
arrangement and the reason `common/` still names Jenkins capabilities: so
that branch keeps merging `common/` from `test`. Two things about that
turned out not to hold.

**The branch never merged, and could not.** Its history is
`41f496b` "Bring the on-call agent up to date on main, excluding the
Jenkins agent" then `ca51c3c` "Add the Jenkins agent back on top of the
on-call-only split" - the engine was rebuilt twice, not merged forward.
Measured before starting: merging `test` into `jenkins-agent` today
reports 48 conflicts, 17 of them in `src/common/`, because both lines
created the same engine files independently from `120cd1f` and git sees
them as add/add. Porting the kind onto `main` instead conflicts in two
files, both documentation.

**The exclusion was about unfinished code, not about open source.** The
Jenkins kind is an agent kind like oncall and k8s and needs no separate
treatment; it was kept out while it was incomplete. It is complete now,
and verified against a real Jenkins (2026-09-30 and 2026-10-08 entries on
that branch): read, diagnose, `trigger_build` and `stop_build` both behind
the gate, root-level and folder-nested jobs, and a free-text "yes"
executing nothing.

**Shaped after the k8s kind (II-25173, PR #14), not after the old branch.**
That PR is the current repository's own worked example of adding a kind,
and it supersedes two items the port was going to carry:

- `AgentMeta.planner_skills` did not exist when the Jenkins kind was
  written. `planner.py` offered `available_skills` to every kind, so a
  kind with no `run_skill` capability could be handed a skill list and plan
  a step it does not have. k8s added the field; Jenkins now sets
  `planner_skills=False` the same way. The alternative the port had
  planned - `SKILLS_ENABLED=false` in `Dockerfile.jenkins` plus
  `"skill": "deny"` in the opencode agent definitions - is dropped: as
  PR #14's own note puts it, the guarantee should not hang on the image
  remembering an environment variable.
- `workflow.py`'s `_may_have_run` and `respond.py`'s `interrupted` fact,
  both from that PR, already cover the risk flagged for this port: a
  confirmed mutating step cut off by a lost worker or a timeout must be
  reported as unknown rather than as "nothing was executed". A timed-out
  `trigger_build` is exactly that case.

**Shared files touched, all of it the k8s shape:** `_AGENT_PACKAGES` gains
`"jenkins"`, `AgentMeta` gains `planner_skills`, `planner.py` honours it,
`pyproject.toml`'s wheel packages gain `src/jenkins_agent` (missing it
builds a green image whose container fails at import, and `conftest.py`
puts `src/` on `sys.path` so the suite passes anyway), the CI matrix gains
`Dockerfile.jenkins`, and `Dockerfile.jenkins` gains `tini` as pid 1 to
match `Dockerfile.oncall` - the Jenkins worker shells out through the same
`run_opencode` and orphans the same children. No Jenkins dependency group
is needed; the kind imports nothing outside the existing set.

**Comments.** The explanatory comment blocks added to the Jenkins sources
in September and October were removed on the way in, per the repository's
no-comments rule; the reasoning they carried is in this file, on the
`jenkins-agent` branch's own entries. One exception is recorded here
because it is a correction rather than a deletion:
`execute_action.py`'s module docstring described `stop_build` as confirmed
conversationally through planner history. That path was removed on
2026-09-30 after it was shown to be unreachable, so the sentence was
false; it now states the gate as it is, in one sentence.

**Verified:** 681 passed, 9 skipped, run inside the deployed
`ari-oncall-agent-worker` image (the local Windows checkout cannot collect
the 17 modules that import `a2a` or `fcntl`). Two of the new tests are
k8s's own guards reused: that `jenkins` resolves to its own metadata and
that its fallback steps name capabilities it really has, and that a kind
without `run_skill` is offered no skills even when skills are installed.

**Not done in this step:** `README.md`, `docs/ARCHITECTURE.md`,
`docs/DEVELOPER_GUIDE.md` and `docs/design.md` still describe a repository
with no Jenkins kind - the 2026-10-19 cleanup removed it from all four.
PR #14 updated the same four when it added k8s. Also untouched: the
`oncallari` chart, which needs a Jenkins API and worker release, and whose
hardcoded `command:` defeats the new ENTRYPOINT exactly as it does for
oncall.

## 2026-10-23 - The Jenkins docs reversed the 2026-10-19 deprecation

The port above landed on `test` by cherry-pick, where five statements in
four docs said the Jenkins kind was deprecated and lived only on the
`jenkins-agent` branch: `README.md`'s kind table footnote,
`docs/ARCHITECTURE.md`'s intro and repo map, `docs/DEVELOPER_GUIDE.md`
§9, and `docs/design.md` §0. All five are now written as a third ordinary
kind alongside `oncall` and `k8s`. The deprecation was never about the
design - it recorded that the code was unfinished and released from its
own branch, which stopped being true once it was verified against a real
Jenkins.

`docs/design.md` differs between branches, so the port's own doc commit
could not be cherry-picked: on `main` and `staging` §5b is still the
Jenkins-specific gate and §5c the on-call one, while `test` has already
generalised §5b into one kind-agnostic gate section. On `test` the
Jenkins MCP wiring is therefore a new §5c, and §5b gains a
`jenkins | propose_action | execute_action` row rather than a section of
its own.

Two claims carried over from the old Jenkins §5b were false by the time
they reached `test` and were rewritten rather than copied: that the read
agent denies tools by a `jenkins_*` wildcard (it denies the four
destructive tools by exact name - the wildcard matched the read tools too
and left the agent unable to call anything, 2026-10-14), and that the
confirm gate had never been exercised live (it has: a build triggered to
SUCCESS, a running build aborted, and the same against a job in a nested
folder, each only after a structured `confirm_pending_action`).

`docs/INPUT_REQUIRED_INTEGRATION.md` said neither confirm capability
checks a proposal's age. `execute_action` does, at 30 minutes
(`_MAX_PROPOSAL_AGE_SECONDS`), which is shorter than the 10800s approval
window UIE now uses; the doc now states the exception, and the mismatch
is still open.
## 2026-10-28 - Public ingress for the k8s agent on test

`test-fluxcd/apps/insightfinder/ari-k8s/release.yaml` now sets
`ariK8sAgent.api.ingress` to enabled with host
`test-ari-k8s-agent.insightfinder.com` and TLS on (no secretName, Traefik's
default certificate), the same shape as ari-oncall's
`test-ari-oncall-agent.insightfinder.com`. Asked for so the k8s agent is
reachable like the other agents. This reverses the earlier "in-cluster only,
use port-forward" choice: the worker still holds cluster-wide patch rights, so
the public API is guarded only by `agentApiKeys` (the test key committed in
the release) plus propose -> confirm -> apply.

**Verified:** pinned chart 0.3.9 (charts `f564832`) rendered with the new
values gives Ingress `ari-k8s-api-ingress` -> Service `ari-k8s-api:80`.
There is no wildcard DNS: each host needs its own Cloudflare record.

**Live**, 2026-10-28, after test-fluxcd `410a4d9`: HelmRelease `ari-k8s` Ready
(release v12, chart 0.3.9), Ingress on the Traefik ELB with ports 80/443.
Requests to the ELB IP with the host pinned (`curl --resolve`): agent card
200, trusted Let's Encrypt `insightfinder.com` certificate (Traefik default),
JSON-RPC without a key 401, with the key 200.
DNS: the user added a DNS-only CNAME `test-ari-k8s-agent` -> the Traefik ELB
in Cloudflare. Cloudflare and Google DNS-over-HTTPS return it, and an HTTPS
request to the IP that DoH returned gives agent card 200. Plain `dig`, even
`@simon.ns.cloudflare.com`, returned nothing from the developer's network:
port-53 queries there are intercepted and answered by a local resolver that
had cached the earlier NXDOMAIN (the zone's negative TTL is 1800s). Use DoH,
not `dig`, to check a new record from that network.
Through the URL (DoH-resolved, 10:40 CST): agent card 200, no key 401, with
key 200, plain HTTP 200 (no redirect to HTTPS), and a real `message:send`
read-only health check of namespace `insightfinder` COMPLETED in 19s with a
namespace-scoped `health_report`.
**Not verified:** `agentPublicUrl` still advertises the in-cluster Service.

## 2026-10-29 - The k8s kind ported onto main and staging (II-25173)

The k8s kind was built on `test`, and `test` carries work that `main` and
`staging` do not (II-25278 tracing, test-only doc history), so the feature
branch could not be opened against them as is. Branches
`II-25173-k8s-agent-main` (from `origin/main`) and
`II-25173-k8s-agent-staging` (from `origin/staging`) instead cherry-pick
(`-x`) only the k8s commits: `81948c5`, `1f0071a`, `878ec38`, `b8dca6e`,
`991405f`, `8477fb5`, `39d7988`. The entries above are those commits'
MEMORY history, copied from `test`.

What was resolved by hand:
- The k8s kind sits beside the Jenkins kind, not in place of it. On `test`
  the k8s commits were written while the Jenkins kind was deprecated, and
  their doc hunks said so; on `main` the Jenkins kind is live (2026-10-23),
  so `README.md`, `docs/ARCHITECTURE.md`, `docs/design.md` and
  `docs/DEVELOPER_GUIDE.md` keep main's Jenkins text and add the k8s kind.
- `AgentMeta.planner_skills` already existed on `main` (the Jenkins port
  added it); the k8s commit's copy of the field is dropped, its comment kept.
- `tests/test_skills_wiring.py`: main's Jenkins case and the k8s case of
  "a kind without run_skill is not offered skills" are one parametrized test.
- No tracing: `src/k8s_agent/schemas.py` has no `trace` field, the live
  script sends no `trace` block, and `deploy/k8s-agent-e2e/agent.yaml` has no
  `AGENT_NAME` line for span names. Those arrive with II-25278.

What the k8s commits change in `src/common/` (every kind, oncall and
jenkins included; see the 2026-10-16 entry above): a wrong or missing
`x-api-key` is a 401 on REST too (`ApiKeyMiddleware`), LLM provider errors
no longer carry key fragments (`LLMProviderError`), a confirmed step that
Temporal stopped waiting on is recorded as `interrupted` and reported as
unknown, and `"k8s"` is registered in `_AGENT_PACKAGES`.

**Verified:** full `pytest` on each branch: 942 passed, 3 skipped, 2
failed; `origin/main` alone gives the same 2 failures
(`test_a2a_agent_card::test_agent_card_has_the_code_analysis_fix_skill`,
`test_a2a_executor::test_publish_result_completed_with_pr_and_root_cause`),
which pass when their two files run on their own (test isolation, not this
change). The k8s code is unchanged from what ran live on `test` apart from
the tracing lines above.
**Not verified:** no live run from these branches, and nothing deployed to
stg (stg is read-only from here). `poetry.lock` was already out of date with
`pyproject.toml` on `main` (`poetry check --lock` fails there too); the
images install with pip and do not read it, and it is left as is.

## 2026-11-04 — Fields an agent kind must never show its own model

The action agent's approval emails and Action Reports carried the action
server's internal address, e.g. `172.31.63.118/run`. Nothing templated it
in: the model wrote it, because `propose_action` interpolated the whole
`pending_action` into its prompt and `respond` dumped every step result to
JSON, and both of those carry `action_server_url`. An internal IP and port
were reaching customer-facing mail, and the approver has no use for them.

`AgentMeta.prompt_redacted_fields` names the keys this agent kind's own
prompts must not carry, and `common/redact.py`'s `without_fields` strips
them at any depth. `respond` applies it to the step results before the
JSON dump; the action agent applies it to the dict `propose_action` hands
`llm_complete`. Empty for every other kind, so nothing changes for them.

Only the prompts are redacted. The `pending_action` and `action_result`
artifacts still carry the URL: they go to MCP Service, not to a reader,
and the field is the one piece of the proposal that says where the call
would land. Nothing consumes it even there -- `execute_action` re-reads
the server block from `ctx.config["action"]` rather than trusting what the
proposal carried -- so it is informational on both sides of the line.

Checked at the time that these were the only two leaks: the planner's
prompt takes only prompt/history/options, and `resolve_target`'s catalogue
is id/name/description.

---

## 2026-11-10 - The pull request description links back to its incident (II-25597)

A pull request this agent opened said nothing about which InsightFinder
incident caused it. MCP Service now sends the incident's link in the
request's data part, under a top-level `incident` object beside `repo`,
`llm` and `options` (II-25558):

```
"incident": {"link": "https://<insightfinder-host>/ui/global/systemrootcause?..."}
```

`plan_pr` appends one footer line after the existing description, separated
by a blank line, and changes nothing else:

```
**InsightFinder incident:** [View incident and ARI report](<link>)
```

**Where it is added, and why there.** `plan_pr` is the one place that
decides the pull request, and its `body` rides through the approval inside
the `pending_action` artifact, so the footer is part of what a person
approves and `publish_pr` opens it without recomputing anything. No change
in `common/`: `_extract_config` hands the data part over as a plain dict,
so `ctx.config["incident"]` was already reachable.

**The commit message does not get the footer.** `plan_pr` now returns
`commit_body` (the description as before) next to `body`, and `propose_pr`
commits with `commit_body`. The ticket asks for the pull request
description only, and a commit message is permanent in the target
repository's history.

**`incident` is optional.** Chat requests and older MCP Service versions
do not send it; the description is then byte-for-byte what it was. The
same holds when the value is unusable: not an object, `link` missing or not
a string, a scheme other than http/https, or a link containing `<`, `>` or
a line break. The link is written in Markdown's angle-bracket form so
parentheses in the query string cannot end it early, and those characters
are the ones that could break out of that form.

**Verified:** full suite inside the deployed worker image
(`ari-oncall-agent-worker:2611101100-test`): 722 passed, 12 skipped. 12 new
cases in `tests/test_propose_pr.py`: footer present, commit message
unchanged, nine unusable shapes leave the body alone, the approved body
reaches `github_create_pr`.

**Verified live on test (2026-11-10)** against the deployed agent, through
`svc/ari-oncall-api`, with `incident.link` in the request's data part and
`insightfinder/OnCall-ARI-InfraCore-testing` as the repository. The proposal
paused with the footer already in `body`, and the approval opened
insightfinder/OnCall-ARI-InfraCore-testing#37 five seconds later. Its
description ends with the footer, GitHub renders the link with its full
query string (the test link carried parentheses on purpose), and the commit
message on the branch has the title and summary only.

## 2026-11-20 - A remote MCP gateway: the agents from Claude, Cursor and other AI apps (II-25648)

The leader asked for the ARI agents inside Cursor and Claude Code, next to
Slack, Teams and the CLI, and for an "ARI-SRE" that does work there, not a
data lookup (that is what `insightfinder-mcp-server` is, and it is sold with
UIE). `src/mcp_gateway/` is a remote MCP server (streamable HTTP, `mcp` SDK
2.3) in front of the Coordinator; `docs/MCP_GATEWAY.md` is the guide.

**Why remote, not a plugin with a local process.** A local stdio server or
a skill that shells out to `ari` works only in apps that run commands on the
person's machine (Cursor, Claude Code), needs Python and the CLI installed,
and puts the LLM key and the GitHub token on every laptop. A remote server
is one URL in any MCP app, including the Claude desktop app's ordinary chat
and claude.ai, which cannot run local commands. The keys stay where the
Slack and Teams gateways already keep them. Cursor and Claude Code plugins
can still be added later as thin wrappers that point at the same URL.

**It is a client, like the chat gateways.** It reuses `Bridge`,
`AgentClient`, `GatewaySettings`, `SessionStore` and the renderers; the
Bridge's wait budget is set to `MCP_TOOL_WAIT_SECONDS` (25) so a tool call
returns "working" instead of blocking past what apps tolerate (Cursor is
reported to give up near 60 s), and `ari_status` follows again. Nothing in
`chat_gateway/`, the Coordinator or the agents changed. It ships in the
`ari-chat-gateway` image (`python -m mcp_gateway`), +17 MB.

**Sign-in.** The gateway is its own OAuth 2.1 authorization server (DCR,
PKCE, RFC 8707 resource binding, RFC 9728 metadata, revocation) and uses a
GitHub OAuth App only to learn the login. Decisions:

- Our own authorization server rather than pointing apps at an IdP: apps
  register dynamically and send redirect URIs such as `cursor://...` and
  `http://localhost:8787/callback`, which GitHub, Entra and Cloudflare do not
  accept for dynamic clients (several Cursor and Claude forum reports).
- A consent page of our own before GitHub, naming the app and its return
  address. GitHub remembers consent for our OAuth App, so without it a
  dynamically registered look-alike client would get a code silently from a
  person's existing GitHub session (the "confused deputy" case in the MCP
  security guidance). The page cannot be framed, and both the form post
  and the GitHub callback must come from the browser that loaded it
  (single-use cookie).
- Allow-list required (`MCP_ALLOWED_USERS` and/or `MCP_ALLOWED_GITHUB_ORGS`);
  the gateway refuses to start without one. The GitHub token is used once
  and dropped. Users removed from `MCP_ALLOWED_USERS` lose access at the
  next request after a restart; for org-based access `python -m mcp_gateway
  revoke <login>` deletes their tokens, because membership cannot be
  re-checked without the person.
- `MCP_STATE_FILE` keeps clients and SHA-256 hashes of tokens (0600,
  atomic); a test asserts no token, client secret, LLM key or PAT is in it.

**Approvals.** Identity is the token's subject (GitHub login), never a tool
argument. `ari_approve` needs the `proposal_id` that was shown; `ari_ask`
refuses "yes"/"approve" while a proposal waits, so the Bridge's typed-yes
shortcut cannot be used to bypass `ari_approve`; when the app supports
elicitation the person confirms in a dialog the model does not control;
`MCP_APPROVAL_REQUIRES_ELICITATION=true` refuses approvals from apps that
cannot ask. Conversation ids are random 128-bit; other users are refused
even with the id unless they are in `MCP_APPROVERS`.

**Verified:** Windows 703 passed (the 7 known POSIX-only modules not
collected); Linux 1058 passed in `ari-oncall-agent-worker:2611101100-test`
with the extras installed. 36 new cases: service logic with the Bridge fake,
and the real Starlette app over HTTP (metadata, 401 without token, DCR +
PKCE + consent + callback + token, tool calls, code reuse, refresh rotation,
restart, revoke, allow-list removal, deny, cookie binding, callback without
consent, refused user, wrong resource).

**Live on the gateway EC2 (2026-11-20)**, image `ari-chat-gateway:ii25648`
built there, in a throwaway container with `test/agent.env`, the real MCP
SDK client (`OAuthClientProvider`) and a stub in place of GitHub: discovery,
registration, consent, token, protocol 2025-11-25; `ari_whoami` read the
Coordinator card; a question answered in 6.9 s; a change request returned
"working" at 26 s and `ari_status` brought the proposal (branch pushed to
OnCall-ARI-InfraCore-testing); a typed "yes" and a wrong `proposal_id` were
refused; the elicitation dialog arrived with repository, branch, files and
diff link, was declined, and the proposal stayed waiting; `ari_decline`
cancelled it. No pull request was opened. Not yet tried: a real GitHub
OAuth App and the Claude, Cursor and Claude Code apps, which need a public
hostname.

### 2026-11-22 - Approvals from real apps: input_required, a browser page, and a live PR (II-25648)

**Real clients, first run (2026-11-20).** With the gateway public at
`test-ari-mcp.insightfinder.com` (container `mcp-test` on the chat gateway
EC2, Caddy, a GitHub OAuth App) Claude Code signed in through DCR + the
consent page + GitHub, `ari_whoami` and a question worked, and a change
request reached a proposal. Approving failed four times, for two reasons
found in the gateway log:

- Claude Code in the Claude desktop app speaks protocol **2026-07-28**,
  where a server cannot send `elicitation/create` in the middle of a tool
  call (`NoBackChannelError: this transport context has no back-channel`).
  The question has to travel as an `InputRequiredResult` (form
  `ElicitRequest` + `request_state`), and the app retries the call with
  `input_responses`. The harness had passed because the SDK client
  negotiated 2025-11-25. `confirmation()` now uses `input_required` on
  2026-07-28 connections and on `NoBackChannelError`, and `ctx.elicit` on
  older ones. The SDK seals `request_state` with a process key and binds it
  to the token's principal: another user replaying an answer gets
  `400 Invalid or expired requestState` before the tool runs.
- After that fix the same app **declined the question 0.64 s after it was
  asked, showing nothing** (`approval confirmation answered by
  input_required: decline (action=decline, after 0.64s)`). It advertises
  elicitation but does not render it. No approval went through on any of
  these attempts.

**Browser approval page (`approval.py`).** `MCP_APPROVAL_CONFIRMATION`:
`dialog` (default: the gateway's dialog where the app shows it, otherwise
the page), `browser` (always the page), `app` (the app's own tool prompt
only). When the dialog is unavailable or declined, `ari_approve` returns a
single-use link (15 min). Opening it starts a GitHub sign-in through the
same OAuth App and callback URL (state prefix `approve.` routes it), bound
to the browser by a cookie; the page re-runs `prepare_approval` as the
signed-in login, so a forwarded link lets a listed approver approve as
themselves and refuses anyone else; the form carries a per-page CSRF token;
`X-Frame-Options: DENY`. The model can receive the link but cannot complete
a GitHub sign-in in the person's browser. A 503 from the Coordinator is now
reported as "temporarily unavailable, try again", not as a refusal.

**Verified live (2026-11-22)** from this repo's own Claude Code session
against test: proposal `c324e991` on OnCall-ARI-InfraCore-testing, dialog
auto-declined in 0.48 s, link created, opened by a person, GitHub sign-in,
Approve at 10:57:04 UTC → insightfinder/OnCall-ARI-InfraCore-testing#47
(`docs/mcp-browser-approval-check.md` → `dev`). The PR's author is the
owner of the PAT in `test/agent.env`, a person, not a bot. 57 gateway tests
(Windows). Not tried yet: Cursor, and Claude desktop chat, whose custom
connectors on a Team plan only an organisation owner can add.

**Test cluster during these runs:** three `mng-spot` nodes stopped posting
kubelet status within ~75 minutes on 2026-11-20 while their instances kept
running; the single-replica ARI APIs with EBS PVCs stayed in
ContainerCreating until the instances were terminated and the attach-detach
controller's 6-minute timeout passed (~12 minutes each time). Root cause
not established.

## 2026-11-23 — Jenkins agent behind the gateways; test Coordinator under Flux

**Gateway side.** `GatewaySettings` gained `JENKINS_URL`, `JENKINS_USER`,
`JENKINS_TOKEN`, `JENKINS_AUTH_TYPE` (`api_token` default, `basic`,
`bearer`) and `JENKINS_VERIFY_TLS`. With `JENKINS_URL` set, `Bridge.build_config`
adds the `jenkins` block the Jenkins agent reads (`base_url`, `auth`,
`verify_tls`); unset, requests are unchanged. The token is a secret field
(masked, stripped). The MCP gateway refuses to start on an incomplete block.
The Coordinator forwards it only to agents whose `forward_config` lists
`jenkins`.

**Test deployment, and where each piece is declared.**
- Jenkins agent: HelmRelease `ari-jenkins` in test-fluxcd
  `apps/insightfinder/ari-jenkins/` (chart 0.3.13, `fullnameOverride: ari`
  → `ari-jenkins-api` / `ari-jenkins-worker`, Temporal `jenkins-ari-agent` /
  `jenkins-ari-queue`, no ingress).
- Coordinator: was a hand-installed Helm release from a local chart copy
  (revisions 1–6). Now HelmRelease `ari-coordinator` in test-fluxcd
  `apps/insightfinder/ari-coordinator/`, chart 0.3.13, whose coordinator
  templates are byte-identical to that copy; the render with the Flux
  values equals the live manifest except the `helm.sh/chart` label. Agents:
  oncall, k8s, jenkins (`forwardConfig: [jenkins, llm, options]`). Edit it
  there, never with `helm upgrade` by hand: the old published 0.3.8 has no
  coordinator templates and an upgrade with it deleted every object once.
- Jenkins network: the test VPC has no NAT, so a pod reaches
  jenkins.insightfinder.com:8080 from its node's public IP. Security group
  `sg-01a97ff62f0dec233` (us-east-1) allows tcp/8080 per node IP; rules
  added 2026-11-23 for the 8 nodes not yet listed: sgr-0102ff0ece4de15e8,
  sgr-070c7a83e33de4d9f, sgr-00bec66af15ecb660, sgr-0c1cd5a4d995aa650,
  sgr-0166f6bbacc72c2f5, sgr-0068dc01dff38f595, sgr-00d59c69a07fe5c25,
  sgr-03b9e66b3b112c33a (50.18.237.155 was already allowed). These go stale
  whenever spot nodes are replaced; the lasting fix is a fixed egress IP.
  Not declared in any repository.
- MCP gateway: `mcp-test` in compose on the chat gateway EC2, with
  `JENKINS_URL`, `JENKINS_USER`, `JENKINS_TOKEN` in `test/mcp.env`. That host
  is configured by hand, like the Slack and Teams gateways on it; the
  variables are listed in `.env.example.mcp-gateway`. It runs a locally
  built `ari-chat-gateway:ii25648` until this branch reaches `test` and CI
  publishes a `-test` tag.

**Jenkins times are converted by code (2026-11-23).** Asked for the last
builds of ARI-Agent-Test-Pipeline through the MCP gateway, the agent
reported build #9 as started 2024-12-05 15:00:28; Jenkins said
`timestamp 1791454828356`, i.e. 2026-10-08 10:20:28 UTC. The Jenkins MCP
plugin returns epoch milliseconds and the model in opencode converted them
itself, wrongly (only the seconds matched). `jenkins_agent/timefmt.py`:
`resolve_target`, `inspect` and `diagnose` append a rule telling the model
to write `[ts:<ms>]` / `[dur:<ms>]` verbatim, and `humanize` turns those into
`YYYY-MM-DD HH:MM:SS UTC` / `8m 4s` before any later step sees the text; a
bare 13-digit number in the 2001–2100 range also gets its date alongside.
Probed with claude-haiku-4-5 on a getBuild payload: 3 of 3 answers used the
markers.

**Claude Code plugin (2026-11-23).** The repository root is a plugin
marketplace (`.claude-plugin/marketplace.json`, name `ari-agent`) with one
plugin, `plugins/ari`: a remote MCP server whose URL comes from the
`server_url` user option (`${user_config.server_url}`), so every company
points it at its own gateway. Install with
`claude plugin marketplace add insightfinder/ari-action-agent` and
`claude plugin install ari@ari-agent`. The icon is the UIE ARI icon (the
1024 px PNG embedded in `ari.svg`, cropped the way UIE shows it); the plugin
directory takes the icon only from the first submission.
`claude plugin validate --strict --profile directory plugins/ari` passes.
Claude Code drops a plugin MCP server whose URL equals a manually added one
("Suppressing plugin MCP server ... duplicates manually-configured"), so
remove a hand-added entry for the same gateway before testing the plugin.
The Claude desktop app lists the plugin server as "Connects in sessions" but
gives no way to sign in to it; signing in from the CLI (`/mcp` ->
`plugin:ari:ari` -> Authenticate) works, the desktop app shares that token,
and a session started afterwards calls `ari_whoami` (verified 2026-11-24).

**Cursor plugin (2026-11-24).** `.cursor-plugin/marketplace.json` makes the
repository a Cursor marketplace too; the plugin is `plugins/ari-cursor`
(manifest `.cursor-plugin/plugin.json`, name `ari`, server `ari-gateway` in
`mcp.json`). Verified on Cursor 3.31 (Windows, Hobby account):
- Plain `~/.cursor/mcp.json` with the gateway URL: Cursor registers itself
  by DCR (redirect `http://localhost:8787/callback`), GitHub sign-in,
  `ari_whoami`, a proposal and the approval all work. Cursor shows the
  gateway's elicitation form in the chat, so approvals need no browser link
  (OnCall-ARI-InfraCore-testing #51).
- Plugin `variables` cannot be filled by a person: the values are set by a
  team admin in the Cursor dashboard. A required variable with no value
  makes Cursor drop the MCP server silently. The URL therefore comes from
  `${env:ARI_SERVER_URL}`, which Cursor resolves in a plugin's `url`; Cursor
  must be restarted after the variable is set.
- Cursor imports installed Claude Code plugins (`claude=true` in the
  "Cursor Plugins" log). It reads `.mcp.json` in preference to `mcp.json`
  and does not resolve `${user_config.*}`, so the Cursor plugin lives in its
  own directory. Server ids are `plugin-<plugin>-<server>`; with the same
  plugin and server names the two plugins collapse into one failing
  `plugin-ari-ari`, hence the server name `ari-gateway`.
- Like Claude Code, Cursor hides a plugin server whose URL equals a
  hand-added one.
- Logs: `%APPDATA%\Cursor\logs\<session>\mcp-server-<id>.log`; tool lists
  appear under `~/.cursor/projects/*/mcps/<id>/tools`.
- Jenkins agent: "list the Jenkins jobs" was routed to the jenkins agent,
  which answered that it had no Jenkins access without calling a tool; its
  capabilities all start from a named job (inferred, agent logs not read).

**Plugin rename (2026-11-25).** The PM chose the display name "ARI AI Agent".
Plugin names must be kebab-case (`claude plugin validate`: "Plugin name
cannot contain spaces"), so both plugins and both marketplaces are
`ari-ai-agent`, with `"displayName": "ARI AI Agent"` in each manifest;
directories `plugins/ari-ai-agent` and `plugins/ari-ai-agent-cursor`. Claude
Code install: `claude plugin install ari-ai-agent@ari-ai-agent`; its server
is `plugin:ari-ai-agent:ari`. A Cursor started from a shell that predates
`setx ARI_SERVER_URL` logs "Connection failed: Invalid URL" for
`ari-gateway`; starting it from the Start menu picks the variable up.
Cursor's Plugins list ignores `displayName` for a plugin under
`~/.cursor/plugins/local/` and title-cases the name ("Ari Ai Agent"; a probe
value was not shown either), while it shows the `displayName` of an imported
Claude Code plugin. Its loader reads `displayName` from the manifest and from
the marketplace entry, so the Cursor marketplace entry carries it too; the
name a marketplace install shows is unverified until the listing exists.

---

## 2026-11-20 - k8s kind, phase 0 of full Kubernetes coverage: catalog, generic client, action registry (II-25740)

Why: on stg (2026-11-19 screenshots) "list all pods with cpu and memory limit, usage for insightfinder" got
only the unhealthy pods, and "in table format" got "the agents don't provide a table". The cause is the k8s
kind, not MCP Service's model: `check_health` is an exception report (findings only, `container_resources`
only for flagged workloads, usage read but used only for the >= 90% rule), and there is no listing
capability at all. The user asked for the agent to cover Kubernetes work broadly rather than patch this one
case, designed once so nothing is redone later.

Decisions (with the user, 2026-11-20):
- Feature branch from `origin/main`, merged into `test` and `staging` (repo convention; see why in
  CLAUDE.local.md). Branch `II-25740-Expand-k8s-agent-capabilities`.
- Only this repository changes. What charts / MCP Service / UIE must do is recorded in the new
  `docs/K8S_AGENT_INTERFACE.md`, which also records every interface change from now on.
- Boundaries kept from II-25173: no Secrets, no exec/attach/port-forward, no arbitrary apply/delete, no
  RBAC edits, ConfigMaps keys only, any CRD read-only through a scalar-only view, every write proposed ->
  approved -> applied once -> verified.
- Write actions to add later: restart, rollback, set image, pause/resume rollout, delete a controller-owned
  pod, suspend/resume/trigger CronJob, cordon/uncordon/drain node, StatefulSet scale, and `batch` (one
  approval for one change on several targets; one approval per request is a MCP Service constraint, see
  2026-10-13).
- Phase 0 only for now; the user paused the rest (reads, writes, live run on test) until next week.

What phase 0 changed (behaviour of the three existing actions unchanged):
- `tools/catalog.py` (new): every kind the agent can address, with REST path, whitelisted view and table
  row; `Container` pseudo-kind (one row per container, for usage-vs-limit tables). Secrets absent by design.
  Path segments are validated (DNS-1123) and only declared subresources (`scale`, `eviction`, `log`) are
  allowed, so a model-supplied name cannot steer a request path (raised by an automated security review).
- `tools/views.py`: views for StatefulSet, DaemonSet, ReplicaSet, ControllerRevision, Job, CronJob,
  Service, EndpointSlice (no IPs), Ingress, NetworkPolicy, ConfigMap (keys), PVC, PV, StorageClass,
  Namespace, ResourceQuota, LimitRange, full Node (no addresses), CRD, generic custom resource, Pod/Node
  metrics; `pod_view` gains `images`; `pdb_view` gains `namespace`. Not yet reachable from any capability.
- `tools/client.py`: the per-kind typed-API dispatch table is gone; one request path
  (`ApiClient.param_serialize` + `call_api`, kubernetes 37) serves get/list/patch and the new delete/create
  (eviction) by catalog path. `pod_log` gains `since_seconds`. In kubernetes 37 a non-2xx answer is not
  raised by `call_api`; the client raises `ApiException.from_response` itself so `.status` keeps working
  for `api_status`, the read retries and the KEDA-404 path.
- `k8s_agent/actions/` (new): the action registry. `scale_replicas`, `set_autoscaler_bounds`,
  `set_resources` moved out of `propose_change` / `apply_approved_change` / `write.py` into one spec each
  (plan, operations, drift, at_target, verify target, tier, snapshot); the planning code moved verbatim.
  `write.py` runs a spec's `Operation`s; tool names `dry_run_patch` / `patch_workload` kept (the
  capability registry and its tests pin which capability holds which).
- Interface (docs/K8S_AGENT_INTERFACE.md): `pending_action.target`, `action_result.target` and
  `action_result.kubernetes_change: true` added; nothing removed or renamed. A proposal without `target`
  (made before this change) is still applied.
- `tests/k8s_fixtures.FakeClient.patch` takes the `subresource` argument and records a scale patch as kind
  `Scale` as before; `pod_log` takes `since_seconds`.

**Verified:** full suite in a local Python 3.12 venv: 961 passed, 11 skipped, 3 failed. The 3 failures are the
same as on untouched `origin/main` before any change (941 passed then): `test_a2a_agent_card` and
`test_a2a_executor::test_publish_result_completed_with_pr_and_root_cause` pass when run alone (test-order
pollution, pre-existing, not chased), and `test_skill_examples` trips on a local `skills/.DS_Store`. New:
`tests/test_k8s_client.py` (18 cases) drives the real `Kube` over a stubbed HTTP transport (paths, query
params, content types, 403/404/409/500 -> `ApiException.status`, path-injection refusals) — the first test
of that layer, since every other test replaces `Kube` with `FakeClient`; two cases in
`test_k8s_capabilities.py` for `target` / `kubernetes_change` and for a pre-`target` proposal.

**Not verified:** nothing ran against a real API server. The generic request path in particular
(`param_serialize` auth headers, merge/strategic patch bodies on a real apiserver, list paging) is checked
only against the stub; the next live run on test must cover it before this ships. No image built, nothing
deployed.

## 2026-11-24 - In-place pod resize works on test; JVM workloads need `memory: RestartContainer` (II-25740 input)

**Why.** Groundwork for a possible k8s-agent `resize_pod` action: change a running pod's CPU/memory without
the rollout that `set_resources` (Deployment template patch) causes. No agent code changed.

**Found (test, read-only or server dry-run).** EKS 1.36.5, every node kubelet 1.36.3 / containerd 2.2.7,
`pods/resize` in `/api/v1`: nothing to enable. A resize goes only through the `resize` subresource; a plain
pod patch of `resources` is Forbidden. `resizePolicy` cannot be added to a running pod (via `resize`: "only
cpu and memory resources are mutable"), so it has to come from the pod template. The agent's ServiceAccount
`ari-k8s` cannot `patch pods/resize`. The `insightfinder` chart sets `-XX:MaxRAMPercentage=80` and no
`resizePolicy`, so with the default `NotRequired` a memory resize would leave the JVM's heap ceiling at 80%
of the old limit (inferred; the `NotRequired` + JVM case was not run).

**Live run (test, 2026-11-24).** test-fluxcd `6db07ad8` adds `spec.postRenderers` to the `insightfinder`
HelmRelease (chart untouched) that sets `resizePolicy` (cpu `NotRequired`, memory `RestartContainer`) on
`insightfinder-dailyreportworker` only; adding it rolled that Deployment once (`Recreate`, 1 replica). Then
`kubectl patch pod ... --subresource resize` set its memory limit 3500Mi -> 4Gi. Result: same pod name, UID,
IP and node; `restartCount` 0 -> 1; events `ResizeStarted` -> `Killing` ("resize requires restart") ->
`Started` -> `ResizeCompleted`, about 37 s; `status.containerStatuses[0].resources` and cgroup `memory.max`
show 4Gi; the JVM restarted (process start 06:25:44 -> 06:28:28 UTC). The image is a JRE without `jcmd`, so
the running JVM's heap was not read; a fresh JVM in the same cgroup computes `MaxHeapSize` 2800Mi before and
3278Mi after (80% of each limit), which is what the restarted JVM gets.

**Left as is.** The Deployment template (Git) still says 3500Mi; the pod keeps 4Gi until its next
recreation. The agent's `persistence` hint is the way to make such a change last.

**Reverted the same day:** a second resize, 4Gi -> 3500Mi, also in place (same pod/UID/IP/node,
`restartCount` 1 -> 2, JVM restarted 06:42:34 UTC, cgroup `memory.max` and fresh-JVM `MaxHeapSize` back to
3500Mi / 2800Mi); pod and Deployment template agree again. A memory decrease with `RestartContainer` worked
the same way as the increase. The test-fluxcd `postRenderers` patch stays (its fate is the user's call).

**Rule from the user (2026-11-24):** a change to an agent in this repo also updates that agent's chart (charts
repo, `charts/oncallari`) in the same piece of work: RBAC (mirroring `docs/examples/k8s-rbac.yaml`), env vars,
values, `Chart.yaml` version. `docs/K8S_AGENT_INTERFACE.md` no longer lists the chart under "Needed from other
repositories"; the RBAC section says so instead. II-25740 phase 0 needs no chart change (same reads/writes).

## 2026-11-24 - `resize_pod`: in-place pod resize as a k8s action (II-25740)

**What.** New action `resize_pod` (`src/k8s_agent/actions/resize_pod.py`): CPU/memory requests/limits of one
container of ONE running pod, patched through `pods/resize` (strategic merge by container name). Same pod
afterwards (uid checked); the Deployment template is not touched, so the persistence hint renders the
template fields to change in Git and the lifetime notice says the resize lasts until the pod is replaced.
`set_resources` is unchanged and still the default for "change the Deployment's CPU/memory".

**Rules, all in code:** chosen only when the request itself asks for an in-place change
(`policy.asks_in_place`: "in place", "resize ... pod", "without a restart/rollout"); a
request that merely names a pod (on-call prompts quote them from findings) is planned as `set_resources`
even if the model picked `resize_pod`. One pod per proposal (named verbatim in the request, or the
Deployment's only active pod; else a refusal listing the pods). Supported only if live discovery serves
`pods/resize` AND the API server and the pod's kubelet are >= 1.35 (the user's floor; GA). prod (1.34) and
eu (1.33) serve `pods/resize` as beta (checked read-only 2026-11-24) but are refused until the beta
differences are checked; all re-checked at apply; memory only when the container's memory
`resizePolicy` is `RestartContainer` (no runtime guessing; JVM heap reason in the 2026-11-24 live entry above);
no clamp — a request increase must fit the free capacity of the pod's own node; no QoS class change; a 403 on
the dry run becomes a refusal naming the `pods/resize` rule. Tier `low` without a restart, `medium` with one.
Verification `rollout.wait_resize`: status resources equal the approved values, no PodResizePending/
InProgress, same uid, container ready and not restarting again for STABILITY_SECONDS; under
`RestartContainer` it first waits for the one expected restart, counted from the state read just before the
write (`ActionSpec.verify` now gets that state; None on a retried attempt); new statuses
`resize_infeasible`, `resize_deferred`, `pod_replaced`, `container_failing` (docs/K8S_AGENT_INTERFACE.md).

**Generic changes this needed:** `ActionSpec` gained `resolve_target`, `target`, `verify`, `lifetime_notice`,
`rbac_rule`; `propose_change` / `apply_approved_change` call them instead of assuming a Deployment target
(existing actions behave as before). The extraction prompt's action enum now comes from the registry and has
a `pod` field. `find_workload` resolves a verbatim pod name (`<deployment>-<hash>-<suffix>`) to its
Deployment without the model. New reads `get_pod`, `get_resize_support` (client: fixed-path `/version` and
`/api/v1`); `pod_view` gains `uid`, `qos_class`, `resize_policy`, `status_resources`; `node_view` gains
`kubelet_version`. `governance.deployment_of` moved out of `check_health`. RBAC: `patch` on `pods/resize`
in `docs/examples/k8s-rbac.yaml` and the oncallari chart (charts branch `II-25740-Expand-k8s-agent-capabilities`,
0.3.14, uncommitted; `helm template` ClusterRole rules identical to the example, 13 rules).

**Verified:** full suite 998 passed, 11 skipped, 1 failed (the pre-existing `skills/.DS_Store` check; 963
passed before this change). New `tests/test_k8s_resize_pod.py` (33, incl. the routing rule, the 1.35 floor and the restart wait) and two
client tests. Against the test
cluster with my kubeconfig (reads and server dry-run only, the pod unchanged afterwards): the real `Kube`
client read discovery/`/version`, a pod (404 -> None) and node kubelet versions, and dry-ran the resize
patch; `find_workload` + `propose_change` (LLM answer scripted) on `insightfinder-dailyreportworker` proposed
cpu 2 -> 3 as `low` (no restart) and memory 3500Mi -> 4Gi as `medium` (RestartContainer), persistence hint
to `insightfinder/test-fluxcd`. This is also the first real-API run of the phase 0 generic request path
(auth header, strategic patch content type, list).

**Live apply on test (2026-11-24, with the user's OK):** propose -> A2A round trip -> `apply_approved_change`
(confirmed) run locally with my kubeconfig (context `test`, LLM answer scripted) on
`insightfinder-dailyreportworker` (memory `RestartContainer` from the test-fluxcd postRenderer): cpu limit
2 -> 3 `succeeded` in 64 s, no restart (restartCount 2 -> 2), same uid/node; memory limit 3500Mi -> 4Gi
`succeeded` in 169 s, one restart (2 -> 3), same uid/node, `wait_resize` waited past the restart and the JVM's
readiness (ResizeCompleted ~36 s after the kill, then startup probes, then 52 s stable); both reverted the
same way (memory 4Gi -> 3500Mi in 162 s, restart 3 -> 4; cpu 3 -> 2 in 63 s). Right after the cpu revert,
image automation (test-fluxcd `2febdfb8`, insightfinder-app 5.3.1.2611240733-test) rolled the Deployment and
replaced the pod — the lifetime notice's case; the new pod has the template's values (2 / 3500Mi) and the
resizePolicy. Its startup probe was failing at first (restart 1), as was anomalyinsightsworker's from the same
image rollout: not ours, not chased.

**Not verified:** the in-cluster ServiceAccount: the deployed `ari-k8s` lacks `pods/resize` until chart 0.3.14 is
published and test-fluxcd bumps it. The real model's choice between `set_resources` and `resize_pod` was not
run (extraction scripted). `scripts/k8s_agent_live_test.py` has no resize scenario yet.

**Decision (user, 2026-11-24):** no automatic switch from `set_resources` to `resize_pod`. A CPU/memory request
for a Deployment keeps rolling its pods through the template; `resize_pod` is used only when the request
asks for an in-place change, one pod at a time. Rejected for now: in-place by default on >= 1.35, which
would need several pods per approval (sequential, with a half-done state to handle) and leaves the template
stale for pods created later.

## 2026-11-24 - Default high-replica threshold 50 -> 30 (II-25740)

The user lowered it: a replica target above 30 is now proposed as `critical` with the "[HIGH REPLICA COUNT >
30]" prefix (`policy.DEFAULT_HIGH_REPLICA_THRESHOLD`, `K8sOptions`, DEVELOPER_GUIDE, the live script's
scenario now asks for 31). Callers can still pass `options.high_replica_threshold`; mcp-service does not pass
it (checked), so 30 applies there. `test_scale_up_that_needs_new_nodes_reports_ca_backoff` asked for 40
replicas, which now crosses the threshold and masks the CA-backoff tier it checks; it asks for 30 instead
(still more than the fixture's two nodes hold). New boundary test: 30 not critical, 31 critical. Suite: 1000
passed, 1 failed (pre-existing `.DS_Store`). Not run live.

## 2026-11-24 - II-25740 scope: what to add next, what later, what never (user decision)

Discussed with the user after `resize_pod`; written into docs/K8S_AGENT_INTERFACE.md ("Action names" and the
new "Never (permanent boundaries)" section), which is the list to check before adding any capability.
- Add after the phase 1 reads, in order: `flux_reconcile` (requestedAt annotation, tier low; a merged fix
  applies without waiting for the interval, 1h on `ari-k8s`), `resize_pod` for StatefulSet pods (in-place is
  worth most where restarts are costly), `expand_pvc` (grow only, StorageClass must allow it, growth cap, tier
  high, irreversible).
- Later, needs design: suspend/resume Flux (expiry/reminder; parent Kustomization re-applies a suspended
  HelmRelease on test), KEDA pause, StatefulSet/DaemonSet template CPU/memory.
- Never: Secrets, ConfigMap values, nested CR content, exec/attach/port-forward, create/delete of workloads,
  Services, Ingresses, Namespaces, PVCs (only controller-owned pod delete), editing Service/Ingress/
  NetworkPolicy/ConfigMap content, node delete/labels/taints, HelmRelease rollback, writing CRs other than
  KEDA min/max (+ Flux reconcile annotation), RBAC, Git writes, unapproved writes, scaling to 0.
Documentation only; no code changed for this entry.

## 2026-11-24 - Phase 1: `query_resources`, tables over any readable kind (II-25740)

**Why.** The stg question of 2026-11-19 ("list all pods with cpu and memory limit, usage for insightfinder")
got only unhealthy pods, from `check_health`. This answers it completely.

**What.**
- `tools/table.py` (new): rows from each kind's view/row (`catalog.py`), plus kind `Container` (one row per
  container of every pod not Succeeded/Failed, joined with metrics.k8s.io: request, limit, usage in Mi / m,
  usage as % of request and limit; null when unknown, never NaN). Filter (`= != > >= < <= contains
  not_contains`; quantities compared by value; a missing value never matches an ordering filter), stable
  multi-key sort with missing values last, column projection that keeps identity columns, cap 200 with
  `matched` / `returned` / `truncated`.
- `capabilities/query_resources.py` (new): the model proposes the query; code drops (and lists under
  `ignored`) any namespace, label selector, filter value or limit the request does not itself state; the
  namespace is checked against a live list (refusal with close matches if it does not exist; a note if
  namespaces may not be listed); Secrets and unknown kinds are refusals; a 403 or a kind the cluster does
  not serve is a gap, never an empty table. Tools `list_views`, `namespace_names` (read.py, typed
  `ReadForbidden` / `KindNotServed`).
- Planner: `query_resources` is plannable alone (no `find_workload`); guidance, agent description, skill and
  examples mention listings. Artifact `query_result` appended (order of the others unchanged).
- No formatting on our side (user decision, see the follow-up below): the respond note tells the model not
  to reproduce rows; the rows reach the caller only in the `query_result` artifact.
- `catalog.py` docstring no longer claims a `read.custom_kind` that does not exist.

**RBAC: nothing added yet.** The stg question needs only `pods` list and `metrics.k8s.io` pods, both already
granted, so it works with the deployed RBAC. Listing the other queryable kinds needs new get/list grants
(statefulsets, daemonsets, replicasets, controllerrevisions, jobs, cronjobs, services, endpointslices,
ingresses, networkpolicies, persistentvolumes, namespaces, resourcequotas, limitranges, storageclasses,
customresourcedefinitions, Flux kinds list, configmaps); until granted they come back as gaps. ConfigMaps and
Flux kinds are sensitive (a list returns ConfigMap values; HelmRelease inline values and source URLs can hold
credentials) and wait for the user's decision.

**Verified:** suite 1053 passed, 1 failed (pre-existing `.DS_Store`); new `tests/test_k8s_query_resources.py`
(51, incl. every queryable kind against the canary fixtures, the A2A round trip, the plan policy) and two
`test_respond.py` cases for the appendix. Against test with my kubeconfig (read-only, model answer
scripted): the stg sentence on `insightfinder` returned 127 container rows = kubectl's 127 containers of
non-terminal pods; the top row's memory usage (2488Mi) matched `kubectl top pod --containers`; Deployment,
Node, StatefulSet, Service, ConfigMap and HelmRelease listings returned rows (my kubeconfig is admin, so
RBAC gaps did not show).

**Not verified:** the real planner choosing `query_resources` and the real model's query extraction
(scripted here); the in-cluster ServiceAccount (gaps for ungranted kinds); how mcp-service shows the
artifact/table.

**Same day, follow-up (user approved the recommendations):**
- RBAC: get/list added for services, persistentvolumes, namespaces, resourcequotas, limitranges,
  statefulsets, daemonsets, replicasets, controllerrevisions, jobs, cronjobs, endpointslices, ingresses,
  networkpolicies, storageclasses, customresourcedefinitions, in `docs/examples/k8s-rbac.yaml` and the
  oncallari chart (charts branch, still 0.3.14, uncommitted); `helm template` ClusterRole = example (20
  rules). ConfigMaps and listing Flux kinds stay ungranted on purpose (they come back as gaps).
- Real model run (provider/model/key from the git-ignored `scripts/.env`, never printed; planner, step
  policy, `query_resources` and `respond`, against test with my kubeconfig): the stg sentence planned
  `query_resources` alone with namespace insightfinder and listed every container (112 at that moment; pods
  were rolling); "more than 80% of their memory limit" became filter `memory_usage_pct_of_limit > 80` (0 rows,
  top was ~71%); "top 5 ... by memory usage" became sort desc + limit 5 (5 of 116, truncated); "list the
  statefulsets" -> StatefulSet (3); "check the health of the pods" still planned find_workload +
  check_health. The respond model summarised the query, counts and notable rows without re-typing rows,
  and the reply ended with the code-built table (112 rows). Nothing ignored in any run.

**Same day: data only, no formatting (user decision).** The user asked whether we should format at all; we
should not. Removed before it shipped: `table.markdown()`, the derived `age` column, and the
`common/` `AgentMeta.respond_appendix` hook that appended a Markdown table to the reply (`common/` is back to
origin/main). What stays is data: which rows and columns, filter/sort/cap, the usage join, unit
normalisation of usage (m / Mi). The artifact now declares itself: `schema: "k8s.query_result/v1"` and
`column_types` (string, integer, number, boolean, timestamp, cpu, memory, storage, percent,
integer_or_string; `table.TYPES`, `table.column_type`). Found while typing it: `deployment_view` had no
`created_at`, so Deployment rows always had it null (phase 0 bug, ours) — added. Verified: a test holds
every value of every queryable kind to its declared type on the fixtures (Job/CronJob added there), and
on test with my kubeconfig all 35,537 values across all 32 kinds conformed (0 mismatches). mcp-service is
asked (interface doc) to render the artifact rather than have a model re-type rows.

**Deployed to test (2026-11-24): oncallari 0.3.14 for `ari-k8s`.** Charts PR merged and published (release
tgz checked: `pods/resize` and the listing reads present); test-fluxcd `b0edf6f6` bumped `ari-k8s` only
(ari-oncall/jenkins/coordinator stay on 0.3.13). The HelmRelease first failed with "no 'oncallari' chart with
version matching '0.3.14'": its HelmRepository caches the index for 1h, so a pinned-version bump needs
`flux reconcile source helm ari-k8s -n insightfinder` (or `reconcile helmrelease --with-source`); after that
`ari-k8s.v26` upgraded. Rendered diff 0.3.13 -> 0.3.14 with the release's values: ClusterRole rules and the
chart label only; pod templates unchanged, and the api/worker pods were not restarted. `kubectl auth can-i`
as `ari-k8s`: patch pods/resize yes; list statefulsets, customresourcedefinitions, namespaces, ingresses,
jobs yes; list configmaps, helmreleases, secrets no; plain patch pods no. The agent image is still the old
code until this branch reaches `test`.

**Deployed to test (2026-11-24 ~10:01 UTC):** branch commit `32d361f`, merged into `test` as `4559769`; CI built
`2611240957-test` for every image; image automation committed the tags to test-fluxcd (`099c9a0e`, `1b4aac59`)
and `ari-k8s-api` / `ari-k8s-worker` rolled to them. Worker started cleanly with `query_resources` among its
capabilities; the API's agent card carries the new description and examples. The merge commit left conflict
markers in `README.md` and this file on `test`; fixed in the follow-up commit (markers removed, both sides of
this file kept, README's k8s row replaced). In-cluster end-to-end run not done yet.

## 2026-11-24 - Deployed `query_resources` failed on import: an annotation that only Python 3.12 evaluates (II-25740)

**Found in the first in-cluster run on test** (read-only, via the deployed API): every `query_resources` step
failed with `TypeError: 'function' object is not subscriptable` at `tools/client.py` import. In class `Kube`,
`async def core_resources(self) -> list[str]` comes after the method named `list`, so `list` there is that
method; the worker image is Python 3.12, which evaluates annotations eagerly. All local runs used a Python
3.15 venv (lazy annotations), so nothing caught it. The respond step reported the failure honestly (no empty
table was shown). Fix: the annotation is a string. Verified: on a Python 3.12 venv the unfixed commit fails
test collection (6 errors), the fixed tree passes (1081 passed, 1 pre-existing `.DS_Store` failure).
Lesson: run the suite on 3.12, the images' version (`Dockerfile.*` FROM python:3.12-slim), not the local
default Python.

**In-cluster read-only end to end, passed (test, 2026-11-24, image `2611241029-test`).** Through the deployed
API (port-forward to `svc/ari-k8s-api`, an AGENT_API_KEYS key and the LLM config read from the secret and
`scripts/.env` without printing them) -> Temporal -> worker with its own ServiceAccount, real model:
- "list all pods with cpu and memory limit, usage for insightfinder": COMPLETED in 23 s, `query_result` with
  `schema` and `column_types`, 128 container rows = kubectl's 128 (non-terminal, incl. pods stuck Terminating
  on two unreachable nodes), no gaps, nothing ignored; 79 pods had usage, and the only pod `kubectl top` had
  that the table lacked was the API pod started seconds before (no metrics sample yet); pods on the dead nodes
  have null usage, as designed. The reply summarised without a table.
- "list the statefulsets in the insightfinder namespace": 3 rows = kubectl's 3.
- "list the configmaps ...": 0 rows plus the gap "not allowed to list ConfigMap (HTTP 403 ...)", and the
  reply said the 0 comes from the denied read, not an empty namespace.
Numbers in the artifact arrive as doubles after the A2A round trip (128.0, replicas 1.0), as for every other
artifact; `column_types` still says integer. Before this run the API rollout hung: node `ip-10-1-23-201` went
unreachable (cluster issue, not ours), the old API pod stuck Terminating held the RWO task-store PVC under
the `Recreate` strategy; the user force-deleted that pod and the new one came up. Not run yet: the write path
(resize_pod) in-cluster.

**In-cluster write end to end, passed (test, 2026-11-24, with the user's OK).** Same path (deployed API ->
Temporal -> worker with its ServiceAccount, real model), each step proposed, then approved with
`confirm_pending_action` on the same task, on `insightfinder-dailyreportworker-7fc445d554-fkspm` (memory
`RestartContainer` from the test-fluxcd postRenderer):
- cpu limit 2 -> 3: proposed `resize_pod` tier low (no restart), dry run through pods/resize; applied
  `succeeded` in 72 s; same uid and node, restarts 0 -> 0, spec and status 3.
- cpu limit 3 -> 2: same, 75 s.
- memory limit 3500Mi -> 4Gi: tier medium (restart); `succeeded` in 172 s, restarts 0 -> 1, same uid/node,
  spec and status 4Gi; `wait_resize` waited for the restart and the JVM's readiness, then 50 s stable.
- memory limit 4Gi -> 3500Mi: same, 173 s, restarts 1 -> 2.
`persistence.ready_to_persist` true after each, with the template field to change. The pod ends where it
started (2 / 3500Mi, matching the template). Small gap seen: for a resize back to the template's value the
persistence hint still lists a change ("from 2 to 2") instead of saying Git already holds it.

**Decision (user, 2026-11-24): no staging until every phase is built and tested on test.** II-25740 keeps
merging into `test` per batch; `staging` (and the PR to `main`) come once the whole plan is done and tested
there.

**Write batch 1: `restart_rollout`, `rollback`, `delete_pod` (2026-11-24, uncommitted until the user commits).**
- `restart_rollout`: rolling restart of a Deployment, StatefulSet or DaemonSet, as `kubectl rollout restart`
  (template annotation `kubectl.kubernetes.io/restartedAt`, value fixed at proposal time so a retried apply
  verifies instead of restarting twice). Refused for a paused Deployment, `OnDelete`, or no pods. Deployment
  verified by `wait_rollout`; StatefulSet/DaemonSet by the new `wait_workload_rollout`. Nothing to persist.
- `rollback`: Deployment to the previous revision or a quoted one. The proposal carries identifiers and images
  only; the pod template (env values) is read from the ReplicaSet inside the write tools (new
  `ActionSpec.build_operations`) and sent as a JSON patch: `test` of the current revision, then `replace
  /spec/template` (pod-template-hash label dropped, as kubectl does). Verified by `wait_rollout` with an
  `images` target; image automation rolling forward shows as `reverted`.
- `delete_pod`: one named pod a Deployment, StatefulSet or DaemonSet owns; plain delete with a uid
  precondition; PDB reported, not waited for; `high` when no other pod of the workload is ready. Verified by
  the new `wait_pod_replaced` (old uid gone, a pod created after the delete ready and stable). "restart pod X"
  counts as a delete.
- Intent gates in code (`policy.asks_restart/asks_rollback/asks_delete_pod`): these actions take no value, so
  the model's pick alone never proposes one; health wording ("restarted 9 times", "restart count", "without a restart")
  does not count. `ActionSpec.accepts` now refuses (`asked_for`) when there is no
  fallback.
- Shared: `find_workload` resolves StatefulSets and DaemonSets too (`scope: "workload"`, `kind`; Deployments
  unchanged); `check_health` on one looks at its own pods only, plus a `ReplicasUnavailable` finding.
  `propose_change` keys the rolling-pods and PDB risks on facts, not action names; `lifetime_risk` hook;
  `persistence.needed: false` for changes with nothing to write to Git — which also fixes the "from 2 to 2"
  hint of a resize back to the template's value.
- RBAC: `patch` on statefulsets/daemonsets, `delete` on pods; `docs/examples/k8s-rbac.yaml` and oncallari
  0.3.15 (charts branch `II-25740-k8s-agent-write-actions`, cut from main: the 0.3.14 branch was
  squash-merged).
- Verified: suite on Python 3.12, 1150 passed (the one failure is the known local `skills/.DS_Store`).
  Server-side dry runs on test with my own kubeconfig: the agent's rollback patch (built by
  `Rollback.build_operations` from a real ReplicaSet) replaced the template with revision 1083's image, and a
  stale revision in the `test` op was rejected (422); a uid precondition that does not match answers 409.
  Not verified yet: the in-cluster e2e of all three with the worker's ServiceAccount.

**Incident while verifying (test, 2026-11-24 ~21:47 CST): one real pod delete.** Checking the delete
precondition with `kubectl delete --raw "...pods/<pod>?dryRun=All" -f <DeleteOptions body>` deleted
`insightfinder-dailyreportworker-7fc445d554-fkspm` for real: with a body present the API server reads
DeleteOptions from the body only and ignores the query string, so `dryRun` in the query was dropped. Its
Deployment replaced it (new pod ready after ~90 s; 1 replica, so the worker was down for that time). The
agent's own client had the same bug (dryRun in the query, a body with propagationPolicy/preconditions): its
`delete_pod` dry run at proposal time would have deleted the pod. Fixed before anything shipped: every delete
option, `dryRun` included, goes in the body (`client._delete_sync`), as kubectl's `--dry-run=server` sends it
(seen with `-v=8`: `{"propagationPolicy":"Background","dryRun":["All"]}`); a unit test pins the body, and the
real client's request was captured on a local HTTP server to confirm the bytes. Lesson: for DELETE, options
belong in the body; never test a "dry run" against a live object without confirming where the server reads it.

**Batch 1 deployed to test (2026-11-25).** ari-action-agent `4e57836` merged into test (README table conflict
resolved: test's rows kept, the k8s row extended); image `2611250642-test` on ari-k8s-api and ari-k8s-worker,
worker started cleanly. oncallari 0.3.15 published; test-fluxcd `afaaf365` pins it; after reconciling the Git
source, the `ari-k8s` HelmRepository and the HelmRelease, release v35 runs 0.3.15. Checked as the ServiceAccount
(`kubectl auth can-i --as`): patch statefulsets/daemonsets and delete pods yes; create pods, delete deployments,
get secrets no. Not run yet: the in-cluster e2e writes of the three actions.

**Batch 1 e2e on test, first attempt (2026-11-25), stopped by cluster churn.** `restart_rollout` of
`insightfinder-dailyreportworker`: proposal correct (tier high: strategy Recreate; dry run passed;
`persistence.needed` false); after approval the write landed (template restartedAt `2026-11-25T07:09:48Z`).
Verification never finished: the old pod was stuck Terminating on a NotReady node (Recreate waits for it),
then the worker pod itself was replaced (node churn) and Temporal retried the step on the new worker; by then
something else had set restartedAt to `2026-11-25T15:17:10+08:00` (not the agent; source not identified), so
the retry refused with "restarted since the proposal" and wrote nothing, as designed. The other three steps
did not run. Cause of the churn (read-only look): image automation bumped `insightfinder-app` 10 times in ~2 h;
each bump redeploys 61 Deployments (59 `Recreate`), all JVMs start at once, spot t3a.2xlarge nodes sit at
~100% CPU (namespace usage ~58 cores vs ~47 requested; 90m CPU reserved per node), probes fail, nodes go
NotReady, and Cluster Autoscaler (default scale-down timings) adds and removes 2-3 nodes every ~20-30 min.
Kubelet CPU starvation as the NotReady cause is inferred, not confirmed. Retry the e2e when the cluster is quiet.

**Batch 1 write e2e passed on test (2026-11-25, image `2611250642-test`, chart 0.3.15), in `ari-k8s-e2e`.**
At the user's request write tests now run in a dedicated namespace (fixtures `deploy/k8s-agent-e2e/fixtures.yaml`,
batch-1 objects added: `e2e-rollback`, `e2e-sts`, `e2e-ds`), not on real services. Through the deployed API ->
Temporal -> worker with its ServiceAccount, real model, each proposed then approved with `confirm_pending_action`:
- restart Deployment e2e-plain: tier medium, `succeeded` in 67 s, new pods, restartedAt as approved.
- restart StatefulSet e2e-sts: `succeeded` in 69 s (`wait_workload_rollout`), both pods new uids.
- restart DaemonSet e2e-ds: `succeeded` in 91 s (node count moved 10 -> 9 -> 8 during the run: spot churn).
- delete pod of e2e-plain: PDB listed as info; `succeeded` in 73 s, `replacement` named the new pod.
- delete pod e2e-sts-1: `succeeded` in 72 s, same name, new uid.
- rollback e2e-rollback to the previous revision (2 -> 1, pause:3.9 -> 3.10) and then to "revision 2" (3 -> 2):
  both `succeeded` in ~68 s; the proposal carried images only; persistence listed the image change (unowned).
`persistence.needed` false for the restarts and deletes. Every step's dry run left the cluster unchanged.
`scripts/k8s_agent_live_test.py` gained the same scenarios (plus `health_statefulset`), its `rbac` scenario was
updated for the new rules (it still listed `delete pods` as denied), and `tests/test_k8s_live_script.py` now
holds the script's RBAC expectations against docs/examples/k8s-rbac.yaml and its fixtures against fixtures.yaml.
Then `scripts/k8s_agent_live_test.py --allow-writes rbac health_statefulset restart_deployment restart_statefulset
restart_daemonset delete_pod delete_sts_pod rollback rollback_revision` against the same agent: 9 scenarios, 0
failed (each write 62-87 s). Fixtures: `ari-k8s-e2e` stays on test for the rest of II-25740 (later batches reuse
it) and is deleted once every phase is built and tested (user, 2026-11-25). It was deleted once by mistake after
this run and applied again at once.

**`skills/.DS_Store` no longer fails the suite (2026-11-25).** `test_bundled_skills_directory_has_nothing_but_skills_and_its_readme`
listed every file on disk, so a Finder `.DS_Store` (already in .gitignore) failed it on macOS checkouts. It now
leaves out what `git check-ignore` reports (falling back to `.DS_Store`/`__pycache__` without git); an untracked,
not-ignored stray file still fails it (checked). Full suite on 3.12: 1202 passed, 0 failed.

## 2026-11-25 - II-25740 write batch 2: set_image, pause/resume rollout, CronJob suspend/resume (trigger built, then removed)

Branch `II-25740-Expand-k8s-agent-capabilities` (batch 1 already merged into test). Six new actions, each
proposed only when the request's own words ask for it (code gates in `tools/policy.py`, with
state-description exclusions (paused, recovered, back to normal, alert fired) and longer negations (don't, no need), which also
apply to the batch 1 gates now):
- `set_image` (Deployment/StatefulSet/DaemonSet, `actions/set_image.py`): strategic merge on one container by
  name. The image must be written in the request verbatim and not as part of a longer reference (`app:1.2` is
  not stated by `app:1.2.3` or `evil.io/app:1.2`; a sentence-final period is fine), or a tag written as a tag
  ("tag 1.4", "version 1.4", "name:1.4"), put on the current repository (registry ports kept). The container
  must exist in the live template (a strategic merge with an unknown name would add a container); a different
  repository is a `high` risk. Restart's strategy refusals/risks were factored into
  `restart_rollout.rollout_blocked` / `rollout_effects` and are shared. STS/DS verification passes the image
  target to `wait_workload_rollout`, which now reports `reverted` too.
- `pause_rollout` / `resume_rollout` (`actions/pause_rollout.py`): `spec.paused`. Checked on test first
  (2026-11-25, e2e-plain): while paused, a template change leaves `status.updatedReplicas` unset (0) with
  Progressing `DeploymentPaused`; with the template back to the current ReplicaSet's, `updatedReplicas` is
  the replica count again; after resume the reason went straight to `NewReplicaSetAvailable`. So "a resume
  will replace pods" = replicas - updated (or all, when the controller has not observed the latest
  generation): `pending_pods`. Verified by new `rollout.wait_paused` (controller condition + value held), or
  `wait_rollout` when pods roll.
- CronJob: `find_workload` / `get_workload` / `list_workloads` resolve CronJobs (`governance.RESOLVABLE_KINDS`;
  `WORKLOAD_KINDS` unchanged, so restart/delete are not offered for one). `check_health` of a CronJob takes
  the pods of its Jobs by name (`<cronjob>-<minutes>` scheduled, `<cronjob>-manual-<5>` ours;
  `governance.is_cronjob_job`) and reports `Suspended` (info). `cronjob_view` gained
  `starting_deadline_seconds`; `_owner` in views gained `uid`.
- `suspend_cronjob` / `resume_cronjob` (`actions/cronjob.py`): merge patch `spec.suspend`; persistence names the
  `suspend` field (charts set it; a Helm upgrade puts it back). Resume without `startingDeadlineSeconds` lists
  "may start one run at once" (Kubernetes documents it for unsuspend). Verified by `wait_cronjob_suspend`
  (value held for 45 s; no controller acknowledges a suspend).
- `trigger_cronjob`: creates a Job from the CronJob's own `jobTemplate`, built in `build_operations` (template
  never in the proposal: env values), with a uid check of the CronJob. Body mirrors
  `kubectl create job --from=cronjob/...` as checked on test with `--dry-run=client -o yaml`: annotation
  `cronjob.kubernetes.io/instantiate: manual`, ownerReference to the CronJob with `controller: true` and no
  `blockOwnerDeletion`. Name `<cronjob>-manual-<5 chars>` fixed at proposal time, so a retried apply finds the
  Job (owned by the approved CronJob uid, read through the new `ActionSpec.load_apply_state` hook and `get_job`
  tool) and only verifies. `summarize` returns metadata only. Verified by `wait_job`: `succeeded` (Complete),
  `job_failed`, `new_pods_failing`, `unschedulable`, `in_progress`, `job_missing`.
- Bug found before use: `Kube._create_sync` put the object name in the path, so a plain create would POST to
  `.../jobs/<name>` (405); only the eviction (a subresource create) had used it. Now the name goes in the path
  only with a subresource; a client test pins `POST /apis/batch/v1/namespaces/shop/jobs`.
- RBAC: `patch` cronjobs and `create` jobs (batch): docs/examples/k8s-rbac.yaml and oncallari 0.3.16 (charts
  branch `II-25740-k8s-agent-cronjob-actions`, from origin/main, uncommitted). `create jobs` cannot be limited
  by RBAC to "from a CronJob"; the ServiceAccount could already run any pod spec through its existing `patch`
  on deployments/statefulsets/daemonsets, so the grant adds no new class of power; what the agent creates is
  limited in code. The "Never" list in K8S_AGENT_INTERFACE.md now records the Job carve-out.
- Interface: K8S_AGENT_INTERFACE.md (fields, statuses, action names, mcp-service follow-up list), DEVELOPER_GUIDE,
  README, meta (planner/agent card), capabilities.yaml descriptions and tool lists, tools.yaml.
- e2e: fixture CronJob `e2e-cron` (fires once a year; busybox echo) applied to `ari-k8s-e2e` on test;
  live scenarios `set_image`, `set_image_statefulset`, `pause_resume`, `health_cronjob`,
  `suspend_resume_cronjob`, `trigger_cronjob`; RBAC lists in the script updated; tests hold them.

Verified: suite on Python 3.12 — 1278 passed, 11 skipped (one existing test changed openly:
`test_the_extraction_prompt_offers_every_registered_action...` now expects the Deployment's actions only, since
CronJob actions are offered for CronJobs only). On test, with my kubeconfig and impersonating
`system:serviceaccount:insightfinder:ari-k8s` (chart 0.3.15), the specs' own plans + server dry runs of
set_image (Deployment, StatefulSet), pause_rollout, suspend_cronjob and trigger_cronjob: all passed as admin
and changed nothing (generation, paused, suspend, image unchanged; no Job created by the dry-run create); as the
ServiceAccount the first three passed and the CronJob two answered 403 naming the missing rule (the proposal
then refuses with the rule).

Review fixes and live checks (same day, after an advisor review):
- The run-now gate allowed 30 characters between "run" and "now", so the live scenario's own prompt and the
  refusal's example ("run cronjob <name> in namespace <ns> now") were refused. It now allows 100 but only where
  "run" is the verb asked for (clause start, or after please / can you / to / and ...), so "its last run failed
  now" does not count. A test runs every refusal example and every live-script prompt through its own gate.
- `resume_rollout` approved as "replaces no pod" now refuses when the template changed while paused after the
  proposal (image automation on test does this several times an hour), and its verifier picks `wait_rollout`
  from the state the write starts from, not only from the proposal.
- Checked on test (temporary Deployment `e2e-stuck` in ari-k8s-e2e, deleted after): pausing a Deployment
  whose rollout already hit `ProgressDeadlineExceeded` keeps that reason (never `DeploymentPaused`), and so does
  resuming it. `wait_paused` accepts it.
- Checked on test with three `kubectl create job --from=cronjob/e2e-cron` Jobs (the agent's body): the CronJob
  controller does not put manual Jobs in `status.active` (it records `UnexpectedJob` events), so
  `concurrencyPolicy` does not hold back a scheduled run beside a manual one (the proposal says so for
  Forbid/Replace); `successfulJobsHistoryLimit` 2 did prune the oldest manual Job. Probe Jobs deleted.
- Known gap, not fixed: a retried trigger apply whose first Job is already gone (deleted, `ttlSecondsAfterFinished`,
  or pruned by a history limit of 0) cannot see that the run happened and starts a second one.
- Suite on 3.12 after the fixes: 1281 passed, 11 skipped.
Not verified yet: the in-cluster e2e (needs this branch's image and chart 0.3.16).

**`trigger_cronjob` removed (user decision, 2026-11-25).** Asked what creating Jobs was for (re-running a
CronJob outside its schedule, e.g. a failed `insightfinder-keda-discovery-sync` run, the only CronJob on stg and
prod), the user decided the agent does not do this; a run outside the schedule stays a person's
`kubectl create job --from=cronjob/<name>`. Removed: `TriggerCronJob`, `asks_trigger_cronjob`, the `get_job` /
`wait_job` tools, the `load_apply_state` hook, the manual Job naming helpers (`is_cronjob_job` now matches
scheduled runs `<cronjob>-<minutes>` only), the owner `uid` added to views, the fake client's create, the
`trigger_cronjob` live scenario and its tests. RBAC: no `create` on jobs anywhere (example manifest, oncallari
0.3.16, which now adds only `patch` on cronjobs; the live script's `rbac` scenario expects `create jobs` denied).
The "Never" list is unchanged apart from recording the declined `trigger_cronjob`. Kept: the `_create_sync` path
fix and its client test (a plain create posts to the collection), since any future create needs it. The live
findings above about manual Jobs (not in `status.active`, pruned by history limits) stay as facts about
Kubernetes. Suite on 3.12 after the removal: 1268 passed, 11 skipped, 0 failed.


**set_image gate tightened after a security review (2026-11-25).** The review of commit `a92bd7c` found the
image-change gate too loose: a bare "upgrade"/"bump" anywhere, or "use", counted, so "after the upgrade, pods
fail to pull <image>" or "we tried to upgrade to <image>, why did it fail?" could reach a `set_image` proposal
(the image is verbatim in such prompts; approval would still be needed). Now a change verb must be followed in
the same sentence by image/tag/version, or by "to <reference>" (a word with a digit, ":" or "@"); "use" no longer
counts. The shared negation check (all intent gates) also treats reports of an attempt as not a request:
didn't / can't / won't / wasn't, tried / failed / attempted / unable / trying to. Regression prompts added.
Suite on 3.12: 1273 passed, 11 skipped.

**Batch 2 deployed to test and e2e passed (2026-11-25).** ari-action-agent `14380ae` (merge into test, README
table conflict resolved as before: test's rows kept, the k8s row extended); image `2611250918-test` on
ari-k8s-api and ari-k8s-worker. oncallari 0.3.16 published; test-fluxcd `5095644d` pins it; after reconciling the
Git source, the `ari-k8s` HelmRepository, the `apps` Kustomization (it had been waiting on a dependency, so the
worker was still on the previous image until it was reconciled by hand) and the HelmRelease, the release runs
0.3.16. ServiceAccount (`kubectl auth can-i --as`, ari-k8s-e2e): patch cronjobs yes, create jobs no, patch
deployments yes, delete deployments no. `scripts/k8s_agent_live_test.py --allow-writes rbac health_cronjob
set_image set_image_statefulset pause_resume suspend_resume_cronjob`: 6 scenarios, 0 failed — set_image of
e2e-plain `succeeded` in 64 s and of e2e-sts in 68 s; pause 68 s, then (image changed by kubectl while paused)
resume reported `pending_pods` 2 and its rollout `succeeded` in 62 s; suspend and resume of e2e-cron 53 s each;
health of the CronJob resolved `kind: CronJob` (0 pods: it has never run). Fixtures were back to pause:3.10,
unpaused, not suspended, no Jobs afterwards.

## 2026-11-25 - II-25740 write batch 3: cordon_node, uncordon_node, drain_node

User: one phase at a time; node operations may be tested live on test. New `actions/node.py`.
- Target: `find_workload` resolves a node the request writes out (full name, or the part before the first dot,
  e.g. `ip-10-1-21-112`) to `{"scope": "node", "kind": "Node", "namespace": null}` when a sentence asks for a node
  action and names that node or says "node" ("drain the queue, then restart checkout; its pod is on node-a"
  stays checkout), and otherwise only when the usual resolution finds no workload, or only the whole cluster
  ("scale the payment workers to 5, node ... is full" stays the workers). On-call prompts quote node names while
  asking about a workload. `health_report.scope.type` can be `node`. `stepkit`, `propose_change` (node context for the model, no
  namespace) and `apply_approved_change` (no namespace required for a Node) follow; `check_health` gained a node
  scope (pods on the node, `NotReady` / `Cordoned` findings). New reads `get_node` (None once removed) and
  `list_pods_on_node` (field selector `spec.nodeName`); `node_view` gained `uid`, `pod_view` gained `mirror`,
  `empty_dir`, `node_selector` / `required_node_affinity` / `tolerations`.
- cordon/uncordon: merge patch `spec.unschedulable`; verified by `wait_node_schedulable` (value held 45 s;
  `node_gone`, `reverted`). Uncordon of a node with Cluster Autoscaler / termination-handler / Karpenter taints
  is `high`; cordoning the last schedulable node is `high`.
- drain: a new `ActionSpec.executes_itself` / `execute` hook (the write tools call it instead of a fixed
  operation list). Order: read the node (uid must match), list its pods, refuse before writing if a workload the
  approver did not see, a bare pod, or unapproved emptyDir data is there; cordon; evict (policy/v1 Eviction,
  `deleteOptions.preconditions.uid`, plus `dryRun` in the body on a dry run) the agent's own pod last; 429 is
  retried every 10 s up to `eviction_seconds` (300), 404/409 count as gone, anything else lands in `failed`.
  Nothing raises after the cordon. A dry run makes one pass; a 403 there becomes the RBAC refusal. Approved:
  the node, the workloads seen on it and the rules — pods are listed again at write time (on test image
  automation replaces pods every few minutes, so proposal-time names would all be 404 by approval). A retry
  carries on from what is on the node. Verified by `wait_drain`, which never evicts: a pod still running and not
  deleting ends it at once as `drain_incomplete` (otherwise a blocked drain would spend ~300 s retrying and then
  the rest of the 900 s step waiting); it waits only for pods already shutting down. Also `succeeded` (the node is
  empty of them — not that the replacements run yet), `in_progress`, `reverted`, `node_gone`. `apply_approved_change` now gives the verifier the step budget minus the write's time.
  Proposal risks: emptyDir loss, budgets with 0 allowed, pods under two budgets, workloads with no ready pod
  elsewhere, a first-fit estimate of pods that do not fit on the other nodes, the agent's own pod.
- Eviction checked on test first (agent's client, dry run, one e2e-plain pod): dry run (query or body) leaves
  the pod untouched; a stale uid precondition answers 409; a budget at 0 answers 429; a pod covered by two
  budgets answers 500 "more than one PodDisruptionBudget" (a temporary second PDB, deleted after).
- RBAC: `patch` nodes and `create` pods/eviction in docs/examples/k8s-rbac.yaml and oncallari 0.3.17 (charts
  branch `II-25740-k8s-agent-node-actions`, from origin/main, uncommitted). RBAC cannot limit the node patch to
  `spec.unschedulable` (labels and taints, on the Never list, become possible too; the code never sends them).
  Eviction adds nothing beyond the existing pod delete. Live script: `rbac` expects both, and `delete nodes`
  denied; new scenarios `cordon_uncordon` and `drain` (node chosen as the ready, schedulable node with the
  fewest pods outside ari-k8s-e2e that runs neither the agent nor Temporal, or `E2E_NODE`; kubectl uncordons
  afterwards; with --allow-writes they need `E2E_NODE`, the node agreed beforehand, since the pick can change).
- Verified: suite on 3.12, 1313 passed, 11 skipped. On test with my kubeconfig (dry run only), the specs' own
  plan + dry run on `ip-10-1-22-166` (7 non-DaemonSet pods): cordon dry run passed; drain dry run "evicted" 7
  and changed nothing (still schedulable, every pod still there); as the ServiceAccount (chart 0.3.16) both
  answered 403 on `patch nodes`, which the proposal turns into the RBAC refusal. Not run yet: the real cordon and
  drain (need this image and chart 0.3.17, and the user's go-ahead on the node).

**Node actions removed (user decision, 2026-11-25).** Before the live run the user asked about the `patch nodes`
grant (RBAC cannot narrow it to `spec.unschedulable`, so labels and taints, on the Never list, would be allowed
too). Options offered: a default-off chart flag plus a ValidatingAdmissionPolicy limiting the ServiceAccount's
node updates to `spec.unschedulable`, or dropping the node actions. Recommended and chosen: drop them — on EKS with
Cluster Autoscaler and spot nodes a bad node is usually replaced (instance termination, which the agent cannot
do) rather than drained; a drain here stops several single-replica (mostly Recreate) services at once; and the
grant needs extra machinery to be safe. The code stays in commit `80cd84c`. Removed: `actions/node.py`,
`ActionSpec.executes_itself`/`execute`, `wait_node_schedulable`/`wait_drain`, the node intent gates, the drain
helpers in governance, the pod-view fields only a drain used, the verifier budget change, the node branches of
propose/apply, the RBAC rules (example manifest; the live script's `rbac` again expects `patch nodes` and
`create pods/eviction` denied), the `cordon_uncordon`/`drain` scenarios and their tests. The charts branch
`II-25740-k8s-agent-node-actions` (0.3.17, commit `6c65c53`, never pushed) is not needed. Kept, read-only:
`find_workload` resolves a node the request names when no workload matches (or only the whole cluster), and
`check_health` has a node scope (`get_node`, `list_pods_on_node`, `NotReady`/`Cordoned` findings);
`propose_change` refuses a node target. The Never list now says nodes are not changed at all, with the reasons.
No node was ever cordoned or drained on test (dry runs only). Suite on 3.12: 1280 passed, 11 skipped.

**Read-only nodes deployed to test and checked live (2026-11-25).** Merge into test `c3ada4a` (no conflicts);
images ari-k8s-agent-worker `2611251021-test`, ari-agent-api `2611251022-test`. New read-only live scenarios
`health_node` (the node an e2e-plain pod runs on, asked by its short name), `refuse_node_change` ("cordon node
...": no proposal, node unchanged) and `node_beside_workload` (a restart that also quotes the pod's node still
targets e2e-plain; the proposal is cancelled). Run: `rbac`, `health_statefulset`, `health_node` (resolved
ip-10-1-19-145, 31 pods), `node_beside_workload` passed at once. `health` failed only because `ari-k8s-e2e` held
the batch-1 fixtures alone (no e2e-crash/oom/badimage): the full fixtures.yaml was applied (and e2e-rollback put
back on its second revision, pause:3.9), after which `health` passed (crash, OOM and image findings). The first
`refuse_node_change` failed on its own check: that time the planner answered "cordon node ..." directly
("Cordoning a node is not one of the changes this agent can make"), with no propose_change step and so no
`refusal` artifact; the scenario now passes when no proposal is made, the task completes and the node is
unchanged. Its rerun went through propose_change, which refused with "This agent does not change nodes"; both
paths seen. Final: 6 scenarios, 0 failed (health and refuse_node_change on the rerun). The product-facing
capability list for PMs is a Claude Docs doc ("ARI Kubernetes agent: what you can ask"), test capabilities only
plus a Planned section.

## 2026-11-25 - A killed `verify` no longer loops back through `generate_change` (II-25741)

Ayush reported a 44-minute investigation on stg. The pipeline accounting
for that run (`01a1f5f3`, workflow
`oncall-ari-9eb16ca6a6a45216d0aab121acf2bb8a387006e3-0`) was:

```
   +5s   163s  generate_change  OK      {"edit": 3, "glob": 4, "grep": 12, "read": 15, "todowrite": 6}
 +168s   855s  verify           KILLED  opencode (ari-verify) timed out after 855s
+1023s    28s  generate_change  OK      {"invalid": 1}
+1051s   855s  verify           KILLED  opencode (ari-verify) timed out after 855s
+1906s    26s  generate_change  OK      {"invalid": 1}
+1932s   653s  verify           OK      passed, {"bash": 5}
+2585s     2s  propose_pr       OK
```

All three `generate_change` results name the same single file with the same
title, and the two after a kill made **one invalid tool call each and zero
`edit` calls** -- the diff that shipped was the one written at +5s. 1764s of
the 2594s run (68%) produced nothing.

**Cause.** `workflow.py` folded a raised `ActivityError` into
`{"status": "inconclusive"}` and the `on_failure` branch treated `"failed"`
and `"inconclusive"` identically, so a kill jumped back to
`generate_change`. `generate_change` then received, as its "previous attempt
failed verification with" text, only
`opencode (ari-verify) timed out after 855s (pid 16865) and was killed` --
no test output, nothing to act on.

That folding was added deliberately on 2026-09-21, to stop an
externally-cancelled `verify` from aborting the whole pipeline. The same
change removed the cause of those cancels (the build cache), but the folding
stayed and now catches our own deadline.

**Fix.** Two lines. The fold tags itself `"step_error": True`, and the
exhausted branch fires on that tag as well as on the attempt count, so a
killed step takes the path a spent loop already took. With verify's
`then: continue` that means straight to `propose_pr` with the change
labelled `verification: inconclusive` -- the 2026-09-21 intent (don't
discard finished work) without the retries.

A failure `verify` reports itself is untouched: `{"status": "failed"}`
carries real test output, and so does the `inconclusive` that
`capabilities/verify.py` returns when opencode printed no `RESULT:` line.
Both still loop back. Of six loop fires measured on stg over seven days,
four were exactly that and three of the four passed on retry -- the loop
earns its keep, so the fix discriminates rather than removes.

**Rate, measured 2026-11-20** over 62 `AriAgentWorkflow` executions
(2026-11-13 to 2026-11-20, all COMPLETED). 29 ran `verify`, 37 `verify`
activity runs in all. Killed at the deadline: 3 runs across 2 executions
(`01a1e42b`, 890s of 1673s wasted; `01a1f5f3` above). So roughly 3% of
executions, 7% of those that verify, about once every 3.5 days -- rare, but
deterministic amplification once hit.

**`timeout_seconds` 900 -> 1200.** The effective subprocess budget is
`timeout_seconds - _OPENCODE_DEADLINE_MARGIN_SECONDS`, so 855s, and the
observed durations cluster right under it: 855/855/855 killed, then 776,
734, 718, 653, 650, 648, 640 completed, then a gap to 516 and below. **10 of
37 runs (27%) land at 640s or above.** Both killed executions completed
`verify` on a later attempt in 734s and 653s, inside 1155s. Raising the
number alone has now been the response twice (480 -> 900 on 2026-10-10,
900 -> 1200 here); the loop-back fix is what stops the cost tripling.

**Tests.** `test_raised_activity_error_loops_via_on_failure_instead_of_aborting`
asserted the removed behaviour (4 verifies, 4 generate_changes) and is now
`test_a_killed_step_skips_the_on_failure_loop_and_ends_gracefully`.
`test_a_build_that_really_failed_still_stops_the_pipeline` gained
`calls["verify"] == 2`, and `test_a_verify_with_no_verdict_line_still_loops_back`
is new -- together they pin the two paths that must keep looping.

`test_the_on_failure_loop_stops_once_the_budget_is_spent` could not survive
as written: it spent a 200s budget across *several* loop passes, and a
killed step no longer makes passes. Measured directly, one kill leaves
`REMAIN=72.9` of 200s, because Temporal will not schedule a retry whose
backoff would run past `schedule_to_close` and ends the attempt at ~127s
instead. It is now `test_the_budget_stops_the_run_after_a_killed_step`: a
150s budget, so the single kill leaves 23s, below
`_MIN_USEFUL_STEP_SECONDS`, and the top-of-loop check names `propose_pr` as
the step that never got to run. Note `calls` there counts activity
*attempts*, not loop passes -- `verify` reads 8 with a 50-attempt retry
policy, which is why the loop-count assertion is on `generate_change`.

**Open, not changed here.** `verify`'s own `retry.max_attempts` is still 1,
so a transient kill (OOM at 2Gi, a lost worker) now gets no retry at all
rather than a useless one. If those should be retried, that policy is the
lever, not the `on_failure` loop.

**StatefulSet replica scaling built (2026-11-25, II-25740).** Next phase of the plan, kept inside
`scale_replicas` (no new action name): `workload_kinds`/`target_kinds` are Deployment and StatefulSet (a
DaemonSet is not scaled). A StatefulSet is written as a merge patch of `spec.replicas` on the StatefulSet
itself, with `patch statefulsets` from oncallari 0.3.15, so no chart change (the `statefulsets/scale`
subresource would have needed a new rule); a Deployment still goes through `deployments/scale`. Refused for a
StatefulSet: an HPA/KEDA ScaledObject that targets it (`governance.find_autoscaler` and `read.find_autoscaler`
now take the target kind; the refusal points at the autoscaler's own definition, since `set_autoscaler_bounds`
is Deployment-only), a controller `ownerReference` (an operator's CR would reset the count; new view field
`controller`), and a scale-down under `persistentVolumeClaimRetentionPolicy.whenScaled: Delete` (it would
delete PVCs, which the Never list forbids). Tier `medium` up, `high` down. Risks/notes name the pods by ordinal
(`ordinals_start`), the PVCs a scale-up creates from the volume claim templates or mounts again with old data
(medium risk; a PVC list read through the new `ActionSpec.plan_inputs` hook, propose side only, so an approval
never depends on it; `list_views` added to propose_change's tools), the PVCs a scale-down keeps, and not-ready
pods under OrderedReady (the controller waits for them). The approval re-checks count, autoscaler, controller,
retention policy and uid. Verified by `rollout.replicas_reached` (observed generation current, `spec.replicas`,
`status.replicas` and ready all at the target; `status.replicas` still counts a terminating pod) inside
`wait_workload_rollout` for a `{"kind": "replicas"}` target, not by `workload_rolled_out`, which would never
finish for a StatefulSet with a pending template update. Proposals now carry `workload_kind`/`workload` on
every scale; old Deployment proposals (only `deployment`, `snapshot.deployment_replicas`) still apply (test).
`_SCALE_DOWN_PDB` no longer says "ReplicaSet". Checked on test (read-only): e2e-sts status carries replicas,
readyReplicas, current/updateRevision; every StatefulSet on test has Retain/Retain and no controller owner;
storage class gp3 is the default. New e2e fixture `e2e-sts-pvc` (1 replica, 1Gi PVC template; `volumeClaimTemplates`
is immutable, so not added to e2e-sts) and live scenario `scale_statefulset` (1 -> 2 -> 1; checks the PVC
named in the proposal, tier high on the way down, PVC kept). Tests: `tests/test_k8s_scale_statefulset.py` (27,
including e2e-sts / e2e-sts-pvc resolving exactly despite the shared prefix). A 403 on the dry run now names the
missing rule only for the kinds that rule covers (`ActionSpec.rbac_rule_kinds` / `missing_rule`): before, a
Deployment restart, image change or scale that got a 403 would have blamed the statefulsets rule.

Checked live on test before any deploy (local code, kubeconfig; scratchpad probe): only the `e2e-sts-pvc`
object was applied (not the whole fixtures.yaml). The real plan read the real PVC list; the ServiceAccount's
server dry run (impersonated) was allowed and left replicas at 1. Scaled 1 -> 2 for real: the real
`wait_workload_rollout` returned `succeeded` after 64 s (no false `unschedulable` while the gp3 volume was
provisioned), PVC `data-e2e-sts-pvc-1` created. 2 -> 1: proposal tier high, the kept PVC named; `succeeded` after
65 s; the PVC stayed. A third proposal (1 -> 2, not applied) carried the medium "already exist" risk for
`data-e2e-sts-pvc-1`. The fixture is at 1 replica with both PVCs. Suite on 3.12: 1307 passed, 11 skipped. Not yet
deployed through the agent (live scenario `scale_statefulset` not run).

**`batch` decisions (2026-11-26, user).** Before building it, the StatefulSet scaling phase is committed,
merged into test and e2e-tested on its own (the two phases are not mixed). Batchable actions: `restart_rollout`,
`scale_replicas`, `set_image` only. Targets: only names the request writes out, capped; no label selector and no
"all Deployments in a namespace". Execution: one target at a time, each verified before the next, stop at the
first failure and report done / not done. Recorded in docs/K8S_AGENT_INTERFACE.md "Planned".

**StatefulSet scaling deployed to test and e2e-tested (2026-11-26).** Feature commit `178afbb`, merged into test
as `03f5811` (conflicts in README.md and docs/MEMORY.md only, both sides kept); images ari-k8s-agent-worker and
ari-agent-api `2611260237-test`. Run with `--allow-writes`: `rbac`, `scale_statefulset` (e2e-sts-pvc 1 -> 2
`succeeded` in 68 s, 2 -> 1 tier high `succeeded` in 68 s, PVC `data-e2e-sts-pvc-1` kept), and the Deployment
scale scenarios after the `scale_replicas` rewrite: `scale` (e2e-plain 2 -> 3, 65 s), `refuse_managed` (KEDA and
HPA refused), `refuse_zero`, `high_replicas` (critical, prefixed name), `drift`, `persist`. 8 scenarios, 0
failed. Fixtures back afterwards: e2e-plain 2, e2e-helm-labelled 1, e2e-sts-pvc 1 with both PVCs.

**No PVC deletes (2026-11-26, user).** Asked whether the agent could delete the PVCs a StatefulSet scale-down
leaves (a narrow `delete_pvc`: only ordinals past the replica count, not mounted, named in the request). Declined:
the agent runs no dangerous operation. Reasons given: gp3 on test has `reclaimPolicy: Delete`, so the EBS volume
and its data are gone for good; `delete persistentvolumeclaims` cannot be narrowed by name in RBAC. Recorded in
the Never list of docs/K8S_AGENT_INTERFACE.md. Also checked on test (server dry run, nothing written): shrinking
a PVC is refused by the API server ("field can not be less than status.capacity"), and EBS volumes only grow.


**Safety review of every capability (2026-11-26, user decisions).** Rule from the user: no operation that could
break a product environment. Recreate strategies are an environment choice made at deploy time (test/stg), so
not a concern here. To be removed (built, on test): `rollback`, `set_image`, `suspend_cronjob` /
`resume_cronjob`, StatefulSet scaling (`scale_replicas` back to Deployments only), restart of StatefulSets and
DaemonSets, deleting a StatefulSet's or DaemonSet's pod; `delete_pod` to refuse the only ready pod. Not to be
built: `batch`, `flux_reconcile` (patch on HelmReleases/Kustomizations cannot be narrowed to the annotation),
`resize_pod` for StatefulSet pods. Kept: Deployment scale, autoscaler bounds, Deployment CPU/memory, in-place
pod resize, Deployment restart, Deployment pod delete, pause/resume rollout, reads; `expand_pvc` stays planned
(costs money, does not break anything). New: protected namespaces (kube-system, flux-system, cert-manager,
vault, monitoring proposed) refused in code; the agent runs in `insightfinder` beside the services, so its own
workloads (and its approval path) are protected by name rather than by namespace. RBAC drops patch on
statefulsets/daemonsets/cronjobs. Plan and open questions in the session reply; nothing changed yet.
Follow-up decisions (same day): protected namespaces = kube-system, kube-public, kube-node-lease, flux-system,
cert-manager, vault, keda, traefik (not monitoring: Prometheus/Loki there often need fixing; not knative-*,
reloader). Protected workloads by name = the agent's own API/worker Deployments (always) plus its approval
path: insightfinder-mcp-service, insightfinder-mcp-service-worker, temporal-*, ari-coordinator. Both lists are
chart values (one source for the code check and a ValidatingAdmissionPolicy that denies the agent's
ServiceAccount those writes). pause/resume_rollout: first proposed for removal (worry: a Flux HelmRelease
upgrade might time out on a paused Deployment); the user asked for it to be verified first, so it stays until
decided (result below). VAP needs Kubernetes >= 1.30: test, stg and prod API servers report v1.37.3.

**Safety tightening built (2026-11-26, II-25740; uncommitted).** Per the decisions above.
- Removed: `actions/rollback.py`, `set_image.py`, `cronjob.py`; StatefulSet scaling (scale_replicas,
  base, governance, read, views, propose_change and tests reverted to their 72ac95d state); restart and
  pod delete of StatefulSets/DaemonSets; the intent gates and image helpers, `wait_workload_rollout`,
  `wait_cronjob_suspend`, `list_replicasets` and the rollback/image `moved_away` kind; scenarios
  restart_statefulset/daemonset, delete_sts_pod, rollback(_revision), set_image(_statefulset),
  scale_statefulset, suspend_resume_cronjob; fixtures e2e-rollback and e2e-sts-pvc (e2e-cron kept for
  `health_cronjob`). Kept: pause/resume (the user wants it verified first, see below).
- `propose_change` refuses any non-Deployment target before asking the model; `apply_approved_change` refuses
  a proposal whose target kind its action no longer takes (a StatefulSet restart made before the deploy).
- `delete_pod`: Deployment pods only; refused when no other pod is ready, at proposal and again at approval.
- New `tools/protection.py`: protected namespaces (default kube-system, kube-public, kube-node-lease,
  flux-system, cert-manager, vault, keda, traefik) and workloads (`ns/name`, trailing `*` = prefix; no default
  in code: names are installation-specific, and a test forbids hard-coded InsightFinder names in k8s_agent),
  from `K8S_AGENT_PROTECTED_NAMESPACES` / `_WORKLOADS`; checked in propose (refusal `protected: true`) and
  apply. A dry run denied by a ValidatingAdmissionPolicy is a refusal too.
- charts branch `II-25740-k8s-agent-protection` (from main, oncallari 0.3.17): RBAC drops patch on
  statefulsets/daemonsets/cronjobs; `ariK8sAgent.protection` values (namespaces; workloads where a bare name is
  in the release namespace; the agent's API and worker always added) feed the worker env and a new
  ValidatingAdmissionPolicy + binding (on by default; rendering fails without the v1 API). The local branch
  `II-25740-k8s-agent-node-actions` remains obsolete.
- Policy checked live on test with a probe copy (`ari-k8s-protected-probe`, rendered for release ari-k8s,
  deleted afterwards), as the worker's ServiceAccount with server dry runs: denied kube-system/coredns,
  insightfinder/ari-k8s-worker, insightfinder-mcp-service, a scale of temporal-frontend, delete and
  pods/resize of the worker's pod (resize through the API with impersonation: kubectl's GET of the
  subresource is itself refused by RBAC); allowed insightfinder-metricagentworker, e2e-plain (patch, scale,
  pod delete) and the e2e-keda ScaledObject. Confirmed afterwards that no probe annotation was written.
- New live scenarios: refuse_statefulset_change, refuse_protected_namespace, refuse_self, admission_policy;
  the `rbac` scenario now expects patch on statefulsets/daemonsets/cronjobs/PVCs and delete on PVCs denied.
- Suite on 3.12: 1235 passed, 11 skipped. Docs: K8S_AGENT_INTERFACE (actions, protection, Never, RBAC,
  cross-repo, change log), DEVELOPER_GUIDE, README, e2e README, agent card (meta.py), capabilities.yaml.
  Not yet deployed.

**Pause vs a Flux HelmRelease upgrade, checked on test (2026-11-26).** Temporary HelmRepository + HelmRelease
`e2e-podinfo` (podinfo 6.17.0) in ari-k8s-e2e, deleted afterwards. Installed, `kubectl rollout pause`, then the
HelmRelease values changed (ui.message v1 -> v2): the upgrade succeeded within seconds (Ready=True,
UpgradeSucceeded, history v2 deployed) and stayed so for 13 minutes with no failure, timeout or remediation;
Helm kept `spec.paused: true`; the Deployment's template had v2 but no pod was replaced (updatedReplicas 0,
condition DeploymentPaused). After `rollout resume` the new ReplicaSet rolled out (1/1 on v2 within a minute)
and the HelmRelease stayed Ready. The earlier worry (an upgrade timing out on a paused Deployment) does not
hold with helm-controller v1.6.3; the real effect is that Flux reports a version the pods do not run yet. The
pause proposal's risk now says so. Log: scratchpad pausecheck/run.log (not kept). Read-only check of the real
HelmReleases: drift detection is unset on all of them (test 33, stg 35, prod 59), so Helm does not put a
pause back; stg and prod run older helm-controllers (v1.3.0, v1.1.0) and most releases there have
`upgrade.remediation.retries: 3`, so the "upgrade succeeds while paused" result is verified for v1.6.3 with
default settings only, not for stg/prod.

**Retired fixtures deleted on test (2026-11-26, user left it to me).** `kubectl --context test -n ari-k8s-e2e
delete` of Deployment `e2e-rollback`, StatefulSet `e2e-sts-pvc` and PVCs `data-e2e-sts-pvc-0/1`; their PVs
(gp3, reclaimPolicy Delete) are gone too. The rest of `fixtures.yaml` is unchanged on the cluster.

**Admission policy optional for older clusters (2026-11-26).** The agent may be open-sourced and installed on
clusters without ValidatingAdmissionPolicy (Kubernetes < 1.30). Chart: `ariK8sAgent.protection.admissionPolicy`
is now `auto` (render when the API is served, else skip with a NOTES.txt warning), `true` (required; render
fails without the API) or `false`. Helper `insightfinder.ariK8sAgentAdmissionPolicy`. Checked with helm
template/install --dry-run=client: with the API auto/true render the policy and binding, false does not;
without the API auto renders nothing and prints the warning, true fails. The worker's own check runs either
way. Recommended: set `true` in test-fluxcd/eks-fluxcd (recorded in K8S_AGENT_INTERFACE.md). Plain `helm
template` without `--api-versions` does not report the API, so auto skips there; Flux and Argo CD pass the
cluster's API list.

**pause/resume_rollout removed (2026-11-26, user).** After the HelmRelease check above showed a pause does not
break a release, the user still removed it for its narrow value: once paused the agent has no next step
(rollback is gone), a pause holds back fixes too, and `kubectl rollout pause` is one command. Removed:
`actions/pause_rollout.py`, its intent gates (and the `_ZH_STATE_*` patterns), `wait_paused` and the `paused`
kind of `moved_away`, the `pause_resume` live scenario and the pause tests; docs, agent card and capability
descriptions updated; recorded in the "Never" list. Kept: the read-only `paused` field in views/queries and the
restart refusal for a paused Deployment. Remaining writes: scale_replicas, set_autoscaler_bounds, set_resources,
resize_pod, restart_rollout, delete_pod (Deployments only). Suite on 3.12: 1216 passed, 11 skipped.

**Two fixes from the automated security review of the commits (2026-11-26).**
- Chart policy: an autoscaler was judged by its target before the request only, so the agent's ServiceAccount
  could have pointed an HPA/ScaledObject at a protected Deployment. The policy now also checks the target after
  the request and denies any change to `spec.scaleTargetRef` (the agent only changes bounds). Probe copy on test
  again (deleted after): retargeting e2e-hpa and e2e-keda denied; max changes (3 -> 5, server dry run) still
  allowed; the earlier denials/allowances unchanged; nothing written.
- `delete_pod` approval: a pod delete proposed before 2026-11-26 for a StatefulSet's or DaemonSet's pod has
  target kind `Pod`, which the target-kind guard lets through; its drift check now refuses unless the pod's
  owner (and the proposal's `workload_kind`) is a Deployment. Test added. Suite on 3.12: 1217 passed, 11 skipped.

**Safety build e2e on test (2026-11-26, image `2611260419-test`, chart still 0.3.16).** 18 scenarios with
`--allow-writes`: 17 passed (health, health_statefulset, health_cronjob, health_node, refuse_managed,
refuse_zero, high_replicas, drift, persist, scale, keda_max, hpa_min, restart_deployment, refuse_node_change,
node_beside_workload, refuse_statefulset_change, refuse_protected_namespace). Fixtures back to e2e-plain 2,
e2e-keda 1/3, e2e-hpa 1/3. `delete_pod` failed: "delete pod e2e-plain-<hash>-<id> in namespace ari-k8s-e2e" came
back "Which workload to change is not clear; candidates: ari-k8s-e2e/ari-k8s-e2e". Cause in `find_workload`: a
workload named verbatim was looked for before a pod name, and the fixture Deployment `ari-k8s-e2e` (named like
its namespace; re-applied 2026-11-25, after the last delete_pod pass) matched the namespace in the prompt, so the
pod's name was never looked at. Fix: when every workload-name hit is only the prompt's namespace, a pod named
verbatim decides. Test added (fails without the fix). Suite on 3.12: 1218 passed, 11 skipped. Not yet verified
live (needs a new image); `rbac`, `refuse_self` and `admission_policy` wait for chart 0.3.17 with
`admissionPolicy: true` in test-fluxcd.

**Chart 0.3.17 on test (2026-11-26).** test-fluxcd `41cc16cd`: ari-k8s on oncallari 0.3.17 with
`ariK8sAgent.protection.admissionPolicy: true` (the HelmRepository index had to be refreshed before the release
found 0.3.17). Policy and binding `ari-k8s-protected` created; worker env carries both protection lists; the
ServiceAccount can no longer patch statefulsets. Live, image `2611260419-test`: `rbac`, `refuse_self` (worker
refused with `protected: true`), `admission_policy` (server dry runs as the SA: kube-system and the worker denied
by the policy, e2e-plain allowed) all passed. Still open: `delete_pod` rerun once the find_workload fix is deployed.

**delete_pod passes on the fixed build (2026-11-26).** Merge into test `80f1f62`; images ari-k8s-agent-worker and
ari-agent-api `2611260543-test`. `delete_pod` (67 s, replacement pod named, old uid gone; e2e-plain back to 2/2)
and `refuse_protected_namespace` passed. With the earlier runs every scenario of the safety build has passed on
test (21 of 21). Not covered live: in-place `resize_pod` (no scenario in the script; its write path was checked
on 2026-11-24 before the safety changes).
PM doc "ARI Kubernetes agent: what you can ask" (Claude Docs, rev 20) updated to match: rollback, image, pause
and CronJob rows removed; StatefulSet scaling note removed; delete pod never takes the only ready copy; "What it
does not do" lists the removed changes, the read-only kinds and the protected namespaces/services; Planned keeps
only disk growth.

**`resize_pod` live scenario (2026-11-26).** The live script had no in-place resize scenario (the 2026-11-24
check ran propose/apply locally against test, not through the deployed agent). Added `resize_pod`: one
e2e-plain pod, "resize pod <pod> in namespace ari-k8s-e2e in place: cpu limit 100m"; passes when the result is
`succeeded`, the pod uid is unchanged, spec and kubelet-reported cpu limit are 100m and restartCount did not
move; the pod is resized back with kubectl. Run on test against `2611260543-test`: passed in 67 s (tier low,
restarts 0->0); both e2e-plain pods back at 50m. tests/test_k8s_live_script.py: 59 passed.

## 2026-11-26 - expand_pvc groundwork: a Helm-owned PVC grown by hand breaks the release's next upgrade (II-25740)

**Checked on test** (helm-controller v1.6.3; temporary HelmRelease `e2e-pvchelm`, bjw-s app-template 5.3.0, one
Deployment mounting a 1Gi gp3 PVC rendered by the chart, in ari-k8s-e2e; removed afterwards, PVC and PV gone).
`kubectl patch pvc` 1Gi -> 2Gi: capacity 2Gi within seconds (EBS online expansion). Then an unrelated values
change (a Deployment annotation): the upgrade FAILED, `server-side apply failed ... PersistentVolumeClaim ... is
invalid: spec.resources.requests.storage: Forbidden: field can not be less than status.capacity`; the release
went `Stalled=True RetriesExceeded` (revision 2 failed), although the Deployment change itself landed. Raising
`persistence.data.size` to 2Gi in the values recovered it (revision 3 deployed). So a Helm-rendered PVC may only
be grown through its chart values (Git); growing it in the cluster stalls every later upgrade of that release
until Git catches up. A Kustomization-applied PVC fails the same way on its next apply (server-side apply of the
smaller size; reasoned, not run). PVCs a StatefulSet's volumeClaimTemplates created carry no Helm/Flux
ownership (test: redis, rabbitmq, loki, vault data) and are not re-applied by Helm or Flux.
Not checked: stg (helm-controller v1.3.0) and prod (v1.1.0); older Helm uses a three-way merge patch rather than
server-side apply, which also sends the chart's smaller size.

**The StatefulSet case, run (same day).** Temporary HelmRelease `e2e-stshelm` (app-template 5.3.0 as a
StatefulSet with a 1Gi `data` claim template; removed afterwards, PVC and PV deleted). The PVC
`data-e2e-stshelm-0` carries only the chart's template labels (no Helm/Flux marker, no ownerReferences). Grown
by hand 1Gi -> 2Gi, then an unrelated values change: upgrade succeeded (v2), StatefulSet template still 1Gi, PVC
still 2Gi. Read-only census (`kubectl get pvc -A`): test, stg and prod have claim-template PVCs without markers
(rabbitmq, kafka, redis, valkey, loki, alertmanager, temporal-stg-postgres) and Helm/Flux-rendered PVCs (ari-*
task stores and caches, grafana, prometheus-server, modelserving) plus Kustomization ones (jaeger-badger-data,
openvpn-pvc). Decision for `expand_pvc`: fail closed - only a PVC that a StatefulSet's volumeClaimTemplates
created (name `<template>-<statefulset>-<ordinal>` of an existing StatefulSet, no Helm/Flux/Argo marker, no
other owner) is grown; everything else is refused with "change the size in Git".

**`expand_pvc` built (2026-11-26, last II-25740 phase; uncommitted).**
- Action `actions/expand_pvc.py`, grow only. Target `PersistentVolumeClaim`; fields `pvc`, `pvc_uid`, `storage`,
  `workload_kind`/`workload` (the StatefulSet). Eligible only: a StatefulSet claim-template PVC (name
  `<template>-<sts>-<ordinal>`), no Helm/Flux/Argo label, annotation or field manager, no other owner, StatefulSet
  and namespace not protected, StorageClass `allowVolumeExpansion`, Bound, not resizing. Size read by code
  (`policy.requested_storage`: unit required; "by/add N" refused; several sizes need one "to" target
  and the rest "from"). Cap max(2x capacity, capacity + 50Gi). Tier high; EBS 6-hour note; note that the
  StatefulSet template keeps its size. Verified by `rollout.wait_pvc_expanded` (`succeeded` /
  `resize_pending` / `resize_failed` / `pvc_replaced`).
- `find_workload`: a disk-size request (`policy.asks_disk_size_change`) naming a PVC verbatim resolves to
  `{"scope": "pvc", ...}` before workloads (the prometheus-server Deployment/PVC collision); a health question
  about the same name stays with the Deployment. `stepkit.resolved_target` maps the kind to scope `pvc`
  (check_health treats it as the namespace). `propose_change` plans a PVC without the model
  (`_propose_pvc`); its tail is now `_proposal(...)`, shared. A disk request about a StatefulSet is refused
  with its PVC names.
- New reads `list_pvcs`, `get_pvc` (`views.pvc_change_view`), `get_storageclass`, `list_statefulsets`; tool
  `wait_pvc_expanded`. Agent card, planner text, capability descriptions, interface doc, README, guide, e2e
  README updated.
- Charts branch `II-25740-k8s-agent-expand-pvc` (from main, no upstream), oncallari 0.3.19 (0.3.18 was taken
  by II-25793): RBAC `patch` on persistentvolumeclaims; the admission policy also matches PVCs and denies a
  write to a Helm/Flux/Argo-marked PVC and to a PVC named `<anything>-<protected workload>-<n>`.
  `helm lint` clean. Probe on test (temporary copy of the policy bound to a temporary ServiceAccount
  `ari-k8s-e2e/vap-probe` with patch on PVCs; all removed after; annotation patches, server dry run only):
  denied vault/data-vault-0, monitoring/prometheus-server (Helm), monitoring/jaeger-badger-data (Kustomization),
  insightfinder/ari-k8s-task-store, insightfinder/redis-data-redis-cluster-0 and valkey-data-valkey-primary-0
  (probe-only protected patterns `redis-cluster`, `valkey-*`); allowed data-rabbitmq-0, storage-loki-0,
  ashvat-test redis PVC. Which rule produced each denial message was not captured.
- Live script: scenarios `expand_pvc` (recreates data-e2e-disk-0 at 1Gi first), `refuse_pvc_shrink`,
  `refuse_pvc_helm`; `admission_policy` also checks a Helm-rendered PVC (denied) and data-e2e-disk-0
  (allowed); RBAC lists updated. Fixture StatefulSet `e2e-disk` (1 replica, `data` 1Gi) added to fixtures.yaml
  and applied on test.
- Review fixes the same day: (1) the PVC shortcut now needs a disk word within 12 characters of the PVC's name
  ("pvc X", "the disk of X", "this pvc X") and no CPU/memory/replica/limit/ephemeral-storage/disk-pressure words in
  the request, so "increase the memory limit of grafana to 2Gi, its volume is slow" stays with the Deployment
  (charts name Deployment and PVC alike: prometheus-server, grafana, ari-coordinator, modelserving). (2) Also
  refused: a PVC with `kubectl.kubernetes.io/last-applied-configuration` (kubectl apply; a StatefulSet's own PVCs
  never carry it) and a PVC whose StatefulSet has an owner (an operator may reconcile its PVCs). Read-only check
  of `get sts -A` on test, stg, prod: no StatefulSet with a claim template has an owner today.
- Verified: suite on 3.12: 1284 passed, 11 skipped (new tests/test_k8s_expand_pvc.py, 60); a local run against test with my kubeconfig (find_workload +
  propose_change, real reads and server dry runs, no model): data-e2e-disk-0 1Gi -> 2Gi proposed (high, dry run
  ok); prometheus-server refused (Flux HelmRelease monitoring/prometheus), jaeger-badger-data refused
  (Kustomization apps), data-vault-0 refused (protected namespace), shrink and 100Gi (cap 51Gi) refused; a
  request for redis-data-redis-cluster-0 -> 10Gi was proposed (dry run only; size still 8Gi after).
  Not yet: the deployed agent (needs merge, image, chart 0.3.19).

**`expand_pvc` accepts an amount to add (2026-11-26, user).** The user asked why "add 10Gi" was refused; the refusal
was my own caution, not needed. Now "by/add/+/increase by/add another N" is read as relative (`requested_storage(...)["relative"]`):
the plan adds it to `status.capacity` at proposal time, writes that size (`_quantity`: 30Gi, 1536Mi, or bytes),
and shows `requested.computed` ("10Gi + 10Gi = 20Gi"); a retried or late approval sets the same size, never adds
again (drift refuses if the size changed meanwhile). A size to reach and an amount to add in one request are
refused; "increase to 100Gi" is a size to reach. Cap and grow-only unchanged. "add" now counts as asking for a size
change. Suite on 3.12: 1295 passed, 11 skipped. Local run against test (dry run only): "by 1Gi" -> 1Gi to 2Gi,
"increase by 512Mi" -> 1Gi to 1536Mi; the PVC still 1Gi.

**EBS limit corrected (2026-11-26).** The proposal's EBS note said "one change about every 6 hours"; that was an old
rule. AWS docs now (ebs-modify-volume.html, Considerations; re:Post "VolumeModificationRateExceeded"): a size
increase is usable once the modification reaches `optimizing` (seconds); the next modification of the same
volume needs the previous one `completed` (optimizing can take minutes to 24 h+, scaling with size), and at most
four modifications per volume in a rolling 24 hours. The note now says that.

**Audit of AWS/EKS claims against current AWS docs and the clusters (2026-11-26, user asked after the EBS
6-hour mistake).** Read-only `kubectl` on test, stg, prod, eu, prod-standby, prod-monitoring; AWS docs via the
AWS documentation search.
- EBS (docs: ebs-modify-volume.html, re:Post VolumeModificationRateExceeded and "stuck in optimizing"): size
  usable once `optimizing` (seconds); the filesystem can be extended without waiting; next change after
  `completed`; 4 per rolling 24 h. The proposal's note matches now. Online expansion with the CSI driver also
  seen live on test (1Gi -> 2Gi with the pod running).
- Fixed: the EBS note was shown only for provisioner `ebs.csi.aws.com`; eu's gp3 and every cluster's gp2 use the
  in-tree name `kubernetes.io/aws-ebs` (migrated to the CSI driver, still EBS). Now both. Test added.
- Fixed wording: Cluster Autoscaler scale-up failures were called "most often an EC2 quota"; with mostly spot
  node groups (test mng-spot 8 of 9 nodes, stg 38 of 53, prod 42 of 68) missing instance capacity is as likely,
  so the text says both (capacity.py, rollout.py). "Every EKS cluster has CA" softened: prod-monitoring has none.
- resize_pod's comment named prod 1.34 / eu 1.33; now generic. Live versions: test, stg, prod 1.37.3 (user),
  prod-standby 1.35.9, prod-monitoring 1.34.12, eu 1.33.13 (so in-place resize is refused on eu and
  prod-monitoring by the 1.35 floor, as intended).
- Found, not changed: the agent parses `cluster-autoscaler-status` only in the YAML format newer CA writes. test
  (CA v1.36.1) and prod-standby (v1.35.0) write it; stg (v1.25.0), prod (v1.27.3) and eu (v1.26.2) write the old
  free-text format, so there the capacity outlook says "Cluster Autoscaler state unknown" (an info risk; no
  backoff or max-size warnings). Known since the parser was written ("older ones a free-text block ... reported
  as unrecognised"), but not that stg/prod are on it.
Suite on 3.12: 1296 passed, 11 skipped.

**Older Cluster Autoscaler status read too (2026-11-26, user).** `capacity.parse_ca_status` falls back to
`_parse_ca_text` for the free-text format CA 1.25-1.27 writes (stg, prod, eu): node group name, min/max size,
cloudProviderTarget, registered, health, scale-up state (`Backoff` counts as backoff; this format has no error
code or message, so the warning says "no detail"), and the cluster-wide scale-up state. A group missing its sizes
makes the whole status "could not be read completely" rather than half-read. Checked on the live texts
(`kubectl get cm cluster-autoscaler-status`, read only): stg 11 groups, prod 12, eu 7, every group with sizes
(e.g. prod webapp 7/15/60, stg webapp 1/8/8 at max). The live texts show only Healthy/NoActivity, so the Backoff
line in the test fixture follows the format, not an observed backoff. Suite on 3.12: 1298 passed, 11 skipped.

**Security review of the expand_pvc commits (2026-11-26), two fixes, one accepted.**
- Chart (oncallari 0.3.20, charts branch `II-25740-k8s-agent-pvc-grow-only`; 0.3.19 was merged as PR #115 before this fix): `patch` on PVCs let the ServiceAccount change any PVC field the API
  allows: labels, annotations, finalizers (dropping `kubernetes.io/pvc-protection`), ownerReferences (a bogus
  owner gets the PVC garbage-collected, and with reclaimPolicy Delete its volume) or volumeAttributesClassName.
  The admission policy now allows a PVC UPDATE only when the storage request grows (CEL `quantity(...)
  .isGreaterThan`) and labels, annotations, ownerReferences, finalizers, volumeAttributesClassName and limits are
  unchanged. Probe on test (temporary policy copy + ServiceAccount, server dry runs, removed after): 1Gi -> 2Gi
  and -> 1536Mi allowed; same size, annotation, label, grow + label, finalizers cleared, ownerReference added
  denied with that message; vault and prometheus-server still denied by their own rules. The live
  `admission_policy` scenario now dry-runs a larger size (allowed) and an annotation (denied).
- Code: a PVC name can fit two StatefulSets (`data-a-b-0`: template `data` of `a-b`, or `data-a` of `b`); the
  first match was taken, possibly the unprotected one. Now every match is collected and more than one is refused.
  Test added. Suite on 3.12: 1299 passed, 11 skipped.
- Accepted, not changed: the policy finds a protected StatefulSet's PVCs by name pattern only; a PVC of a
  protected workload that is neither claim-template-named nor Helm/Flux/Argo-marked passes the policy. The
  agent's code refuses it (it grows only claim-template PVCs), and with the grow-only rule the most any allowed
  PVC write can do is make a disk larger.


**expand_pvc live on test (2026-11-26).** test-fluxcd moved ari-k8s from oncallari 0.3.17 to 0.3.20 (0.3.19
skipped); HelmRelease reports `Helm upgrade succeeded ... oncallari@0.3.20`; ClusterRole `ari-k8s` has `patch` on
`persistentvolumeclaims`; policy `ari-k8s-protected` carries the three PVC rules. Images
`ari-k8s-agent-worker` / `ari-agent-api` `2611260734-test` (from merge `b0509a8`; `expand_pvc.py` with
`ambiguous_owners` and `capacity._parse_ca_text` present in the worker). Live script, `--allow-writes`:
- `rbac`, `admission_policy` (Helm-rendered PVC `ari-coordinator` denied, `data-e2e-disk-0` grow allowed,
  annotation denied), `expand_pvc` (1Gi -> 2Gi, status succeeded, 64s), `refuse_pvc_shrink`, `refuse_pvc_helm`,
  `delete_pod`, `resize_pod`: 7 passed.
- Regression: health (namespace/StatefulSet/CronJob/node/cluster), refuse_managed, refuse_zero, high_replicas,
  drift, persist, scale, keda_max, hpa_min, restart_deployment, refuse_node_change, node_beside_workload,
  refuse_statefulset_change, refuse_protected_namespace, refuse_self, ambiguous: 20 passed.
Not run live: the text-format Cluster Autoscaler status (test runs CA 1.36, YAML format); covered by unit tests
and the read-only parse of the stg/prod/eu texts above. `data-e2e-disk-0` is left at 2Gi (the scenario recreates
it at 1Gi on its next run).


## 2026-11-26 - II-25740 branch review: fixes, and approvals that arrive late

Full review of the branch against `origin/main` (code-review pass plus a manual read of the write path, RBAC
three ways: code, docs/examples/k8s-rbac.yaml, oncallari 0.3.20). Write path held: target kind and protection
re-checked at approval, `patch_workload` only on `apply_approved_change`, RBAC identical in all three. Fixed:

- **Intent gates.** `asks_restart` / `asks_delete_pod` took health reports and questions as requests
  ("the pod restarted many times, please check" passed both; "why does it restart?", "rollout restart failed" passed restart). The
  verbs now exclude `restart failed/failing/errors`, restarted many/several/N times, restart failed/cannot restart; the words right
  before the verb are checked for negations and for reports or questions (`why`, `does it`, keeps, repeatedly, is/currently;
  "restart now" still counts; a question word followed by "and"/"then"/a comma before the verb
  does not count: "check why it fails and restart checkout" is a request). The delete-pod patterns are split per word order so the check
  looks before the verb itself: "don't delete this pod checkout-1" used to count as a request.
- **PVC names in the disk check.** `asks_disk_size_change(prompt, names)` leaves the PVC names and namespaces out
  (namespace `memory-db` had the same problem) before looking
  for cpu/memory/replicas/limit words: `redis-data-redis-replicas-0` (Bitnami Redis) could never be grown. None
  of the PVC names on test/stg/prod hit it (checked read-only). find_workload lists PVCs once a disk word
  appears (a failed list only skips the PVC match), then judges without their names.
- **expand_pvc write carries the PVC's uid** (`metadata.uid` in the merge patch). Checked on test with server
  dry runs as `system:serviceaccount:insightfinder:ari-k8s` on `data-e2e-disk-0`: matching uid allowed through
  RBAC and the admission policy, a different uid answered 422 `metadata.uid ... field is immutable`; nothing
  written (still 2Gi).
- `wait_pvc_expanded`: a `ControllerResizeError` / `NodeResizeError` at the end of the wait is named in the
  `resize_pending` detail (the resizer retries; EBS waits out its modification cooldown) instead of "it grows
  on its own".
- find_workload lists nodes only after no single workload settled the request, and a failed node list only
  loses the node match.
- expand_pvc on a chart whose ServiceAccount cannot read StatefulSets/StorageClasses (older than 0.3.14) is a
  refusal naming the rule, not a raw 403.
- Removed what only the dropped actions used: `create` verb, `Kube.create`, JSON patch, the async
  `build_operations` hook, the fake's RFC 6902 support and their tests; non-Deployment branches in
  restart_rollout/delete_pod. Stale comments (rollback, StatefulSet pod names, CronJob suspend) and
  DEVELOPER_GUIDE's "rolled-back image" fixed. `resize_pod.plan`'s local `policy` renamed (it shadowed the
  module). Test files renamed to what they hold now: `test_k8s_cronjob_read_only.py`,
  `test_k8s_nodes_read_only.py` (plain `mv`, not staged). Sync tests no longer carry the module asyncio mark.

**Late approvals (user question).** An approval can arrive hours later; image automation, a Helm upgrade or a
person may have moved the target. What each action already compared: replicas, the container's whole
resources dict, autoscaler identity/bounds/generation, restartedAt/paused/strategy, pod uid and siblings'
readiness, PVC uid/requested size/eligibility. Added:
- Deployment uid in every Deployment action's snapshot (`deployment_uid`): deleted and made again is refused.
- restart_rollout snapshots the Deployment's `deployment.kubernetes.io/revision` (new `revision` in the
  Deployment view): a rollout since the proposal already replaced the pods, so the restart is refused. Its own
  retried write still verifies (the write moves restartedAt, so `at_target` holds).
- expand_pvc re-checks at approval that the PVC is Bound and its StorageClass still allows expansion.
- A scale-up is refused when its containers' CPU/memory changed since the proposal (its estimate of where the
  new pods fit was made from the old requests); a scale-down does not depend on them and still applies.
- `options.proposal_max_age_hours` (default 24, read from the approving request; 0 off): an older proposal is
  refused before any write, but a retry whose earlier attempt already wrote still verifies. The on-call path
  (mcp-service) closes its approval window after 25 minutes anyway; this covers chat and direct A2A callers.
- An already-applied result lists `applied.changed_since_proposal` (the drift found).
Deliberately still not compared: the Deployment's generation/image for scale and resources changes (image
automation bumps it several times an hour, see 2026-10-13), and the cluster's free capacity (nodes come and go;
a scale-up that no longer fits shows as `unschedulable` at verification).

Verified: suite on Python 3.12, 1332 passed, 11 skipped, 2 failed — `test_a2a_agent_card` and
`test_a2a_executor`, which fail the same way on `origin/main` and pass alone (test-order leak, not this branch).
Not run: the live e2e script (needs a merge into test and a deploy). Docs: K8S_AGENT_INTERFACE.md (request
option, refusal list, change log), DEVELOPER_GUIDE.md. Open, other repo: insightfinder-mcp-service still lists
only three action names in `KUBERNETES_CHANGE_ACTIONS` and maps none of the new statuses.

**Review fixes live on test (2026-11-26).** Merge into test `1cf2786`; images ari-k8s-agent-worker and
ari-agent-api `2611260856-test` (`proposal_max_age_hours` present in the worker). Live script, `--allow-writes`:
`rbac`, `restart_deployment` (59 s), `delete_pod` (63 s), `expand_pvc` (1Gi -> 2Gi, 57 s, the patch now carrying
the PVC's uid), `drift`, `node_beside_workload`, `scale` (2 -> 3, 63 s), `gate_stale`, `refuse_pvc_shrink`:
9 passed. Fixtures afterwards: e2e-plain 2/2 ready, data-e2e-disk-0 at 2Gi (recreated at 1Gi on the next
`expand_pvc` run). Not exercised live: the new late-approval refusals (revision moved, scale-up after a
resources change, max age) and the new intent-gate phrasings; unit tests only.

**Lowering CPU/memory; ingress-nginx and istio-system protected (2026-11-26, II-25740, uncommitted).** From a
second capability review with the user. Why: a failed rollout or resize is only reported (`rollout_failed`,
`new_pods_failing`), never undone, and nothing compared a lowered value with what the container uses; prod's
`insightfinder` namespace has 61 of 119 Deployments on Recreate and 81 with one replica (read-only `kubectl`,
2026-11-26), where a memory limit below usage leaves nothing running. User decisions:
- `set_resources` and `resize_pod` (shared `decrease_check` in `actions/set_resources.py`): a memory request or
  limit is lowered only to at least 1.2 x the container's current usage from metrics.k8s.io
  (`policy.DECREASE_USAGE_MARGIN`; the busiest of the Deployment's pods, or the resized pod's own); no sample
  (metrics-server missing, pods crash-looping) refuses the decrease. A decrease is also a limit where there was
  none, or a request below the limit it defaulted to. Any decrease, CPU included, is a `high` risk showing the
  usage. The approval re-reads usage (`drift`: "usage changed: ..."). Raises need no metrics.
- `set_resources` on a Recreate Deployment is `high`, as `restart_rollout` already was (revisits the earlier
  "Recreate is not a concern here" for this action only).
- Protected namespaces add ingress-nginx and istio-system (code defaults and oncallari 0.3.21 values; charts
  branch `II-25740-k8s-agent-protect-ingress`, uncommitted). Not openvpn (user), not kserve or metrics-server.
  The test cluster has neither namespace; stg and prod have both.
- Live versions read the same day: test 1.36.5, stg 1.35.9, prod 1.34.12, prod-standby 1.35.9, prod-monitoring
  1.34.12, eu 1.33.13 (the 1.37.3 noted above for test/stg/prod is not what the API servers report), so
  `resize_pod` is refused on prod and eu by its 1.35 floor.
Verified: suite on Python 3.12, 1353 passed, 11 skipped (17 new in `tests/test_k8s_resource_decrease.py`, two in
`test_k8s_protection.py`; two resize tests now give their pod a limit so they still test a raise). Margin
mutated to 0.5: the two refusal tests fail. Local proposal run against the test API (real reads, server dry runs,
scripted model; generation unchanged): `insightfinder-dailyreportworker` (usage 1123Mi) request 1Gi refused
("lowest 1348Mi"), limit 3500Mi -> 3000Mi high with the Recreate risk, 4Gi high (Recreate); new fixture
`e2e-memuse` (~104Mi) 110Mi refused, 200Mi high, 300Mi medium. oncallari 0.3.21 `helm lint` and `helm template`:
both namespaces reach the worker env and the admission policy. New live scenarios `refuse_memory_decrease`,
`memory_decrease_high` (fixture applied on test). Not run: the live script against a deployed build (needs
commit, merge into test, deploy, and chart 0.3.21 released + test-fluxcd bumped).

**Memory decrease guard and protected ingress namespaces live on test (2026-11-26).** Merge into test `6e028e1`;
images ari-k8s-agent-worker and ari-agent-api `2611261023-test`; oncallari 0.3.21 via test-fluxcd (the
HelmRepository's cached index did not list 0.3.21 yet: `flux reconcile source helm ari-k8s -n insightfinder` on
test, then the release applied). Worker env and the `ari-k8s-protected` admission policy both list ingress-nginx
and istio-system. Live script, `--allow-writes`, 15 scenarios: `refuse_memory_decrease` (110Mi refused, usage
104Mi), `memory_decrease_high` (256Mi -> 200Mi proposed high with the usage, cancelled), `rbac`, `refuse_limit`,
`clamp`, `clamp_sidecar`, `refuse_protected_namespace`, `refuse_self`, `admission_policy`, `drift`, `scale`,
`fix_stuck`, `slow_start` (384 s), `resize_pod`, `gate_stale`: all passed (`refuse_memory_decrease` first failed
with "connection refused", the port-forward not up yet; passed on a rerun). Fixtures restored afterwards
(e2e-slow 64Mi, e2e-memhungry 32Mi, e2e-plain 2 replicas). Not run this round: the other 38 scenarios (reads,
restart, delete_pod, expand_pvc, autoscaler bounds, the remaining gates, worker/API restarts), unchanged paths.

**Late approvals live; full e2e on fresh fixtures (2026-11-26).** Four live scenarios for the approval-time
refusals that were unit-only (`scripts/k8s_agent_live_test.py`, section "approvals that arrive late"). Each
proposes, changes what one check compares, then approves; it passes only if nothing is written and the worker's
log holds that check's `RuntimeError: apply_approved_change: ...` for the task id (the reason otherwise reaches
the task only through the LLM-written summary). They need `ARI_WORKER_DEPLOYMENT`. `_send_approval` /
`_approval_after` take request options.
- `late_restart_after_rollout`: a template annotation `ari-e2e/late-approval` rolls e2e-plain (revision 10 -> 11)
  before a restart is approved -> "a rollout since the proposal already replaced its pods". Annotation removed.
- `late_scale_after_resources`: e2e-plain memory limit 32Mi -> 48Mi before a scale-up is approved -> "its
  containers' CPU/memory changed". Both fields put back.
- `late_too_old`: approved 15 s later with `options.proposal_max_age_hours=0.002` -> too old. The message reads
  "made 0.0 hours ago, more than the 0.002 hours" (one decimal); harmless at the 24 h default, not changed.
- `late_memory_usage`: e2e-memuse 256Mi -> 200Mi proposed at ~104Mi usage; a second process in the pod
  (`kubectl exec`, 80Mi) brings usage to 188Mi -> "usage changed: ... below 1.2 x ...". Process killed afterwards.
(The list of checks still unit-only that stood here is superseded by the next entry: all are now live.)

Full run, test, images `2611261053-test` (image automation moved them from `2611261023-test` before the run; the
k8s agent code is the same): namespace `ari-k8s-e2e` deleted and re-applied from `fixtures.yaml` (every live
object was a fixture or generated from one), preconditions checked (Deployments Available, PVC Bound,
e2e-memhungry ProgressDeadlineExceeded, e2e-memuse sample 103Mi). `--allow-writes`, all 57 scenarios: 57 passed,
no reruns, about 50 minutes. Fixtures afterwards as in `fixtures.yaml`, except data-e2e-disk-0 at 2Gi (recreated
at 1Gi by the next `expand_pvc`) and e2e-plain's restartedAt.

**Every approval-time check live (2026-11-26, user: "all of them, nothing left out").** 26 more `late_*`
scenarios, 30 in all, one per check that `apply_approved_change` and the actions' `drift` run, read from the
code (`actions/*.py` `drift`, `base.py`, `apply_approved_change.py`). Same pattern (propose, change, approve, the
worker's log must hold that check's refusal, nothing written):
- Deployments: recreated from its own manifest (scale and restart both refused, new uid); an HPA added; e2e-hpa's
  HPA deleted, or its max changed; e2e-keda's ScaledObject min changed; the CPU limit changed under a memory
  change; plus the earlier scale-after-resources, too-old and usage-changed.
- Restarts: another rollout, `kubectl rollout restart`, paused, strategy Recreate.
- Pod deletes: pod deleted by hand / held terminating by a finalizer -> the approval completed as
  `already_at_target` (`at_target` is "the pod is gone or going"); changed the same day, see the next entry; pod
  orphaned from its ReplicaSet -> refused (bare pod); Deployment scaled to that one pod (pod-deletion-cost) ->
  refused (no other ready pod).
- Pod resizes: pod deleted; pod resized by hand; usage raised (e2e-memuse, which now has
  `resizePolicy memory: RestartContainer` in fixtures.yaml, because resize_pod refuses memory under NotRequired).
- PVC growth: deleted, then recreated (two proposals: "no longer exists", "replaced (new uid)"); left Terminating;
  grown by hand to 1536Mi; Helm annotations added; an extra owner (ConfigMap); its StatefulSet given a controlling
  owner (ConfigMap as the operator); a second StatefulSet `disk` with template `data-e2e` (same PVC name, ambiguous);
  the StatefulSet deleted with `--cascade=orphan`; the fixtures' own StorageClass `ari-k8s-e2e-expand` (new,
  cluster-scoped, with new StatefulSet `e2e-vol`) set to no expansion, or deleted.
- `late_protected`: the worker's `K8S_AGENT_PROTECTED_WORKLOADS` extended with ari-k8s-e2e/e2e-plain and
  ari-k8s-e2e/e2e-disk via `kubectl set env` (worker restarts), both approvals refused, original value put back
  (read back afterwards: identical). The only scenario that changes the agent's own configuration.
Not reachable on any cluster, so not live (listed in the script's section comment): a proposal for a kind this
build no longer changes (only an older build made those), a Bound PVC turning unbound (PV protection), a pod's
resizePolicy changing (immutable: the API server answered "only cpu and memory resources are mutable"), in-place
resize becoming unavailable (needs a downgrade). Deployment pods are never replaced under the same name.

Run on test (images `2611261053-test`): 29 of 30 passed first time. `late_resize_pod_usage` failed on the
fixture (NotRequired, above); after the fixture change it first failed again because metrics-server still showed
the previous scenario's 187Mi, so the memory hold now waits for the usage to fall back under 130Mi after it ends;
then `late_memory_usage`, `late_resize_pod_usage`, `refuse_memory_decrease` passed back to back, and
`memory_decrease_high` on the new pod. Fixtures checked afterwards: no leftover HPA, ConfigMap, StatefulSet `disk`,
orphan pod, finalizer, owner reference or annotation; data-e2e-disk-0 at 1Gi; StorageClass expandable.
Wording seen in the refusals (agent text, not changed): PVC eligibility and protection refusals at approval reuse
their proposal-time sentence ("nothing was proposed", "Nothing was proposed; use kubectl..."), followed by
"Nothing was changed"; the too-old one says "0.0 hours ago" for sub-6-minute ages. `tests/test_k8s_live_script.py`
gains fixture checks (68 passed). README: the late-approval list, the StorageClass in scope and cleanup.

**A pod someone else deleted is not reported as deleted; refusals are not retried (2026-11-26, user).** The user,
on `late_delete_pod_gone`: if the pod is already gone, the agent could not delete it, so that is not a success.
Why it was a success: `apply_approved_change` treats "drift, but the target already holds the approved result" as
an earlier attempt of its own (the worker lost after the write), so a retry verifies instead of refusing; for a
delete, "the pod is gone" cannot tell whose delete it was. Changes:
- `StepContext.attempt` (common, from `activity.info().attempt`; None outside an activity) and
  `common.capabilities_base.StepRefused` (a `RuntimeError`), which `execute_step` turns into a non-retryable
  `ApplicationError` (type `StepRefused`, same message). Every `apply_approved_change` refusal raises it. Before,
  each refusal ran twice (worker logs showed attempt 1 and 2), and the second look 10 s later could act on a
  state the first ruled out (e.g. `no other pod ... is ready now`, a sibling ready again by then). Other errors
  stay retryable (a read timeout).
- Every action (user, after the pod delete: change the other actions by the same rule): on attempt 1, a target already holding
  the approved result (pod gone or terminating, replicas, resources, bounds, pod resources, PVC size) is refused
  with the drift text plus "; it already holds what was approved, done by someone else, not this agent"; from
  attempt 2 on it still counts as done (`already_at_target`). A 404/409 from the write itself on attempt 1 is
  refused too ("had already been changed by someone else when this agent's write reached the API"). Residual:
  attempt 1 fails for another reason (a read timeout) before writing and someone makes the change in the 10 s
  before attempt 2 -> reported done. Restart has no such case (its restartedAt is the proposal's own).
- Too-old refusal: `_duration` ("7 seconds", "10 minutes", "24 hours", "25.5 hours", "3 days") instead of
  "0.0 hours" / "0.002 hours" (user: looked odd).
- Live script: `_refusals_in` reads a refusal line of any exception class (the new traceback ends in
  `...StepRefused: apply_approved_change: ...` then `temporalio.exceptions.ApplicationError: StepRefused: ...`);
  `late_delete_pod_gone` now expects both refusals; new `late_delete_pod_retry` kills the worker right after the
  agent's own delete and expects `already_at_target` from the retry.
Live script: `late_already_scaled`, `_resources`, `_bounds`, `_resized`, `_grown` (kubectl sets exactly the
proposed value before the approval; refusal expected). Tests: unit (pod gone / terminating / 404 race on
attempt 1, retry on attempt 2; scale, resources, KEDA bounds, resize, PVC size done by someone else; durations), `test_activities.py` (attempt passed, StepRefused non-retryable, other errors retryable),
`test_k8s_workflow.py` through the real Temporal worker (a refusal runs once; a RuntimeError runs twice; a pod
deleted before the approval -> failed, drift checked once, nothing deleted). Mutations (delete counting others'
pods as done; `non_retryable=False`): the new tests no longer pass (they hang in verification waiting for a
replacement). Suite on 3.12: 1471 passed, 11 skipped, 2 failed (`test_a2a_agent_card`, `test_a2a_executor`: the
same 2 fail on HEAD without these changes and pass alone; test order).
Docs: K8S_AGENT_INTERFACE.md (delete_pod status, change log), the e2e README.
Not verified live yet: needs commit, merge into test, push and deploy, then the live script.

**Live on test: approvals done by someone else refused; full run, 89 scenarios (2026-11-27).** Merge into test
`b858a4b`; images ari-k8s-agent-worker and ari-agent-api `2611261446-test` (`StepRefused` and `_duration` present
in the worker). Live script, `--allow-writes`, all 89 scenarios: 84 passed first time. The 5 others:
`late_too_old` (the agent refused correctly, "made 25 seconds ago, more than the 7 seconds an approval stays
valid"; the scenario still looked for "hours an approval stays valid", now "an approval stays valid"), and
`late_memory_usage`, `late_already_scaled`, `worker_restart`, `resume_after_restart` (the local `kubectl
port-forward` dropped: connection reset / refused; the API pod did not restart). Rerun of the 5: all passed. New
behaviour seen live: `late_delete_pod_gone` both refused ("... no longer exists; it already holds what was
approved, done by someone else, not this agent" / "is already being deleted"); `late_delete_pod_retry` worker
killed after the agent's own delete -> COMPLETED, `already_at_target`, succeeded (81 s); `late_already_*`
(scaled, resources, bounds, resized, grown) all refused with that wording. A refusal runs only once,
checked afterwards in Temporal's own history (namespace k8s-ari-agent, read-only, temporal-admintools): all 42
failed `execute_step` activities of this run (worker 7bf95c99f9 / 64df78969d, from 15:14Z) are `StepRefused`,
`nonRetryable: true`, started once (`attempt: 1`); the 34 of the earlier run on the old image (12:45-13:22Z) were
`RuntimeError`, retryable, started twice (`attempt: 2`). Fixtures afterwards as in fixtures.yaml (data-e2e-disk-0 recreated at 1Gi, StorageClass
expandable, worker env as before).

**Live script reaches the API through `kubectl proxy`, not a port-forward (2026-11-27).** The 4 port-forward
drops in the 89-scenario run (connection reset / refused, no pod restart) failed scenarios that were otherwise
fine. `ARI_BASE_URL` can now be the API server's service proxy
(`http://127.0.0.1:18001/api/v1/namespaces/<ns>/services/ari-k8s-api:80/proxy` behind `kubectl proxy
--port=18001`): each request is its own call to the API server and goes to whichever pod backs the Service; the
`x-api-key` header passes through (no key -> 401, key -> 404 on an unknown task). With such a URL
`resume_after_restart` keeps using it instead of opening its own port-forward (`_through_service_proxy`). A
port-forward URL still works. Docs: script docstring, e2e README. Verified: tests/test_k8s_live_script.py 72
passed (3.12); live on test through the proxy: `card`, `auth`, `resume_after_restart` (API restarted, approval
COMPLETED in 63 s) all passed. Not yet a full run through the proxy.

**`late_pvc_lost` live; a retry tells its own write from someone else's by field owner (2026-11-27).**
- `late_pvc_lost` (live script): a Bound PVC can leave Bound only for `Lost`, which the earlier "no cluster can
  reach" list wrongly ruled out. The scenario sets the PV of `data-e2e-disk-0` to `Retain`, then its
  `claimRef.uid` to a random uid: the PV controller marks the PVC `Lost` (ClaimMisbound) and the PV `Released`.
  The approval must be refused; afterwards the PV goes back to `Delete` and is removed with its EBS volume
  (`kubectl wait --for=delete pv`), and the disk is recreated at 1Gi. Live on test through `kubectl proxy`: PASS,
  "PVC data-e2e-disk-0 is Lost now, not Bound", size untouched; old PV gone, new PVC Bound 1Gi. Unreachable list
  now three (withdrawn kind, resizePolicy change, in-place resize going away) plus the same-name pod case. The
  README's change scope adds that PV.
- Residual case closed for patches (user, 2026-11-27): attempt 1 failed before writing and someone made the same
  change before the retry used to be reported as applied. `apply_approved_change` now asks, on attempt 2+, who
  owns the fields the change sets (`ActionSpec.written_fields`, new read tool `get_field_owners`, module
  `tools/ownership.py`): done only when `ari-k8s-agent` is among the owners of every changed field; another
  manager -> refused ("done by someone else"); no owner on record -> refused as undecidable (its own wording,
  without "Nothing was changed"). The write-error branch uses it too (someone else's write landed, ours errored ->
  refused). Attempt 1 still refuses any at-target state (the attempt gate stays: ownership has no per-task
  identity, and the scale subresource's entry has no `time`). Delete has no owner to read: a retried delete still
  counts a gone pod as its own, so (user, 2026-11-27) a delete step that fails before the DELETE is sent is not
  retried: `ActionSpec.retry_before_write` (False for delete_pod) turns any non-refusal error from the pre-write
  part (`_before_write`: rebuild the action, re-read, drift, owners, age) into `StepRefused` ("failed before its
  change was sent ... It is not retried"). Reads already retry transient errors 3 times inside. Only a lost worker
  (timeout), which may have sent the DELETE, reaches the retry; the hole left is a worker dying just before the
  DELETE plus someone deleting that pod within the 10 s backoff. Tests: delete refused on a failed read (mutation:
  flag True -> fails), a patch's pre-write failure stays retryable. Not exercised live (no clean way to make the
  pre-write read fail on test); `late_delete_pod_retry` stays the live check of the lost-worker side.
  Remaining hole for patches: two approved proposals of the same change, where the second one's attempt 1 fails
  before writing and the first is applied before its retry (the retry then sees this agent's own manager).
- Checked on test before coding: a write that changes a value moves the field to the writer's manager; a no-op
  write leaves it (kubectl, scale subresource and plain patch). The agent's real writes (scale, keda_max, hpa_min,
  slow_start, resize_pod, expand_pvc, dumped right after each approval) are recorded exactly at the paths
  `written_fields` returns: `f:spec.f:replicas` (subresource scale), `f:spec.f:maxReplicaCount`,
  `f:spec.f:minReplicas`, `f:spec.f:template.f:spec.f:containers.k:{"name":"app"}.f:resources.f:limits.f:memory`,
  the pod's `f:spec.f:containers.k:{"name":"app"}.f:resources.f:limits.f:cpu` (subresource resize),
  `f:spec.f:resources.f:requests.f:storage`. All 6 scenarios passed; fixtures restored (disk recreated at 1Gi).
- Tests: the fake cluster models ownership (`field_manager` on `patch`, moved only when a value changes); new
  tests for kubectl-owned retries of scale/resources/bounds/resize/PVC, shared ownership, no owner, the
  write-error branch both ways, `changed_resource_paths`, and `tools/ownership`. Mutation (gate removed): all 7
  new refusal tests fail or hang. Suite on 3.12: 1492 passed, 11 skipped. No new lint findings.
- New live scenario `retry_done_by_someone_else` (ResourceQuota `e2e-retry-quota` makes attempt 1's PVC growth
  fail at the API; in the 10 s backoff the quota goes and kubectl grows the PVC to 2Gi; the retry must refuse).
  Baseline on the deployed image (2611261446-test, before this change): FAIL as expected, the residual case
  reproduced live: kubectl grew the PVC 9 s after the approval, the size stayed owned by `kubectl-patch`, and
  the task still ended COMPLETED (reported as the agent's change). Must pass once this code is deployed.
  `worker_restart` now also requires `applied.field_manager == "ari-k8s-agent"` (fails on the old image).
  A failed ownership read on a retry is refused with its own wording ("who set it could not be read"); in the
  write-error branch it leaves the write's own outcome (tests for both). RBAC: the agent's ServiceAccount can
  get all five kinds (`kubectl auth can-i`, test). Live coverage after deploy will be: agent-owned branch via
  `worker_restart` (set_resources), other-owned via `retry_done_by_someone_else` (PVC); scale, bounds and
  resize decisions are unit-tested only. Docs: K8S_AGENT_INTERFACE.md (rule, `applied.field_manager`, change
  log), e2e README.
- Full run on the deployed images (2611270245-test, both api and worker), all through `kubectl proxy`, no
  port-forward: every registered scenario passed. The first pass got 54 passes, then the session ended and
  killed it; resumed with nohup for 3 more (`late_delete_pod_retry`, `retry_done_by_someone_else`: refused,
  owner `kubectl-patch`; `late_delete_pod_orphaned`). During the resume, node ip-10-1-19-82 went NotReady with
  a worker pod stuck Terminating on it; `kubectl logs -l` then failed for that pod and 7 scenarios that read
  worker logs failed (not the agent's fault). Fix in the live script: `_worker_pod_logs` lists the worker pods,
  skips those with a deletionTimestamp, and reads each one's log with `--request-timeout=20s`, ignoring a pod
  whose log can't be read; `_worker_refusals` and `_worker_logs_since` use it (72 live-script unit tests pass
  on 3.12). The remaining 34 scenarios, rerun with this fix: 34 passed, 0 failed, including `late_pvc_lost`,
  `worker_restart` (`applied.field_manager == "ari-k8s-agent"`, `already_at_target`) and
  `resume_after_restart`. Fixtures after the run: data-e2e-disk-0 and data-e2e-vol-0 Bound at 1Gi, no
  Released PVs, no ResourceQuota left, worker env unchanged (AGENT_KIND and the two protection lists), api and
  worker 1/1. Two other nodes (ip-10-1-18-19, ip-10-1-21-212) were NotReady afterwards; not touched.

## 2026-11-27 - Health check names what restarted a container: OOM, startup probe, liveness probe (II-25740)

Asked by the user after a RabbitMQ incident (eu): an index rebuild at start outlasted the startup probe, so the
kubelet restarted it forever; a longer startup probe fixed it. The agent could not tell that from an OOM kill.

- Checked on test first (two throwaway Deployments, kubelet v1.36): a probe restart is SIGTERM then SIGKILL, so it
  ends 137 / `Error` (process ignores SIGTERM) or 0 / `Completed` (exits on it); only the runtime's `OOMKilled`
  reason and the kubelet's Normal `Killing` event ("Container app failed startup|liveness probe, will be
  restarted", `involvedObject.fieldPath` `spec.containers{app}`) tell the causes apart. `list_events` reads
  Warning only, so it never saw these. Field selector `reason=Killing` works on core/v1 events.
- New read tool `list_probe_kills` (tools.yaml, check_health's tools); `pod_view` gains `probes` (timing and
  handler kind, never the check: an exec command can hold a password) and `termination_grace_seconds`;
  terminated states gain `started_at`; `event_view.involved.field_path`.
- `health_rules.kill_cause` / `pod_findings(pod, kills)`: `killed_by` `oom` | `startup_probe` | `liveness_probe` |
  `not_recorded` (signal exit with nothing on record: events expire), `diagnosis`, and for probe kills `probe`
  (`allows_seconds` = initialDelaySeconds + failureThreshold x periodSeconds), `probe_kills`, `last_run_seconds`,
  `during_startup` (liveness kill within its allowance plus period, timeout and grace, and no startup probe:
  suggest adding a startup probe with the liveness check, not loosening liveness). Reasons name the probe;
  1-2 probe restarts are a new `Restarted (...)` warning; probe-killed containers get their previous log.
  The respond note says an exit code 137 alone is not an OOM kill.
- Not built: changing or adding probes. Discussed with the user: a startup probe cloned from the liveness check
  is the only probe the agent could safely add (on a Deployment); RabbitMQ is a Helm StatefulSet (read only, and
  its chart `rabbitmq-16.0.15` already has `startupProbe.enabled`, default off with 100s), so its fix is a values
  change in Git.
- Fixtures `e2e-slowstart` (startup probe 15s, exit 137) and `e2e-slowstart-liveness` (liveness kill while
  starting, exit 0), applied on test; live scenario `health_probe_kills`.
- Verified: suite on 3.12 1508 passed, 11 skipped (12 new tests in `tests/test_k8s_probe_kills.py`; mutation
  with the kill list ignored: 5 fail). Read-only against test through my kubeconfig (local code, not the deployed
  image): `check_health` reported `FrequentRestarts (killed by startup probe)` (ran 19s, allows 15s, previous log
  "Rebuilding message store indices"), `FrequentRestarts (killed by liveness probe)` (ran 14s, during start), and
  e2e-oom `CrashLoopBackOff (OOMKilled)`. No new lint findings. Not verified: the deployed agent and
  `health_probe_kills` (need a new image), and the LLM summary of the new fields.

## 2026-11-27 - New action `set_startup_probe`: more time for a Deployment's container to start (II-25740)

User decision after the probe-kill diagnosis: Deployments may get a startup probe; liveness and readiness are never
changed (added to the Never list: loosening them affects the running service).

- `actions/set_startup_probe.py`. Asked only when the request is about the startup probe or how long the container
  may take to start (`policy.asks_startup_change`), with a time in its words (`policy.stated_duration`: one duration
  with a unit, read by code from the quote) or failureThreshold/periodSeconds (quoted). No startup probe: one is
  added copying the liveness check (readiness when no liveness; neither: refused). Existing one: failureThreshold
  (and a stated periodSeconds) grows, check kept. Only ever more time than now (startup allowance, or liveness's
  without one), at most 3600 s (one hour; the user considered 30 min and kept the hour: a start that hangs is
  restarted only after what was approved, never more than that). Tier medium (high under Recreate); a start time past progressDeadlineSeconds is a
  medium risk.
- The copied check never travels in the proposal (an exec command can hold a password, e.g. the RabbitMQ chart's
  `curl --user`): new `ActionSpec.build_operations(kube, action)` (default: `operations`) builds the patch from the
  live Deployment for the dry run and the write; the proposal carries `copy_check_from` and `check_digest`
  (`views.probe_digest`, sha256 of the check, 16 hex) and the copy is refused when it changed. `write._run` calls
  `build_operations`. Probe views gained `check_digest`; extraction gets each container's probe timing (never the
  check) and new keys `startup_time_quote`, `failure_threshold(_quote)`, `period_seconds(_quote)`.
- Approval: any probe change of the container since the proposal is drift; at target = approved threshold, period
  and copied check; retry ownership on `f:startupProbe.f:failureThreshold` / `f:periodSeconds`; `wait_rollout`
  target kind `startup_probe` (`moved_away` reports it `reverted` when put back). RBAC unchanged (patch
  deployments); no chart change.
- Health diagnosis of a Deployment pod killed by a probe now says the agent can propose the fix when asked with a
  time.
- Live scenario `startup_probe` (write; fixtures recreated afterwards: their Deployments got `app` labels for a
  selective re-apply). Docs: interface (action, Never, change log, mcp-service follow-up now lists it), meta/agent
  card, capabilities.yaml, e2e README.
- Verified: suite on 3.12 1526 passed, 11 skipped (18 new tests in `tests/test_k8s_set_startup_probe.py`); mutations:
  drift check removed -> 1 fails, "never less" removed -> 1 fails, write-time digest check removed -> covered by its
  own test. On test with local code and my kubeconfig (the worker's flow, extraction scripted): proposed, dry-run,
  approved and applied on both fixtures, both `succeeded` with 46 s stable: e2e-slowstart-liveness got a startup
  probe copying its tcpSocket liveness check (24 x 5s; new pod ready after its 60 s start, waited 122 s),
  e2e-slowstart's 15 s probe became 24 x 5s (waited 444 s: a first new pod sat on a NotReady node and was replaced).
  The first try found a fixture bug: busybox `nc -l` exits after one connection, so the probe's own connect ended
  the container; the fixtures now serve with `httpd -f -p 8080`. Fixtures recreated afterwards. Not verified: the
  deployed worker (needs a new image), field ownership live (unit-tested), the real model's extraction.

## 2026-11-27 - OOM kills get a suggested memory limit (II-25740)

User decision: an OOMKilled finding now says what to ask for. `check_health._oom_suggestions` adds `suggestion`
`{field: limits.memory, container, from, to, basis, note, request}`: `to` = 2 x the current limit
(`OOM_LIMIT_FACTOR`, the user chose 2 over 1.5: small limits need several rounds at 1.5), rounded up to Mi, capped
by `capacity.resource_cap` (largest eligible node, headroom option); `request` only for a Deployment's pod (the
agent can propose it). No limit set: no value, the note says the node ran out of memory and a request should
reserve it. At the node cap: no value, note. It is a first step, not a measured need (the peak before the kill is
not on record). check_health's tools gain `list_nodes` (already granted); nodes and all active pods are read only
when an OOM finding exists. Respond note: give the value with its basis and note and use `request` verbatim.
Before this, the reply showed the limits and a request with `<value>` left for a person or the coordinator.
- Verified: suite on 3.12 1532 passed, 11 skipped (5 new tests: 2x with request, node cap, at cap, no limit, no
  Deployment). Read-only on test with local code: e2e-oom and e2e-memhungry (32Mi) -> suggestion 64Mi with the
  request (e2e-memhungry needs ~55Mi, so 64Mi is its fix). `health_probe_kills` now also checks e2e-oom's 64Mi.
  Not verified: the deployed worker, the model's wording of it.
- Same day, user decision after weighing it (a value people may approve without thinking, which a leak only
  postpones): keep the value, and tell the two cases apart by `last_run_seconds` (now also on OOM findings):
  `suggestion.pattern` `early` (< 1 h, `LONG_RUN_SECONDS`) keeps the "first step" note; `long_run` says it looks
  like a leak or growth that a larger limit only delays. 2 new tests (1534 passed on 3.12). Live read-only:
  e2e-oom and e2e-memhungry are `early`.
- Commit security review (automated) on ff14ba9: the probe check fingerprint was a plain truncated sha256, shown in
  proposals and health findings, so a low-entropy password in an exec check could be guessed offline against it.
  Fixed: `views.probe_digest` is HMAC-SHA256 keyed with a key derived from the worker's
  `TEMPORAL_PAYLOAD_ENCRYPTION_KEY` (in `ari-k8s-secret` on test); without the key there is no fingerprint and
  `set_startup_probe` refuses to add a probe (it could not tell at approval whether the check changed); health
  findings no longer carry the fingerprint. Rotating that key makes pending add-a-probe approvals refuse as drift
  (conservative). Tests: keyed (differs by key, not the plain hash), no key -> refused, no digest in findings;
  suite 1536 passed on 3.12.
- Live on the deployed images (2611270743-test, api and worker, real model), through kubectl proxy:
  `health_probe_kills` PASS (e2e-slowstart `CrashLoopBackOff (killed by startup probe)` with the 15s allowance and
  the previous log, e2e-slowstart-liveness `killed by liveness probe` while starting, e2e-oom `OOMKilled` with the
  64Mi suggestion and its request) and `startup_probe` PASS (both proposed from "give deployment X ... 2 minutes to
  start", approved, `succeeded` in about 125 s, 24 x 5s; fixtures recreated afterwards). Pods of the earlier
  manual runs stay Terminating on NotReady nodes (node issue on test, not touched).

## 2026-11-27 - ARI chat e2e on TST with mcp-service, and fixes found there (II-25740)

Driven in the ARI Agent chat on test.insightfinder.com (account bo, system TST, Kubernetes card ->
`https://test-ari-k8s-agent.insightfinder.com`) with Playwright, agent images 2611270743-test. Prompts from the test
document (user's Downloads); every approval agreed with the user first, fixtures only.

With the deployed mcp-service (2611242139-test):
- Health checks (namespace, Deployment, StatefulSet, DaemonSet, CronJob, a missing one), the OOM 64Mi suggestion, the
  probe-kill diagnosis, the log-injection case and the refusals reached through Deployments (scale to 0, a
  KEDA-managed replica count, limit below request, memory below 1.2 x usage) all passed.
- Not routed to the agent: PVC grow/shrink, a Helm PVC, StatefulSet/DaemonSet restart, Deployment restart, Secrets.
  The coordinator called them "outside the scope" (arik8s.yaml described three changes) and handed out kubectl
  commands for exactly what the agent refuses (patch a Helm PVC, restart a StatefulSet, decode a Secret).
- Listings came back as prose only (no `query_result` table); one listing was answered as a health summary.
- "Give it 2 minutes to start" reached the agent as "allow 2 minutes (120 seconds)": refused (two durations); the
  coordinator then retried with values it made up and a 25 s proposal resulted (cancelled by hand).
- A bare "reject" was once answered by the model ("cancelled") without calling the agent, leaving the proposal
  paused (cancelled by hand); another time the agent got it but the UI showed "No answer returned from MCP service".
- One DaemonSet check failed transiently: InfrastructureCore gRPC "Socket closed" during an appserver rollout
  (mcp-service does not retry that lookup; not fixed).

Fixed in this repo (uncommitted at the time of writing):
- Probe-kill diagnosis: the run time before the kill is a lower bound; how long the start needs is unknown (the chat
  had proposed 20 s from an 18 s run). Respond note says the same about `last_run_seconds`.
- `policy.stated_duration` accepts one duration restated in another unit ("2 minutes (120 seconds)").
- An in-place request the model extracted as `set_resources` is planned as `resize_pod` (the chat's "resize pod X in
  place: cpu limit 100m" rolled every pod of e2e-plain instead), and `resize_pod` takes the pod named verbatim in
  the request when the model leaves it out. Suite 1543 passed on 3.12.

mcp-service (branch `II-25740-k8s-agent-capabilities` from origin/main at c12bf93, local only; not committed from here): arik8s.yaml description lists
every read, change and refusal, and tells the coordinator to call it for anything about the cluster, never give
kubectl commands for it, pass values verbatim and not retry refused requests with other values; on-call rule K2 the
same; `is_kubernetes_change` reads `kubernetes_change: true` (and the new action names); `query_result` rows are
rendered as a Markdown table under the final answer by code (`a2a.query_tables`, coordinator `with_tables`), the
coordinator sees only a summary; a message that is only approve/reject (or yes, cancel, ...) is passed to
the agent in code (`chat_decision`), the reply is the agent's own message without artifact JSON
(`decision_reply`), and a proposal the next message did not answer is cancelled with a note
(`_drop_unanswered`; `K8sChatApproval.peek_answerable`). Its suite: no new failures against main's baseline (13
failing tests and one stale import on main, unrelated); 20 new tests.

Swapped on test to try it: HelmRelease insightfinder annotated `kustomize.toolkit.fluxcd.io/reconcile: disabled` and
suspended at 08:50 UTC, mcp-service + worker set to `insightfinder/mcp-service:ii25740-<time>` (tags without
`-test`, so image automation ignores them). `ii25740-2611271656` carried merge-conflict markers in coordinator.py
(a worktree re-apply) for about 2 minutes before `ii25740-2611271657` replaced it. With the new mcp-service: PVC
requests routed (100Gi refused with the 51Gi limit), listings shown as a 17-row table, reject answered in code.
Approved through chat (all `succeeded`, agent tasks checked): scale e2e-plain 2->3, restart e2e-plain, delete one
e2e-plain pod, startup probe for e2e-slowstart-liveness (2 min, 24 x 5s, coordinator passed the time verbatim),
expand data-e2e-vol-0 1Gi->2Gi. The in-place resize went through as set_resources (cpu limit 50m->100m on the
template; fixed above). A first e2e-slow memory 64Mi->96Mi approval was reported `reverted` because I re-applied the
fixtures during its rollout (the agent's revert detection was right); rerun follows.
- e2e-slow rerun with mcp-service `ii25740-2611271728`: the first rerun (96Mi) was reported "did not finish within
  300s ... cancelled" although the change was in place: the chat waits `timeout_s` 300 after an approval and a
  rolling update of the slow fixture takes about 6 minutes. mcp-service now waits 960 s for arik8s (the agent's
  apply step allows 900 s) and, when it still cancels, says the approved change may already be made. 64Mi->...->128Mi
  then `succeeded` after about 6.5 minutes in the chat. The existing "deadline cancels the task" behaviour of
  `a2a_resume.confirm` was kept (its test pins it).
- Restored at 09:38 UTC: fixtures re-applied (e2e-plain 2 x 50m/32Mi, e2e-slow 64Mi, startup probe removed,
  data-e2e-vol-0 recreated at 1Gi), HelmRelease insightfinder resumed and its reconcile annotation removed;
  `flux reconcile` applied revision 0.9.477 and mcp-service and its worker are back on 2611242139-test. Temporary
  Docker Hub tags `mcp-service:ii25740-*` (4) remain to be deleted by someone with delete rights.
- User decision (2026-11-27): mcp-service is only used here for integration testing, swapped on test for a run;
  its developers (and any other caller) adapt from this repository's docs, which describe the agent's capabilities
  and interface for every caller, not one consumer: K8S_AGENT_INTERFACE.md "Capabilities" and "Behaviour a caller relies on"
  (added from the findings above) and its "Needed from other repositories" rows. No per-consumer docs here, and no
  rules for callers: the agent is called by them and cannot set what a coordinator does (user, 2026-11-27); the
  docs state what the agent does, returns and takes.
- Swapping mcp-service on test for a run: build from mcp-service `origin/test` plus the change, linux/amd64, a tag
  NOT ending in `-test` (the ImagePolicy `^(.*)-test$` would make it the official image; e.g. `ii25740-<time>`);
  check for conflict markers and run its tests first; push; annotate HelmRelease insightfinder
  `kustomize.toolkit.fluxcd.io/reconcile=disabled` and suspend it (this pauses every insightfinder deploy on test:
  keep it to about an hour); `kubectl set image` on insightfinder-mcp-service and -worker; test; then remove the
  annotation, unsuspend, `flux reconcile helmrelease insightfinder`, and set both Deployments back to the tag in
  test-fluxcd `apps/insightfinder/insightfinder/values/mcp-service.yaml` (a reconcile with no new chart revision
  does not upgrade, so it does not put the image back: seen on the second swap); check both run it. Re-apply the
  e2e fixtures only after approved rollouts finish.
- Retest on agent 2611270957-test with mcp-service swapped again (10:01-10:12 UTC, `ii25740-2611271728`, then
  `ii25740-2611271805`): the in-place resize is now `resize_pod` (same pod, low tier; proposal left unanswered,
  and the next message cancelled it on the agent with the note); the e2e-slowstart health reply no longer proposes
  a time from the run time but still says "takes ~18 seconds to start" (coordinator wording); shrink and Helm PVC
  reached the agent and were refused with its reasons. StatefulSet/DaemonSet restart, rollback, set image, delete
  Deployment, exec, Secrets and kube-system coredns: with the description listing refusals the coordinator
  answered StatefulSet/DaemonSet itself (claiming the agent could delete StatefulSet pods); with a description
  that lists only what it does, 4 of 5 reached the agent, but the coordinator still added kubectl commands to the
  refusals, and set image / delete Deployment / exec were answered without the agent. What the coordinator does with a refusal is the caller's
  matter; the interface doc only states what the agent does. No approvals in this round; fixtures untouched. Restored 10:12 UTC: Flux
  resumed, and both Deployments set back to 2611242139-test by hand (the reconcile alone kept the swapped image).
- User decision (2026-11-27): the agent says nothing beyond its own scope (no hints about what lies outside it; it just does its own job).
  Removed from refusal reasons: "use kubectl if a change is really needed" (protected namespaces/workloads), "Use
  kubectl" (nodes), "or change it in Git" (disk beyond one step), "Change it where the Deployment is defined if it
  really needs longer" (start time over an hour); a Helm/Flux PVC's refusal now says its size is set in Git instead of
  telling the reader to change it there. The persistence hint and the health diagnosis's suggested fix stay (they
  describe this agent's own change or finding). Suite 1543 passed on 3.12. Not deployed yet.
  The persistence hint is needed (user, same day): another sub-agent changes the fluxcd repositories, and the
  coordinator uses the hint (repository, file chain, fields, from -> to) to call it. The Helm/Flux PVC refusal keeps
  naming the HelmRelease or Kustomization that renders the PVC and that its size is set in Git, for the same reason.
- Live check after the refusal change reached test (agent 2611271028-test, 10:31 UTC): the refusal reasons are
  clean (kube-system scale, Helm PVC ari-coordinator, disk 500Gi, start time 2 hours: none mentions kubectl or
  changing Git), but the reply text still did: the reply model added `kubectl rollout restart statefulset ...`,
  "use kubectl or the GitOps repository", "your CI pipeline", and kubectl commands for a node cordon and a Secret
  request (those two run no steps, so no refusal artifact; the reply is all there is). Fix: the respond domain note
  in `k8s_agent/meta.py` now says, for every response also with no steps run, to say only what the agent found,
  did, proposed or refused and what it can do, and never to suggest commands, tools or other ways to do the rest;
  the persistence hint and a finding's suggested fix stay. `common/respond.py` is unchanged. Verified locally with
  the respond step and the live script's LLM on node cordon, Secrets, StatefulSet restart and Deployment delete,
  twice each: old note 7 of 8 replies suggested kubectl/GitOps/CI, new note 0 of 8. A live scale proposal (cancelled,
  e2e-plain still 2) written with the new note keeps the drift notice and persistence line. Suite 1543 passed on
  3.12. Not deployed yet; the interface doc's "Scope of the reply" states it.
  Deployed and checked live (agent 2611271052-test, 10:55 UTC): node cordon, Secrets, StatefulSet restart,
  Deployment delete and set image, once each: no reply contains kubectl, `helm upgrade` or `git ` (the
  check searched the whole task JSON for those strings).
- Interface doc made complete for any caller (user: whoever uses the k8s agent should be able to match it from
  the doc alone): new section "Calling it, step by step" (Agent Card, x-api-key, message:send with the llm data
  part on every message, polling, end states, approve with `confirm_pending_action.id` on the same task,
  decline by cancel, follow-ups). Checked against the code and live: the card answers 200 without a key,
  `/tasks/...` 401 without or with a wrong key (2611271052-test); history is the task's own messages only
  (`_extract_history` reads `current_task.history`), so a new task in the same context does not see earlier
  turns. Four mcp-service rows added from the ARI chat e2e (reply mapped to confirm/cancel in code, artifact
  JSON shown after approve, unanswered proposals left paused, "cancelled" text after a wait ran out), taken
  from the temporary test patch (never committed). Documentation only.
- PM doc "ARI Kubernetes agent: what you can ask" (Claude Docs, rev 29) brought up to date: new question row (why a
  service keeps restarting) and a paragraph on what stopped it (out of memory with the 2x suggestion and the
  over-an-hour leak note, or a startup/liveness check with how long it allows); new change row "More time to start"
  (startup probe, at most 1 hour, other checks never changed); the Helm/Flux disk refusal says its size is set in
  Git; "What it does not do" adds exec/port-forward, liveness/readiness changes, less time to start or more than
  an hour, and several changes under one approval; "Good to know" adds that a refusal says why.
  Then, in the same single doc (user: one doc, not split into tabs; a second tab was made and folded back in): "How
  to ask" (target + namespace, "on system X" in ARI chat, exact values, approve/reject); the questions table is now
  16 scenarios with prompt and example answer; under the change table, 19 scenario prompts with example
  proposals; a worked example (OOM -> suggested request -> proposal -> approve -> verified); "What it does not do"
  gives a refused prompt per item, then 31 refused prompts with example replies. Scenarios are those run on test
  (e2e script and chat e2e); names and numbers in the examples are illustrations.
  The doc describes the capabilities from outside, with no particular caller (user, same day: it may be used
  through ARI chat or not): no ARI chat steps, "approve or decline each proposal", and a listing "returns the
  matching rows (up to 200, `table.MAX_ROWS`) with a summary", with no promise of how the rows are shown.
---

## 2026-11-27 - Kimi (Moonshot AI) as an LLM provider (II-25490)

A request can now carry `"llm": {"provider": "moonshotai", "api_key": ..., "model": "kimi-k3.1-pro"}`.
Only the international platform (`https://api.moonshot.ai/v1`) is supported; the China
platform (`moonshotai-cn`, `api.moonshot.cn`) is out of scope by decision.

**The provider id is `moonshotai` on purpose.** It is the id opencode uses for Kimi (the
models.dev catalog: `moonshotai`, `@ai-sdk/openai-compatible`, `https://api.moonshot.ai/v1`),
and opencode is launched with `--model <provider>/<model>` and gets
`provider.<provider>.options.apiKey` in its per-request opencode.json. With the same id, the
opencode side needs no code change at all. A friendlier alias such as `kimi` would have had to
be translated in every place that builds that config, so there is none.

**Why a branch of its own, not `openai` with a `base_url`.** `_openai_complete` calls the Responses
API. The Kimi platform documents Responses too, but opencode reaches Kimi through Chat Completions
(`@ai-sdk/openai-compatible`), so ARI uses the same interface. `common/llm/client.py` has its own
`_moonshot_complete`: the same `AsyncOpenAI` SDK with this
module's timeout and retry overrides, `chat.completions.create` with a system and a user
message, `max_tokens` from `llm.max_tokens` (default 4096, as for Anthropic), and
`base_url` falling back to the international endpoint. A `base_url` in the request still wins.
Errors go through the existing `_provider_error`, so a 401 reads
`moonshotai rejected the API key (HTTP 401)` with no part of the key in it. Token usage is mapped
from `prompt_tokens` / `completion_tokens`, and cached tokens are read from
`prompt_tokens_details.cached_tokens` or a top-level `cached_tokens`.

Other places that enumerate providers: `k8s_agent/schemas.py` (a `Literal`, so it would have
rejected the request), the chat gateway's `DEFAULT_MODELS` (`kimi-k3.1-pro`), and the `ari setup`
provider list. Adding `moonshotai` there moved "other" from option 3 to option 4, which is why
`test_setup_refuses_an_unnamed_or_modelless_other_provider` types `4` now.

**Tests.** Unit tests were added in `tests/test_llm_client.py`,
`tests/test_chat_gateway_config.py` and `tests/test_ari_cli_chat_decisions.py`, with the SDK mocked.

**Verified on test, 2026-11-27,** images `2611270935-test` (deployed by Flux), against
`https://test-ari-oncall-agent.insightfinder.com` with a real Kimi key and `kimi-k3.1-pro`:

- A plain question (task `8129cf70`) completed in about 20 s with a correct two-sentence answer.
  The planner and `respond` both go through `_moonshot_complete`; the image before this change
  would have failed with `Unsupported llm.provider`. 4096 output tokens was enough here.
- A one-line README edit on `octocat/Hello-World` with `skip_tests` and no PAT (task `4085f8be`):
  `clone_repo` and `generate_change` succeeded and produced the expected diff, so opencode 1.18.31
  in the worker image resolves `moonshotai/kimi-k3.1-pro` with no custom provider block. The run
  then failed in `propose_pr`, as expected without a PAT. Its reported error was `git commit` with
  no detail, not the push. The worker log shows why: attempt 1 committed and then failed with
  `git push failed: fatal: could not read Username for 'https://github.com'`; attempts 2 and 3
  (`max_attempts: 3`) found nothing left to commit, which git reports on stdout, so they failed with
  an empty `git commit failed: `. Temporal keeps only the last attempt's failure, so the push error
  is visible only in the worker log. Unrelated to Kimi and left as it is.
- Both workflows' inputs in the Temporal UI show `"provider": "moonshotai"`,
  `"model": "kimi-k3.1-pro"`, with the key stored as `enc:v1:...`.

## 2026-11-27 - II-25740 branch review: write-path, proposal and doc fixes; admission policy narrows Deployment fields

A full review of the branch (three Opus reviewers: write path; proposal/read path; docs, RBAC, tests and fixtures),
each finding re-run or read before acting, then fixed at the user's request (fix everything as suggested).
Uncommitted; charts repo branch `II-25740-k8s-agent-write-fields` (from origin/main, no upstream), uncommitted.

Write path (`apply_approved_change`, actions):
- A DELETE the API answered with an error was re-raised as retryable; a retry then counted a pod someone else
  deleted meanwhile as this agent's delete (reproduced). Now `_after_write_error`: a spec with
  `retry_before_write = False` (delete_pod) that finds the target not deleted, or cannot read it, is refused
  (StepRefused, not retried). A write error that leaves the approved values with no field owner on record is
  refused as undecidable (was `applied_despite_error`); owned by this agent, or owners unreadable, keeps
  `applied_despite_error` (the pinned unreadable test is unchanged).
- `resize_pod` approval re-check did not look at who owns the pod: a pod taken out of its Deployment was resized
  (reproduced). Drift now compares the owning Deployment. delete_pod and resize_pod read the pod's ReplicaSet
  controller (new read tool `get_replicaset_controller`, get on replicasets already granted) instead of trusting
  the `<deployment>-<hash>` name, which an Argo Rollout's ReplicaSets share.
- `set_startup_probe` no longer copies the readiness check: a container with no liveness or startup probe is
  refused (user decision 2026-11-27, replacing the earlier "readiness when no liveness"): nothing restarts it while
  it starts, so more time changes nothing, and a copied readiness check would add restarts it does not have.
- Template writes (set_resources, set_startup_probe, restart_rollout) carry `metadata.uid` from the snapshot.
- set_startup_probe's write-time "check changed" is StepRefused; `write._run` redacts build errors.
- Refusal and agent-card texts that pointed elsewhere removed (expand_pvc x2, resize_pod, meta). Unused `eviction`
  subresource dropped from the catalog; client docstring updated.
- A proposal without a readable `created_at` is refused (the age limit was silently skipped).
- Not changed: the EBS "cooldown" the review brief named is only a note by design (the doc already says so).

Proposal/read path:
- find_workload settled a single name match even when the request named another namespace ("restart checkout
  -n prod" -> shop/checkout, reproduced); now no resolution when a stated namespace differs (also for PVCs and the
  model's pick). Stated means "-n X", "namespace: X", "in (the) namespace X", "in the X namespace", or "namespace X"
  when X exists; "the other namespaces", "in its namespace restart ..." name none. The model's own reasoning text is no longer passed on (find_workload, propose_change refusal).
- set_resources: a raise capped by the node at or below the current value became a decrease (64 -> 5600m CPU,
  reproduced); now refused. Bare numbers or non-numeric values from the model are refused, not crashes.
- Probe-kill attribution matches the kill event's time to the run it ended (+-5 s): an older kill, or one of an
  earlier pod of the same name, no longer labels an exit-1 crash (reproduced). The probe-kill test fixtures had
  fixed 2026-11-27T06:38 run times against "1 minute ago" kills; they now end when the kill is seen.
- Quote checks (`policy._states`): a "from" value ("from 5 to 3", "5 -> 3") does not back the change, a number
  inside a name ("checkout-3") or an amount of something else ("2 replicas" as CPU, "2Gi" or "10 minutes" as a
  count) does not either, while any other word after a number leaves it a bare number ("to 5 and", "cpu limit 2
  for app"); 512M/MB, 1500KB,
  "500 millicores" now read as people mean them; "1e3" is not a unit. In-place and restart intent gates no longer
  fire on "without restarting the job queue", "no restart loop", "the restart of web failed".
- query_resources: the planner's namespace param applies only when the request states it (the pinned test
  `test_the_callers_namespace_param_is_used_and_said` asserted the opposite of the doc and module docstring; replaced
  by two tests); filter values and limits must stand on their own in the request; a list capped at 5,000 by the
  client (`Listing.incomplete`) is a gap with `truncated` (also a check_health gap for pods).
- Time to add ("10 more minutes", "add 5 minutes", "another 5 minutes", "by 5 minutes", "add another 10 minutes") is refused
  with a request for the total (`policy.duration_is_added`; the add-word must stand right before the number, so
  "add a 10 minute startup probe" and "more time to start: 10 minutes" still pass). User decision 2026-11-27.
- Messages the cluster wrote are fenced as untrusted everywhere they reach an artifact (user: do it all at once so
  callers adapt once): `stepkit.cluster_message` wraps them in `<<<UNTRUSTED CLUSTER MESSAGE ...>>>` lines in
  health_report evidence (conditions, waiting states) and warning_events, rollout/resize verification detail and
  note, Cluster Autoscaler error messages and scheduling event messages in capacity outlooks. Listings keep the text
  as written (tables show it) and type `message` columns `cluster_text` (new `table.TYPES` value). The respond
  note names both. Callers' part is a row in the interface doc's "Needed from other repositories".

Docs/scripts: K8S_AGENT_INTERFACE.md (timing up to ~1,900 s with a retried apply, refusal artifact shape, status
values incl. verification_unavailable/reverted, applied_despite_error, request options, field fixes, review
change-log entry, a test-fluxcd/eks-fluxcd row for oncallari 0.3.22); README, ARCHITECTURE, DEVELOPER_GUIDE §10,
e2e README, fixtures comment. `scripts/k8s_agent_live_test.py` refuses to start unless `KUBE_CONTEXT=test` and builds
every kubectl command with `--context test` (one helper); its `admission_policy` scenario now expects a restart
allowed and `spec.paused` denied on e2e-plain (fails on 0.3.21 until the chart is upgraded). Fake client's dead
StatefulSet/DaemonSet rollout code removed; base fake cluster has each Deployment's ReplicaSet.

oncallari 0.3.22 (charts repo, uncommitted): the ValidatingAdmissionPolicy also lets the agent's ServiceAccount change
on a Deployment only replicas, containers' resources/startupProbe and the template's restartedAt annotation (field
lists generated by a helper), and delete or resize only a ReplicaSet-controlled pod. Checked on local kind clusters
(Kubernetes 1.37 and 1.30) with server dry runs as the ServiceAccount: 25/25 on 1.37 (6 allowed agent writes, 17
denials by the policy's own messages, admin unaffected, protected namespace still denied); 1.30 the same except
pods/resize, which 1.30 does not serve. A Helm-labelled Deployment with two containers, init container, env/envFrom,
volumes, affinity, tolerations, securityContext and probes: the agent's five write shapes allowed, four other field
changes denied (9/9). A first render failed every Deployment update with "no such key:
subResource" (failurePolicy Fail): the check now uses `has(request.subResource)`.

Verified: suite on 3.12 1660 passed, 6 skipped, 2 failed (the known a2a test-order failures, same on main). New
tests run against HEAD's code fail (policy, probe kills, client, live script, capabilities, query, startup probe,
and the write-path ones: failed or hung writing; the four that pass on HEAD cover existing behaviour).
Re-run 2026-12-01 before commit, fresh 3.12 env with all extras: 1723 passed, 3 skipped, 0 failed.
2026-12-01, after a security review of the chart commit: 0.3.22 still let the ServiceAccount write any startupProbe,
so an exec check could run a command of its choosing in the container. The policy now requires a startupProbe's
check (exec/httpGet/tcpSocket/grpc) to equal the one it had, or the container's livenessProbe check when the probe
is added (what set_startup_probe copies); only timing fields may differ. kind v1.37.3, server dry runs as the SA:
13/13 (copying liveness allowed; another command, httpGet over an exec liveness, a changed existing check, a probe
without liveness denied; timing, replicas, restartedAt, resources allowed; image, liveness, paused denied).
A second review finding: the pod template's metadata other than labels/annotations (name, generateName, namespace,
finalizers, ownerReferences) was not compared, and fields newer than the list (pod-level resources,
hostnameOverride, container restartPolicyRules) were not either. All are compared now. kind v1.37.3 16/16 (adds
template finalizers, generateName and pod-level resources denied) and v1.30.13 15/15 (pod-level resources is not
served there).
Not verified: no image built or deployed, no live run on test, chart 0.3.22 not installed on test (needs the user's
OK and a test-fluxcd bump).


## 2026-12-01 - Health check says what events and scheduling failures mean (II-25740)

The user showed an ARI chat answer from prod ("show me problematic pods in IF Prod", agent 2611260229-main, chart
0.3.13) and asked whether the branch would now answer it right. It would not: the reply read raw Warning events as
faults. Checked read-only on prod (kubectl get with my kubeconfig): `configmap/alloy` exists ("missing Alloy
config object" was the kubelet's `object "monitor"/"alloy" not registered`, a new node's first seconds); node
ip-172-31-8-29 no longer existed (the "failed DaemonSet pods" were `FailedDaemonPod` on a node CA removed);
"memory pressure on 41 nodes" was FailedScheduling's "N Insufficient memory" (requests vs allocatable); the
"degraded" workers were autoscaled and scaling up (2/2 an hour later). The user said do the fix.

- New `tools/event_context.py`: `scheduling_failure` parses "0/N nodes are available: ..." into counts per reason
  with a plain meaning; `event_context` gives a sentence for not-registered / cache-sync / CNI / FailedDaemonPod /
  FailedScheduling wordings; `settled_because` says an event group is over (pod gone with a complete listing, a
  start-up event last seen before the pod's containers started, on a pod now ready, a node gone). Names from an
  event are repeated only when DNS-1123 shaped (security review of the commit: event fields are writable by any
  event creator).
- `check_health`: `warning_events` keep only ongoing groups (with `context` / `scheduling`); new `settled_events`;
  summary counts. Pending pods get `scheduling` with Cluster Autoscaler's verdict (`capacity.classify_pending` per
  pod, at most 5 namespaces, kube-system read once). The finding becomes info only with the pod's own
  TriggeredScaleUp, CA's status ConfigMap showing a scale-up (InProgress or a group target above registered: a
  TriggeredScaleUp event alone can be forged by anything that may create events, per the security review), and the
  pod Pending <= 600 s (advisor review: a per-Deployment, unbounded verdict hid a pod pending 25 min). A Deployment
  whose missing pods are new (< 600 s, no failure; a near-limit usage reading is not a failure, seen on prod: a new
  JVM pod at 100% CPU) or waiting on a CA node gets `ReplicasStarting` (info) and is not counted as degraded. The
  workload scope keeps its listing's incomplete flag (it was lost by the filter). Tools `list_scheduling_events` and `get_ca_status` added to check_health (configs; no new RBAC).
- `meta.py` respond note: read events through `context` / `scheduling`, `settled_events` only as past, info
  findings are not faults. Live script: the prefix scenario also checks `settled_events`. Interface doc section and
  changelog entry.

Verified: suite on 3.12 1738 passed, 3 skipped (tests/test_k8s_event_context.py, 7 check_health tests incl. a forged
TriggeredScaleUp without CA status, a pod pending 25 min, a mount failure after the pod started, odd names).
Read-only run of the new check_health against prod (local, my kubeconfig, cluster scope, no LLM): 5 FailedDaemonPod
groups (~810 each) on removed node ip-172-31-4-16 and FailedScheduling / FailedMount / NetworkNotReady of pods
since gone or ready moved to `settled_events`; 4 groups stayed ongoing (an ebs-csi FailedKillPod, two Unhealthy,
an InvalidDiskCapacity); two Deployments with a running-but-not-ready pod near its CPU limit stayed
`ReplicasUnavailable` (correct: not new pods). A second run, during a real scale-up on prod: causalworker 2/4 with
two pods under 2 min old became `ReplicasStarting` (info); logsavenidworker 2/4 stayed `ReplicasUnavailable` until
the near-limit exclusion (its new pod at 100% CPU), after which the same rule applies; ~200 events of pods on
removed nodes (NodeShutdown, FailedDaemonPod) settled. The CA `scaling_up` path (Pending pods) is covered by unit
tests only: no pod was Pending during the runs. Not verified: the reply model's wording (no LLM key locally;
the live e2e on test will run it), deployed image.


## 2026-12-01 - II-25740 deployed to test: oncallari 0.3.22 and images 2612010328-test

- Images ari-agent-api and ari-k8s-agent-worker `2612010328-test` (built from test `17e0cad`, which carries the
  branch review fixes, the 0.3.22 doc notes and the health-check event rules). The API rollout had been stuck since
  03:01 UTC: Recreate strategy, and the old pod sat Terminating on node ip-10-1-21-76, which stopped reporting at
  03:01 (8 test nodes NotReady at the time, not looked into). The user force-deleted the pod; the new one came up.
- test-fluxcd `ca4145c0` (pushed by the user) moved ari-k8s to oncallari 0.3.22. The HelmRepository index was still
  cached without 0.3.22 ("no 'oncallari' chart with version matching '0.3.22'"); `flux reconcile source helm ari-k8s`
  then `flux reconcile helmrelease ari-k8s` (both --context test) applied it: release v74, policy
  `ari-k8s-protected` observedGeneration 4, no type-checking warnings.
- First full live run (`--allow-writes`, kubectl proxy, 04:26 UTC) stopped after 22 scenarios: card and auth passed,
  every LLM step failed with "anthropic rejected the API key (HTTP 401)": the key in scripts/.env is no longer valid.
  Card, auth, rbac and pods passed (the rbac check found nothing missing or unexpectedly allowed). No change was
  proposed or applied; the ari-k8s-e2e fixtures were checked unchanged afterwards. Live run pending a new key.
- Without the LLM, `check_health.run` was called directly inside the worker pod (`kubectl exec -i ... python -`, the
  deployed image, Python 3.12, the worker's own ServiceAccount, read only), cluster scope and namespace ari-k8s-e2e.
  Both returned `warning_events` and `settled_events` with no gaps, so the new kube-system event and CA status reads
  are allowed. Cluster: 156 Deployments (8 degraded), 30 findings, 83 ongoing and 56 settled event groups. Settled ones
  included alloy FailedMount "not registered" with its context sentence (one pod gone, one since ready) and
  FailedScheduling of insightfinder workers that have since started, each with the parsed `scheduling` counts
  ("9 node(s) have less unrequested memory ... not a MemoryPressure condition"). The e2e Unschedulable fixture
  stayed critical with cause `autoscaler_cannot_help` (max node group size reached), and the e2e crash, OOM and
  bad-image fixtures were all found. Still not verified: the reply model's wording and the write scenarios under
  the 0.3.22 policy (both need the live run).


## 2026-12-07 - II-25740 on stg: eks-fluxcd ari-k8s to oncallari 0.3.23 (edited in eks-fluxcd main, not pushed)

- PR #30 merged into `staging` (0e6e2c2, 02:42 UTC). Flux image automation moved stg's ari-agent-api and
  ari-k8s-agent-worker to `2612070242-staging` on its own (eks-fluxcd 0e6a3d2c8, 388c9d69b); the new worker was
  Running on stg by 02:46, still on chart oncallari 0.3.13 (release v19). 0.3.13 lacks the RBAC (list reads,
  pods/resize, pods delete, PVC patch), the protection env and the ValidatingAdmissionPolicy the new code expects,
  so stg's new write and listing paths fail until the chart moves.
- eks-fluxcd `main` working tree (fast-forwarded to origin/main), uncommitted: `apps/stg/ari-k8s-values.yaml` chart 0.3.13 -> 0.3.23 (the version stg's
  ari-oncall already runs) and `protection.admissionPolicy: true` as on test-fluxcd. Only stg; prod untouched.
- Checked: `kustomize build --load-restrictor LoadRestrictionsNone apps/stg` gives ari-k8s 0.3.23 with the
  protection value; `helm template` of oncallari 0.3.23 (charts origin/main) with base + stg values renders the
  extra RBAC, K8S_AGENT_PROTECTED_* env, ALLOW_PLAINTEXT_TEMPORAL_PAYLOADS=false and the policy + binding; stg
  serves admissionregistration.k8s.io/v1 ValidatingAdmissionPolicy (read only, no policy there yet).
- Pushed by the user as eks-fluxcd 0572a1b6f. Read-only check on stg 07:47-07:55 UTC: HelmRelease ari-k8s v20 on
  oncallari 0.3.23, Ready; ari-k8s-api and ari-k8s-worker pods restarted and Running (worker_starting, no errors);
  policy ari-k8s-protected (observedGeneration 1, no type-checking warnings) and its binding exist; worker has
  K8S_AGENT_PROTECTED_NAMESPACES/WORKLOADS. `auth can-i --as` the ari-k8s SA: patch pods --subresource=resize,
  delete pods, patch PVCs, patch deployments, list statefulsets/services yes; list configmaps, patch statefulsets,
  delete PVCs no. Kustomization apps Ready (revision 96ededae).
- Not verified: the agent's write paths under the policy on stg (no live run there; stg is read-only from here).

## 2026-12-08 - verify builds the project and runs only the tests for the change (II-25920)

**Why.** Ayush reported that the stg GitHub agent "always" failed in
verify. The encrypted Temporal failure was
`opencode (ari-verify) timed out after 1155s ... and was killed`. Over every
execution stg still kept (77 runs, 2026-12-01 to 12-08), verify on
InfrastructureCore was killed in 10 of 26 runs; the median was about 950s,
and runs that finished took 148-1128s. OnCall-ARI-InfraCore-testing was
killed in 3 of 11 runs. Small repos took 30-193s. A killed verify carries
`inconclusive` into the proposal, so those changes reached the reviewer
with nothing verified. The default instruction told `ari-verify` to "run
this project's build/lint/test suite". One run made 10-11 bash calls of
95-280s each, under a 2-CPU limit that throttled 40% of CFS periods.
Earlier rounds raised the timeout (480 -> 900 -> 1200), added the build
cache, more memory and the no-loopback rule. None of them changed what verify
is asked to run, so the duration kept growing toward each new limit.

Ruled out on stg: the build-cache PVC (mounted, `.m2` 2.6G and warm), OOM,
orphaned processes, and agent code changes (staging had none from 12-03 to
12-07).

**Change.** `capabilities/verify.py` builds its default instruction from
`results["generate_change"]["changed_files"]`, listing up to 30 paths. It asks
for:
1. a whole-project build including test sources (Maven
   `mvn -o -q test-compile`, dropping `-o` only for a missing artifact), so
   that every caller broken by a changed signature still fails here;
2. only the tests named after the changed files plus the tests of their
   direct users, at most 10 classes, in one command (`-Dtest=...
   -Dsurefire.failIfNoSpecifiedTests=false`);
3. the build alone when no such tests exist;
4. at most 3 build or test commands in total.

The vendored-jar paragraph from 2026-09 stays as it was. A planner-supplied
`instruction` param is still used unchanged. The `verify` description in
`capabilities.yaml` and the `ari-verify` agent description say the same.

The full suite still runs: InfrastructureCore's
`.github/workflows/unit-test-on-pr.yml` runs `mvn -B clean test` and the
PowerMock profile on every pull request, including ARI's.

**Verified:** `tests/test_capabilities.py` has 4 new tests: the scoped
instruction and its file list, the 30-path cap, the no-file-list fallback,
and the planner instruction being kept. Full suite on Linux (Python 3.14):
1002 passed, 11 skipped. **Not yet verified live**: whether opencode keeps to
the scope and how far verify durations drop on stg. Check the verify
duration distribution on InfrastructureCore over a few days after this
reaches staging.

## 2026-12-09 - II-25740 on prod: eks-fluxcd ari-k8s to oncallari 0.3.23

- PR #31 merged into `main` (b30b8d2, 2026-12-08 16:54 UTC). Flux image automation moved prod's ari-agent-api and
  ari-k8s-agent-worker to `2612081706-main` (eks-fluxcd a9f9d15aa, 5012c97ad); both pods Running on prod, still on
  chart oncallari 0.3.13 (HelmRelease ari-k8s v10), which lacks the RBAC, protection env and admission policy the new
  code expects - the same gap stg had on 12-07.
- mcp-service side: insightfinder-mcp-service PR #93 (II-25883, merge f266ecc, 16:54 UTC) adds the new protocol
  (`kubernetes_change` actions incl. resize_pod/restart_rollout/expand_pvc, `query_result` listings, arik8s.yaml).
  Prod runs `mcp-service:2612081659-main` (insightfinder-mcp-service, -worker, nbc-insightfinder-mcp-service, pods
  started 17:06 UTC). Image built after the merge; not checked that the image's commit is exactly f266ecc.
- eks-fluxcd `main` working tree (fast-forwarded to 5fdb21e7a), uncommitted: `apps/prod/ari-k8s-values.yaml` chart
  0.3.13 -> 0.3.23 (what prod ari-oncall already runs) and `protection.admissionPolicy: true`, same as stg.
- Checked: `kustomize build --load-restrictor LoadRestrictionsNone apps/prod` gives ari-k8s 0.3.23 with the protection
  value; `helm template` of oncallari 0.3.23 (charts origin/main) with the built values adds only the
  ValidatingAdmissionPolicy ari-k8s-protected + binding to the current release's objects (PVC ari-k8s-task-store
  already exists and is Bound), plus K8S_AGENT_PROTECTED_* env and ALLOW_PLAINTEXT_TEMPORAL_PAYLOADS=false. Prod
  (EKS v1.36) serves admissionregistration.k8s.io/v1 ValidatingAdmissionPolicy.
- `protection.workloads` written out in full (it replaces the chart default): the default five plus
  `nbc-insightfinder-mcp-service`, which prod also runs. `nbc-insightfinder-mcp-server` left out, as the default
  leaves out `insightfinder-mcp-server`. helm template: the worker's K8S_AGENT_PROTECTED_WORKLOADS and the policy's
  protected list both carry `insightfinder/nbc-insightfinder-mcp-service`.
- Pushed by the user as eks-fluxcd f65c1b37e. Read-only check on prod 02:17-02:19 UTC: Kustomization apps applied
  f65c1b37e; HelmRelease ari-k8s v11 on oncallari 0.3.23, Ready (UpgradeSucceeded 02:19); ari-k8s-api and
  ari-k8s-worker pods restarted 02:18, Running/Ready, 0 restarts, worker logs worker_starting with no errors; policy
  ari-k8s-protected (generation 1, observedGeneration 1, no type-checking warnings) and its binding (Deny) exist;
  worker K8S_AGENT_PROTECTED_WORKLOADS includes insightfinder/nbc-insightfinder-mcp-service. `auth can-i --as` the
  ari-k8s SA: patch pods --subresource=resize, delete pods, patch PVCs, patch deployments, list statefulsets/services
  yes; list configmaps, patch statefulsets, delete PVCs no.
- Not verified: the agent's write paths under the policy on prod (no live run there; prod is read-only from here).

## 2026-12-09 - Repository code runs as an unprivileged uid, not root (II-25859)

Why: the 2026-12-03 security assessment (Option A, reviewed by Mustafa and
Maoyu) found that in the hosted product a tenant can point the agent at a
repository they wrote, and `verify` then ran that repository's build as root
in the shared worker container. From there it could read
`/proc/<worker>/environ` (the Temporal payload encryption key, which decrypts
every tenant's LLM key and PAT in Temporal history, and Temporal accepts
unauthenticated clients), every mirror in the repo cache, and poison the
shared build cache for other tenants' later runs. Verified on prod that day:
the worker is uid 0, the key is in its environment, `ptrace_scope` is 0.

What changed:
- `common/sandbox_user.py` (new). `SANDBOX_UID_RANGE` (Dockerfile.oncall sets
  `20000-20015` and creates one user per uid, each with its own group; ssh
  refuses a uid with no passwd entry) is a pool. `activities.execute_step`
  takes a lease around each step except `respond`: a free uid, the workspace
  cleaned of escaping symlinks and handed to it (0700), the uid recorded in a
  context variable. Every subprocess the step starts in that workspace runs
  as the uid with no supplementary groups, umask 077, and without the
  worker's service secrets (`SERVICE_SECRET_ENV` moved here from
  opencode_cli.py, still re-exported there).
- After each sandboxed subprocess, and at both ends of a lease, every process
  of that uid is killed (`kill(-1, SIGKILL)` from a helper running as the uid,
  repeated until /proc shows none). A build can leave a daemon behind; it
  must not survive into the next tenant's step on the same uid, or into the
  window where root writes into the workspace.
- Before root reads or writes inside a workspace repository code has had
  (opencode state, skills, the opencode config, the repository's own skill
  scan, the run_skill config), `prepare_for_root` reaps the uid and removes
  every symlink that resolves outside the workspace. Without this a build
  could leave `.opencode-state -> /root` and have root write and chown
  through it. `chown_tree` only ever uses `lchown` and refuses a top-level
  link. This relies on the host's `fs.protected_hardlinks=1` (default on
  every distro we run): with it a uid cannot hardlink a file it does not own,
  so the recursive chown cannot be pointed at one.
- opencode runs as the uid with HOME under `.opencode-state/home`; its
  config directory (still outside the repo, 0700) is handed to the uid.
- git: every command whose cwd is in the leased workspace runs as the uid,
  HOME=/nonexistent (root's HOME is unreadable to it and git treats an
  unreadable ~/.gitconfig as fatal), with `core.hooksPath=/dev/null` and
  `core.fsmonitor=false`. The push carries the PAT on its command line; this
  keeps a repository-written hook from running during it. The mirror
  (`default_branch`, `branch_exists`, fetch) and the clone from it stay root.
  "In the workspace" is decided on the path as written, never resolved:
  repository code can replace `<workspace>/repo` with a link to a directory
  of its own under /tmp, and resolving it would run git as root against
  that directory's `.git/config`.
- `git clone` now passes `--no-hardlinks`. A local clone from the mirror
  hardlinked the mirror's object files into the checkout; handing the
  checkout to the uid would have handed it those same inodes, which every
  other tenant's clone reads.
- Deploy keys: `clone()` no longer leaves `<workspace>/deploy_key` behind,
  and `push()` no longer writes `deploy_key_push` into the checkout. Both
  write an O_EXCL temp file beside the checkout, owned by the uid, removed
  in `finally`, and ssh gets `UserKnownHostsFile=/dev/null`.
- Repo cache root is 0700 (root only). Build cache: each repository gets
  its own HOME, `<build-cache>/repo-<sha256(url)[:20]>`, cleaned and handed to
  the step's uid before verify; the root is 0711. Old shared `.m2`/`.npm`
  directories at the root are no longer used and age out through the
  existing LRU eviction. The first verify per repository after deploy pays a
  cold dependency download.
- Chart (oncallari 0.3.24) and deploy/k8s: worker `securityContext` drops all
  capabilities except CHOWN, DAC_OVERRIDE, FOWNER, KILL, SETGID, SETUID,
  `allowPrivilegeEscalation: false`, seccomp RuntimeDefault. The worker
  cannot be `runAsNonRoot`: switching uid needs root.

Off by default outside the oncall image: no range, or a process that is not
root (local development, the k8s and jenkins images), leaves everything as it
was.

Accepted, not fixed: opencode itself runs as the uid and must read the
request's own LLM key, so repository code can read that key (finding F5; the
repository and the key belong to the same customer). Two concurrent verify
runs of the same repository: the second hands the build cache directory to
its own uid while the first may still be writing to it, so the first build
can fail on a permission error; rare at a concurrency of 2. Network egress
and Temporal authentication are separate follow-ups (phases 2 and 3 of the
assessment).

Verified on Windows (py 3.12, fcntl stubbed): the platform-independent
tests in `tests/test_sandbox_user.py` pass, and the existing
opencode_runtime, opencode_cli, git_ops, build_cache, run_skill and skills
suites show no new failures (the remaining ones are Windows-only: chmod,
symlink privilege, fcntl).

Verified live on test, 2026-12-09, image `2612090800-test` (merge b8de1e3
into `test`, chart still 0.3.23, so no securityContext yet): in the worker
`id` is root, `SANDBOX_UID_RANGE=20000-20015`, `ari-sandbox-20000..20015`
exist, `sandbox_user.enabled()` is True, `fs.protected_hardlinks` is 1.
`scripts/oncall_live_test.py card empty propose` against
OnCall-ARI-InfraCore-testing@dev with a PAT and a prompt that asks for the
build and tests: 3/3 PASS, propose 678 s, branch pushed. Snapshots of
/proc in the worker every 15 s (the image has no `ps`) showed every one of
these as uid 20000, none as root: opencode `ari-change` and `ari-verify`,
Maven's `java` with `-Dmaven.repo.local=<build-cache>/repo-aa19.../.m2/
repository`, `bash -c mvn -q test-compile`, the repository's own
`target/protoc-plugins/protoc-3.25.6-linux-x86_64.exe`, `git -c
core.hooksPath=/dev/null -c core.fsmonitor=false ... commit`, and the
reaper (`os.kill(-1, SIGKILL)`). The workspace and
`build-cache/repo-aa19943a9876dbe534fb` were uid 20000, 0700; sandbox root
0711, repo-cache 0700, build-cache root 0711. Ten minutes after the run no
process of any uid other than root was left. The first verify of a
repository downloads its dependencies again into its own directory; this
one did, inside the 678 s.

Worker log for the run (rechecked after MFA, 09:00Z): no `sandbox_*`
warning (no escaping symlink removed, no uid surviving a reap), no
permission or EACCES error. The two tracebacks are the `empty` scenario's
intended "working tree is unmodified" guard. One `subprocess_exit_recovered`
(08:31:47, the generate_change follow-up opencode call) is the existing
lost-child-exit watchdog from 2026-10-14 doing its job; not attributed to
this change (inferred, not proven). `opencode_slow_call` fired for
generate_change (212 s) and verify (437 s), each with a ~195 s gap before
the first tool call and no retry lines in opencode's own log; the same
shape was seen on test on 2026-12-04 before this change, so it is not
attributed to running as a sandbox uid either (also inferred).

Not yet verified at that point: the push itself, a deploy-key repository,
an npm repository, two requests at once on different uids, the full suite
on Linux (symlink, lchown and real-clone tests), and chart 0.3.24's
securityContext on a live pod (the push and the securityContext are
covered by the second round below).

Second round on test, same day, with chart 0.3.24's securityContext. The
HelmRelease `ari-oncall` was suspended (`flux suspend`) and upgraded by
hand from the branch's chart, because the charts PR was still in review;
it must be resumed once 0.3.24 is published and test-fluxcd is pinned to
it. In the pod: `CapEff=0xeb` (exactly CHOWN, DAC_OVERRIDE, FOWNER, KILL,
SETGID, SETUID), `NoNewPrivs=1`, `Seccomp=2`. A self-check inside it as
uid 20015: take_over chowned and removed a link to /proc/1/environ, the
child ran as 20015, could not read /proc/1/environ or the repo cache, and
a `sleep` it left behind was killed. A full bug-fix run on
OnCall-ARI-InfraCore-testing (a HikariPool incident prompt), `propose` +
`confirm --allow-writes`: both PASS (891 s, PR #72 opened through the
REST API). A /proc watcher at 0.2 s caught `git ... commit` and `git -c
core.hooksPath=/dev/null -c core.fsmonitor=false push` as uid 20000, verify
ran `mvn -o` (offline: the repository's own build cache from the first run
was reused), and the only root git processes were the mirror fetch and
the `--no-hardlinks` clone from it.

That watcher found a real leak. /proc in the worker is mounted without
`hidepid`, so every process's command line is readable by every uid, and
the PAT was on the command line of the mirror `git fetch`/`clone
--mirror` (root), of `git push` (sandbox uid), and of the
`git-remote-https` child git starts for each. A sandbox uid read pid 1's
cmdline in a check but was refused its environ. So another tenant's build
running at the same time (the main and interactive lanes can overlap)
could have read a PAT out of /proc. Fixed: `git_ops.credential_env` passes
the PAT as an `http.extraHeader` (`Authorization: Basic
base64(x-access-token:<pat>)`, what actions/checkout does) through
`GIT_CONFIG_COUNT`/`GIT_CONFIG_KEY_n`/`GIT_CONFIG_VALUE_n`, and clone,
push and the mirror clone/fetch all use the plain URL. `authed_url` stays
for the redaction tests and callers outside these paths. The watcher's own
log masked only the first occurrence and printed the test PAT once into the
session; the log was deleted from the pod and the PAT is being rotated.

Also from that self-check: `_uid_has_processes` counted zombies, so a
process the worker had killed but not yet waited for (an opencode killed on
timeout) made every reap retry five times and log
`sandbox_uid_processes_survived_reap`. Zombies (State Z/X) no longer count.

Merging into `test` also changed `slow_call_log_excerpt` (opencode_runtime,
test-only for now, not on main): it ran as root over the sandbox-owned
`.opencode-state` and opened every `*.log` there, so a `.log` that is a link
to `/proc/<worker>/environ` would have copied the worker's secrets into the
worker's own log. It now opens a log only with O_NOFOLLOW|O_NONBLOCK and only
if it is a regular file (regression test in tests/test_opencode_slow_call.py).
That fix exists only in the test merge commit b8de1e3: whoever promotes that
code to staging and main must carry it.

### Jenkins worker runs as non-root (same ticket, 2026-12-09)

The assessment's findings were about the oncall worker, which runs
repository code. The jenkins worker runs none (its opencode agents deny
bash, edit and webfetch and only call the target Jenkins's MCP tools), but
it still ran as root with no securityContext while holding the Temporal
payload key and AGENT_API_KEYS in its environment. Defense in depth, done
the way the k8s kind already is:
- `Dockerfile.jenkins`: `useradd --uid 10001 --create-home agent`,
  `USER 10001`. Everything the worker writes is under SANDBOX_ROOT (the
  request workspace with opencode's XDG state, the per-request
  `opencode.json`, the Jenkins CA bundle), an emptyDir in the chart that
  any uid can write; HOME is /home/agent.
- Chart oncallari 0.3.24 (same version as the oncall change, not yet
  published when this was added): `ariJenkinsAgent.worker.securityContext`
  with `runAsNonRoot`, `runAsUser`/`runAsGroup` 10001,
  `allowPrivilegeEscalation: false`, capabilities drop ALL, seccomp
  RuntimeDefault.
- Not `readOnlyRootFilesystem` (the k8s worker has it): opencode and node
  may write under HOME or /tmp outside the XDG overrides, and that has not
  been checked for this image. Add it later only after a live run with it.

Rollout order matters: the image must be non-root before an environment
takes chart 0.3.24, or an old root image would be forced to uid 10001
without a passwd entry or a writable HOME. The jenkins kind runs on test
and stg only. Not yet verified: a live jenkins request on test with the
new image and chart.

## 2026-12-09 - II-25901: the k8s agent supports every Kubernetes operation; guardrails move to mcp-service

**Decision (user, 2026-12-09).** InsightFinder puts the guardrail (what is allowed) in mcp-service, the caller. The
k8s agent only provides capabilities: every operation the Kubernetes API offers. Everything that restricted
capability in the agent goes: the protected namespaces/workloads (`tools/protection.py`, `K8S_AGENT_PROTECTED_*`),
the chart's ValidatingAdmissionPolicy `ari-k8s-protected`, the narrow RBAC, the "Never" list, and the typed actions'
safety refusals. Kept: the human approval step (process, not capability), Secret values are never shown, nothing
sensitive may leak through any path, and the agent must resist a leaked API key. Rollout (user): test first (deploy +
e2e), then stg, then prod; the staging/main PRs are merged and stg/prod deployed by the user only after mcp-service
says it is ready. Branch `II-25901-Add-all-capabilities-to-k8s-agent` (from origin/main b30b8d2), uncommitted.

**Security finding that shaped the design (verified read-only).** test, stg and prod ari-k8s have a public ingress,
auth was one static x-api-key, the same fixed test key is in plaintext in eks-fluxcd and test-fluxcd values, and
`confirm_pending_action` needed only that key plus the proposal id, so a key holder could propose and self-approve.
`temporalPayloadEncryptionKey` is also in plaintext there (found by the charts session; key names and lengths only).

**Typed actions: safety refusals become risks.** An action refuses only what is impossible or undefined (object
gone or deleting, the API cannot do it, the value is already in place), what the request does not state, or what
would be silently ineffective (a direct replica change under an autoscaler). Now risks instead of refusals: scale to
0 (critical); an autoscaler bound of 0 (critical); deleting a Deployment's only ready pod (critical); memory below
1.2 x usage or lowered with no usage sample (critical); CPU/memory above what the best node can give, or no matching
node (critical; values are written as requested, `clamped` always empty, no more clamping); expand_pvc of a
Git-rendered / non-claim-template / extra-owner / operator-managed PVC or beyond max(2x, +50Gi) (high; a
Git-rendered PVC grown in the cluster makes the next Helm upgrade fail until Git catches up); a startup probe time
over one hour or shorter than today's (high); resize_pod node fit (high). Approval-time re-checks of those safety
conditions are removed; real drift (uid, values changed by others, replaced pods) stays. set_startup_probe on a
container with no liveness probe stays REFUSED (user decision 2026-11-27, re-confirmed 2026-12-09 after briefly
being a high risk the same day): nothing restarts the container while it starts, so a startup probe gives no more
time and only adds restarts (a readiness copy would restart it when a dependency is down); the refusal points to a
generic operation for a probe the request spells out.

**Generic operation layer (`kube_operations`).** `tools/discovery.py` (aggregated discovery, legacy fallback, TTL
cache) resolves any kind incl. CRDs; `catalog.segment()` is path-safe instead of DNS-1123 (system:node works);
`tools/client.py` has sanitized verbs for create/update/patch (merge, strategic, json, server-side apply)/delete/
deletecollection (every DeleteOptions field in the body)/watch/logs/exec/attach/proxy/non-resource GETs.
propose_change tries the typed actions first; anything else (other kinds, nodes, cluster scope, no workload) is a
generic proposal: the model writes the operations after up to 3 bounded read rounds; code validates against
discovery, dry-runs what is dry-runnable, rates risk by verb and kind, and seals the exact operations (AES-256-GCM,
key `K8S_AGENT_SEALING_KEY`, proposal id as AAD, digest) so what executes is exactly what was approved. Proposal
metadata for the guardrail: `kubernetes_change`, `action`, `targets`, `verb`, `risk_tier`, `reversible`,
`touches_agent_itself` (`K8S_AGENT_SELF_NAMESPACE`, `K8S_AGENT_SELF_NAMES`), `touches_secrets`,
`operations_display`, dry-run results. Apply: uid/generation drift, stop at the first failure, `partially_applied` /
`applied_unverified`, no retry once a write was sent unless every op is traceable and every target unchanged.
New capability `read_resources` (get/list of any kind, logs, bounded watch, non-resource paths, `features`).
`action_result.approval` carries the verified approver when signed approvals are on.

**Leak controls.** One choke point (`client.clean()`) for generic reads: managedFields and last-applied dropped,
Secret values and TokenRequest tokens masked as `[MASKED len<16 hmac=...]` (HMAC under an HKDF subkey of the
sealing key, length bucketed), env values and `--flag value` args scrubbed. Values supplied in a request are shown
as `[SET len<..]` with no fingerprint (a review showed proposals could otherwise test guesses against a read's
fingerprint). A mask marker written back, also base64-encoded, is refused. What executes is shown as it is or not
proposed (exec/attach command and stdin, proxy path/query/body, container command/args/env values that scrubbing
would change are refused; secrets go through `$secretRef` / secretKeyRef). `$secretRef` values are resolved only
at execution, in memory. exec/attach/proxy output into a pod is scrubbed of the values of the pod's and its
namespace's Secrets (plain, base64 and escaped forms). deletecollection snapshots a digest of every matched uid
(cap 5,000). Dry runs are sent only where known to be honoured (built-in groups, or OpenAPI v3 declares dryRun);
otherwise `not_dry_runnable`. Connect subresources (proxy, exec, attach, portforward) are never reachable through
the object verbs (a proxied write ignores `?dryRun=All`). `tools/redact.py` is quadratic on long unbroken strings
(a sealed blob hung `finish()`); `stepkit.finish` carries sealed blobs, bare markers and booleans past it.

**Entry security (src/common/a2a_server, kind-agnostic, every control off until set; DEVELOPER_GUIDE §11).**
Constant-time API key comparison, `AGENT_API_KEYS_FILE`, optional key ids, bounded per-address failed-auth lockout,
`X-Forwarded-For` only from `AGENT_TRUSTED_PROXY_CIDRS`; signed request JWTs (`AGENT_AUTH_MODE`, EdDSA, lifetime
<= 300 s, single-use jti); signed approvals (`AGENT_APPROVAL_PUBLIC_KEYS`): a compact JWS bound to task, pending
action, the digest the agent recomputes from its stored artifact (whole-valued floats normalised to ints first),
approver and expiry, single use persisted in task metadata before the workflow starts; writes switch
(`AGENT_WRITES_ENABLED`, `AGENT_WRITES_SWITCH_FILE`, read on every confirmation, missing = off); `a2a_audit` log
events without keys, tokens, bodies or prompts. Start-up refuses half-configured controls, the same key for requests
and approvals, approval settings with no usable key, the public dev key beside any entry-security setting, and the
default audience in a JWT mode. Callers that confirm without an approval token (chat_gateway/a2a_client.py, the live
scripts, docs/examples clients) stop working against a deployment with approvals or jwt mode on; mcp-service must
mint the tokens (rows in K8S_AGENT_INTERFACE.md "Needed from other repositories").

**Version and feature detection.** `tools/features.py`: discovery, `/version`, the `kubernetes_feature_enabled`
metric from the API server (`/metrics`) and each node's kubelet (`nodes/{node}/proxy/metrics`), OpenAPI v3, then
the dry run; static table `configs/k8s/feature_gates.json` (321 gates, 1.30-1.37, generated by
`scripts/generate_feature_gates.py` from kubernetes/website commit 81c1bdff) only as fallback. resize_pod is judged
by the gates (API server and the pod's node kubelet) instead of a 1.35 floor, so 1.33/1.34 clusters and lagging node
groups work; memory under resizePolicy NotRequired is a risk; only Kubernetes' own rule (1.33: memory limit decrease
needs RestartContainer) is refused. Read-only on test (EKS 1.36.5, 12 nodes on kubelet 1.36.3): the metrics are
readable; about 15% of gates differ from or are missing in the docs table (EKS-specific gates, EKS overrides), so the
live metric always wins. test, prod and prod-standby run v1.36.5-eks; stg and eu were not reachable from here.

**Chart (charts repo).** Branch `II-25901-k8s-agent-api-key-secret` (oncallari 0.3.24, uncommitted, handed to the
charts session): `ariK8sAgent.agentApiKeysSecret {name, key}` supplies AGENT_API_KEYS from an existing Secret via
secretKeyRef (api + worker) and keeps it out of the release Secret; `agentApiKeys` remains a fallback; helm template
checked for the three cases, helm lint clean. Rotation (user decision): the user creates the Secret in
the fluxcd repo when deploying and sets arik8s_agent_api_key in the system's ARI config; nobody runs kubectl create
secret; deploying (test, stg, prod) is the user's job. The II-25901 chart changes (remove the
admission policy and protection values, wildcard ClusterRole, sealing key and self-identity env, entry-security env)
follow on their own branch after 0.3.24 merges. docs/examples/k8s-rbac.yaml is now the wildcard ClusterRole.

**Network findings (charts session, read-only on test/stg/prod, 2026-12-09).** mcp-service runs in the same cluster
and namespace as ari-k8s in all three, but mcp-service cannot call it there yet: a tenant agent's URL
goes through mcp-service app/utils/url_guard.py, which refuses private addresses on every request (mcp-service
session, 2026-12-09), so dropping the public ingress needs an mcp-service change first. Traefik sits behind an NLB with
externalTrafficPolicy=Cluster and no proxy protocol: the agent sees node IPs, never the caller's, so per-address
lockout (AGENT_AUTH_MAX_FAILURES) must stay off behind that ingress. NetworkPolicy is not enforced on these EKS
clusters (node agent --enable-network-policy=false), so it is not a control there.

**Decisions later the same day (user, 2026-12-09).**
- Layers: (1) typed actions for every kubectl convenience command (scale, autoscale, set image/env/resources/
  serviceaccount/selector/subject, rollout restart/undo/pause/resume, run, expose, debug, cordon/uncordon/drain,
  taint, label, annotate, delete (any kind, per-kind checks: Namespace contents and wait-until-gone, PVC/PV
  reclaimPolicy, CRD, RBAC/admission/APIService critical), create_* generators (secret, configmap, namespace,
  serviceaccount, role/clusterrole/bindings, quota, priorityclass, pdb, deployment, service, ingress, cronjob, job,
  token), certificate approve/deny, CronJob suspend/resume/create_job_from_cronjob, Flux reconcile/suspend/resume);
  (2) reads; (3) the generic kube_operations layer for kubectl's resource-generic commands (create -f, apply, patch,
  replace, edit, subresources) on any kind, each operation tagged with a category "<verb>:<Kind>[/<subresource>]"
  so guardrails can be as fine-grained as action names; (4) not done: client-only kubectl subcommands (config,
  completion, plugin, kustomize build) and the helm CLI (Helm releases are managed through Flux HelmRelease).
- Typed action names follow kubectl word order: scale, rollout_restart, rollout_undo, rollout_pause, rollout_resume,
  cordon, uncordon, drain, create_job_from_cronjob, ...; no aliases for the old names scale_replicas and
  restart_rollout (user: proposals pending across the deploy need not survive it).
- KEDA: a range is changed on the ScaledObject only; a KEDA-generated HPA (keda-hpa-*, owned by the ScaledObject) is
  reverted by KEDA within seconds, so a generic write to it is refused as ineffective and points to the
  ScaledObject; other controller-owned objects get a high risk naming the controller.
- mcp-service: what it allows, refuses or asks a person about is mcp-service's own design, not decided here (user).
  An early companion branch built from messages was deleted unmerged; the companion changes for integration tests
  are made later on a fresh branch from the interface document alone.
- docs/K8S_AGENT_INTERFACE.md is the reference for anyone using the agent: every capability, the contract, the
  facts each proposal carries, authentication and approval. It describes the current state only (user). The
  mcp-service companion changes are made from that document alone, as an external consumer would, to prove it is
  complete; questions it leaves open are fixed in the document. mcp-service developers adapt only through this
  document, so any change to the agent's behaviour or contract updates it in the same change, and it must be
  self-contained (incl. authentication, signed requests and the approval-digest recipe).

**Reviews.** Two independent Opus reviews: entry security found no bypass, forgery or leak (four low findings fixed:
unbounded lockout table, empty approval key set, dev key in api_key_or_jwt mode, default JWT audience); the generic
layer had seven reproduced defects (mask oracle, base64 marker bypass, proxy 4xx reported as not sent, exec output
showing mounted Secrets, deletecollection drift over 500 objects, escaped values in errors, proxy list body crash)
plus the aggregated-API dry-run gap, all fixed with tests; an automated review's finding that the approval display
hid exec commands is fixed (such proposals are refused).

**Live e2e script and fixtures.** `scripts/k8s_agent_live_test.py` signs requests and approvals per DEVELOPER_GUIDE
§11 when `E2E_JWT_PRIVATE_KEY_FILE` / `E2E_APPROVAL_PRIVATE_KEY_FILE` are set (`--make-keys DIR` writes throwaway
Ed25519 pairs, private keys never printed), and approves a generic proposal only when its verbs, kinds, names and
namespace are exactly what the scenario asked for in `ari-k8s-e2e`. New scenarios: generic ConfigMap
create/patch/delete, a Secret created through the agent (canary checked plain and base64 across every artifact),
masked Secret read, masked write-back refused, features, exec and exec Secret scrubbing, deletecollection by label,
StatefulSet scale through the generic path, scale to 0 / memory decrease / no clamp as critical risks, PVC
eligibility as proposal-time risks, signed-approval replay and unsigned confirmation (approvals on), request-token
reuse; node cordon and the writes switch only with `--allow-cluster-scope`. Removed: protected namespace/workload,
admission policy, refuse_pvc_helm, approval-time usage re-checks. The `rbac` scenario checks a representative
allow set (76 entries, `kubectl auth can-i`) with no deny list; its unit test understands wildcard rules. Fixtures
add `e2e-secret`, `e2e-exec`, `e2e-bulk-1..3`, `e2e-scale-sts`; `deploy/k8s-agent-e2e/agent.yaml` sets the worker's
sealing key (Secret `ari-k8s-agent-sealing`) and self identity. The script merges into test without conflicts
(git merge-file); README.md will conflict with test in the k8s row and the e2e paragraph. Not run live.

**Verified.** Full suite on Python 3.12: 2235 passed, 3 skipped, 0 failed (run by the lead after every change above). Fake API and stubbed transports only.
**Not verified.** Nothing ran against a cluster: aggregated discovery, server-side apply with a uid, proxy, a real
exec websocket, the OpenAPI dryRun lookup, pod Secret reads, the agent ServiceAccount's access to /metrics and
nodes/proxy, signed approvals end to end, multi-version kind runs. No image built, nothing deployed.

**Typed actions restored and renamed (2026-12-09).** Restored from II-25740 (cd8bddc, a92bd7c, f6a97d6, 80cd84c,
178afbb): StatefulSet/DaemonSet restart, pod delete and image change; StatefulSet scale; StatefulSet/DaemonSet
resources and startup probe; rollback; pause/resume; CronJob suspend/resume. New: create_job_from_cronjob,
cordon/uncordon/drain. Safety refusals became risks; uid binding, drift checks and the field-owner retry stay.
Names follow kubectl order (scale, rollout_restart, rollout_undo, rollout_pause, rollout_resume, cordon, uncordon,
drain, create_job_from_cronjob); the old names are not accepted (no aliases, user decision). Typed proposals carry kubernetes_change, targets, verbs, categories, reversible,
touches_agent_itself (critical only when K8S_AGENT_SELF_NAMES is set or the agent's own pod is evicted, otherwise
high), touches_secrets. Routing: typed actions first for Deployment/StatefulSet/DaemonSet/CronJob/Node, the generic
path when the extraction answers "other". On kind the static catalog rejected pods/eviction, so drain resolves the
kind through live discovery. Waits in tools/rollout.py read POLL_SECONDS at call time. Verified: full suite 2961
passed / 111 skipped on 3.12; kind integration 5 passed on a local v1.37 cluster. Not verified: anything on test,
StatefulSet/DaemonSet set_image and DaemonSet pod delete on a real server, a budget-blocked drain; a retried
run-now whose first Job was already pruned starts a second run.

**query_resources lists any served kind (2026-12-09).** Kinds outside the catalog resolve through discovery and are
listed from the API server's own Table (Kube.list_table, client.clean_table, tools/table_read.py); a server that
prints no Table gets name, namespace, age and top-level scalars. Secrets list as name, type and key count (the
refusal is gone). Rows keep only name, namespace and creation time: a real server's row object carries the
last-applied annotation, which for a Secret is its data in clear. Columns whose header names a secret are masked
whole (redact.names_secret_column). Types come from the cells (a real server declares a Secret's Data column as
string but sends integers); new column type age; result fields api_version and source. Node kubeletVersion outside
the version pattern reads as unknown. Verified: unit tests, and 17 kind tests on a local v1.37 cluster. Not
verified: live e2e, an aggregated API with no Table, planner routing of listing requests (meta.py still sends custom
resources and Secrets to read_resources). Known gap: node labels are not bounded in node_view.

**Leak controls, second pass (2026-12-09).** tools/redact.py and common/redaction.py rewritten to run in linear
time (old: 10 s on 2,000 characters of repeated "password", over 60 s on 8,000; new: 0.4-0.9 s per MB), fuzzed
against the old modules (same output with the new rules off, never scrubs less with them on, idempotent). New
patterns: JWT, AWS, GitHub, GitLab, Slack, Google, Stripe, npm, PyPI, Vault, SendGrid, Twilio, Docker Hub,
kubeconfig keys, Docker auth, URL passwords, webhook URLs, passphrase, DSN, connection strings; random-looking
values only next to a secret word. common/redaction.py now also scrubs password=-style values of 8+ characters in
every agent kind's spans and failure text (behaviour change for oncall and jenkins: stricter only).
tests/test_k8s_leak_sweep.py plants a canary per secret site and checks results, artifacts, prompts, structlog,
stdlib logs, exceptions, spans and Temporal history. It found one leak, fixed: a failed read re-raised the client's
ApiException with the raw response body, which reached the activity failure in Temporal history and the worker log;
read._retry now re-raises it as an ApiException with the same status and a scrubbed body. A kind-agnostic backstop
in activities.execute_step was tried and dropped: it changed exception types for every agent kind (4 oncall/common
tests failed). Not verified: payload-codec histories, request-supplied secrets, a real cluster.

**mcp-service companion branch (2026-12-09).** The first companion branch (signed requests/approvals, rendering, names) was
built from the lead's messages; it was deleted unmerged. Integration changes are redone at the end on a fresh branch,
by a consumer that reads only docs/K8S_AGENT_INTERFACE.md. mcp-service decides its own guardrails.

**Phase 2 in progress (2026-12-09).** Remaining kubectl convenience commands as typed actions: autoscale, set_env,
set_service_account/selector/subject, scale for any /scale resource, run, expose, debug, taint, label, annotate;
delete (any kind, per-kind checks), create_* generators, certificate approve/deny; Flux reconcile/suspend/resume
with find_workload resolution of Flux objects.

**kubectl coverage, capability matrix, categories, controller-owned targets (2026-12-09).** New read_resources reads:
describe, explain, wait/rollout-status (bounded watches, at most 300 s and never past the step; the step timeout is
now 420 s), diff (server-side dry run only where it is known to be honoured; otherwise refused), top,
rollout-history, can-i/can-i-list/whoami (about the agent only; any other-identity field is refused). New generic
verb portforward (one bounded raw TCP exchange; payload shown verbatim; output scrubbed and fenced; binary not
returned); proxy stays HTTP. cp is lowered to exec (text only; content passed as an argument, not stdin).
TokenReview and SubjectAccessReview are generic operations without a name and are never dry-run: their dry run
answers for real (seen on kind 1.37); core bindings likewise. Every generic operation has a category
"<verb>:<Kind>[/<subresource>]" (server-side apply is "apply:", connect verbs omit the subresource), listed in
pending_action.categories. Changing a KEDA-generated HPA is refused, naming the ScaledObject; any other
controller-owned target gets a high risk naming its controller. docs/K8S_CAPABILITY_MATRIX.md (126 rows) is checked
by tests/test_k8s_capability_matrix.py. The kube_operations prompt now teaches portforward and cp. Finding: on kind
about 1 in 12 execs whose stdin was written and closed at once lost the data (fix in progress). Raw reads of
/logs/* and /debug/* are being moved behind approval (an automated review flagged them as unapproved reads).
Verified: unit tests (247 new), kind integration (9, three runs), full suite on 3.12 (2961 passed, 111 skipped);
after the prompt edits, the k8s tests pass (2029 passed). Not verified: test cluster, worker RBAC for the new
paths, real-model routing to the new reads and verbs.

**Local full-stack security e2e (2026-12-09).** tests/integration/fullstack (run with FULLSTACK=1; scripts/local_fullstack.py
up/status/down) runs the real API process with each entry-security configuration and the worker as a pod in a local
kind cluster (images imported with docker save | ctr import because kind load fails on Docker Desktop's
multi-platform store; Temporal on 127.0.0.1:17233; a fake LLM routed by base_url path). It covers authentication
(uniform 401s, every JWT refusal reason in the audit log), 14 start-up refusals, signed approvals (happy path and 12
refusals with the cluster checked unchanged), the writes switch (hot flip, invalid or missing file counts as off),
lockout, generic and typed change paths, Secret masking, and a leak scan of every log, task, Temporal history and
prompt. Result: 75 passed in a warm and a cold run. Found: uvicorn's default proxy headers trusted X-Forwarded-For
from a loopback peer, which evaded the lockout and faked the audit client_ip. Fixed: Dockerfile.api and
deploy/k8s-agent-e2e/agent.yaml run uvicorn with --no-proxy-headers (tests/test_api_image_flags.py), the guide says to
keep it; the chart's k8s API command overrides the image CMD and needs the same flag (sent to the chart branch). Also
found: a confirmation to a finished or cancelled task is refused by the A2A SDK before the executor, so it gets no
task-phase audit event (documented in DEVELOPER_GUIDE section 11). Not verified: traces, the writes switch through a
ConfigMap mount, the API as a pod.

**Flux typed actions (2026-12-09).** flux_reconcile, flux_suspend and flux_resume (actions/flux.py, tools/flux.py) for
HelmRelease, Kustomization and the Flux sources, at the version the cluster serves. Reconcile writes
reconcile.fluxcd.io/requestedAt (plus forceAt/resetAt for --force/--reset, HelmRelease only) with the value fixed in the
proposal; --with-source follows the CLI's chain (up to 120 s per link, a failed link gives partially_applied). Resume also
writes requestedAt so verification can see it handled. Verification waits for lastHandledReconcileAt and reads Ready.
find_workload has a code-only flux scope (a workload kind before the name keeps the request with the workload).
Suspending the agent's own Kustomization is high, not critical (it writes none of the agent's objects). Verified: 75 unit
tests; 6 kind tests with only the Flux CRDs and simulated controller status; full suite 3191 passed. Not verified: real
Flux controllers, whether spec.suspend survives a parent Kustomization's reconcile.

**Raw reads narrowed; leak sweep extended (2026-12-09).** Unapproved raw reads serve only /version, /healthz, /livez,
/readyz, /metrics*, /openapi/*, /api, /apis and the public OIDC discovery paths (/.well-known/openid-configuration,
/openid/v1/jwks). Every other non-resource path (/logs, /debug incl. pprof, /flagz, /statusz, ...) is an approved generic
get operation: category get:nonresource/<segment>, never dry-run, high, scrubbed, bounded to 64 KB, binary answers
return only their size (an automated security review flagged unapproved reads of these paths; /flagz lists key file
paths, etcd endpoints and the auth setup). The leak sweep covers portforward, cp, TokenReview, the non-resource get and
the new reads, success and error paths, on every surface. Matrix: support value "typed" checked against the registry
(55 rows), Flux rows point to the Flux actions. Exec/attach stdin race: not fixed; about 2,000 kind runs gave 3 losses,
all under CPU throttling or shared-host load; cp into a container passes the content as an argument, not stdin.
Incident during the work: a bulk character replacement briefly changed section-sign characters in 25 files across the
repo; all were restored (tracked files outside this change now diff empty against HEAD; in changed files no
section-sign-to-backtick substitution remains, checked by a script over git diff). Verified: full suite 3192 passed;
kind 40 passed, 2 need a two-worker cluster (not run). Not verified: those two kind tests.

**Request-level typed actions (2026-12-09).** actions/request_level.py routes requests that no workload-level typed action
takes: a code gate on the request's own words (negation and reported-speech aware) first, then one extraction call
offering only the matching specs; "other"/"none" falls back to kube_operations. New actions: delete (any kind via
discovery; by name, selector or "all"; up to 20 objects one by one with uid preconditions, more under a selector as one
deletecollection; propagation and grace period from the request, options in the body; per-kind blast radius: namespace
contents by kind and count, PVC/PV reclaim policy, CRD resource counts, critical for nodes, RBAC, admission objects,
APIService, StorageClass, PriorityClass; waits until gone or reports finalizers and namespace conditions; a workload's
pod goes to delete_pod); 17 create_* generators (manifests built in code from quoted values, kubectl-create semantics,
replace only on request; create_token never dry-run, token masked; RBAC wildcards, escalate/bind/impersonate and
cluster-admin bindings critical); certificate_approve/certificate_deny (subject parsed from the request's PEM, critical
for privileged client certificates). Security fix during review: every request-level action seals operations,
snapshot, targets and created_at under the proposal id; apply only unseals and refuses a missing, altered or foreign seal
(an automated review flagged plain operations trusted from the confirmation). Kind 1.37 finding: the API server refuses a
kube-apiserver-client CSR for system:masters. Verified: 116 unit tests, 7 kind tests. Not verified: live e2e; on kind,
node/webhook/APIService/StorageClass/PriorityClass deletes, docker-registry/tls Secrets, ingress/cronjob/priorityclass
creates. Seen: one-off full-suite failures in other files that pass alone (order-dependent, cause not yet found).

**Phase 2A typed kubectl convenience actions (2026-12-09).** label, annotate, taint, set_env, set_service_account,
set_selector, set_subject, autoscale, expose, run, debug (ephemeral container, node debug pod, copy of a pod) and scale
for any kind with a /scale subresource (actions/planned.py and one module per action). Code builds the exact
operations from the request's quoted values; dry_run_operations checks them; they travel sealed; apply runs
kube_operations.apply plus the action's own check (HPA conditions, ready endpoints, pod running, NoExecute evictions,
scale status). Like every operation-based action they need K8S_AGENT_SEALING_KEY. categories are sorted on every
proposal and typed proposals carry operations_display. Kind finding: the API server drops empty lists, so an empty
taint or subject list is sent as null. Verified: 78 unit tests, 9 kind tests on a 1+2-node v1.37 cluster, full suite
3245 passed / 128 skipped. Not verified: live run on test, HPA success with metrics-server, scale/HPA on a custom
resource, LoadBalancer expose.

**Live e2e and full-stack brought up to all capabilities (2026-12-09).** scripts/k8s_agent_live_test.py: the approval
guard checks typed and generic proposals (action, verbs, categories, every target's kind/name/namespace); targets must be
in ari-k8s-e2e, and cluster-scoped targets need --allow-cluster-scope, must be named by the scenario and be its node, a
review, a non-resource path or an e2e* object. About 65 new scenarios cover every typed action, generic verb and read;
every request lives in a PROMPTS table, and tests/test_k8s_live_script.py checks each against the agent's own gates and
checks that every action, verb and read has a scenario. Never approved by the script: an Ingress create and a
cluster-admin binding; drain is approved only when every evicted pod is in ari-k8s-e2e. New fixtures in
deploy/k8s-agent-e2e/fixtures.yaml (e2e-rollout, e2e-http, e2e-attach, e2e-sa and its token, a Role and RoleBinding) and
a separate fixtures-flux.yaml (GitRepository, Kustomization, HelmRepository, HelmRelease with podinfo; needs the Flux
CRDs; may need spec.serviceAccountName if test-fluxcd forces one). Full-stack: generic-path tests answer "other"
explicitly; typed request-level tests added (test_request_level_actions.py, typed create_secret cases). Verified: unit
suite 3602 passed; full-stack 82 passed on a local kind cluster with the image matching the tree; fixtures.yaml applied on
kind. Not verified: no live run on test; Flux fixtures not applied on test.

**Integration cleanup (2026-12-09).** The planned actions and the request-level actions share one base
(planned.PlannedAction; request_level.RequestAction is a subclass; scale inherits it for kinds other than Deployment and
StatefulSet). Every proposal of sealed operations, generic ones included, is applied by kube_operations.apply, with
per-action hooks (verbs, check reading the sealed copy, in_place, sealed_drift, max_check_seconds). Seal checks: id,
targets, created_at, declared verbs; a stripped seal is refused because routing is decided by the action and its target
kind. Request-level action_result has top-level operations and applied counts (already_at_target on a retry); a retried
create_token is partially_applied; delete and certificate check details are under verification.check. controller_facts
gives the "will overwrite" risk only for fields the owning controller writes (checked on kind 1.37); template-made pods
and Jobs get a note that replacements will not carry the change. Renames to match action names: scale.py,
rollout_restart.py, rollout_pause.py, rollout_undo.py, CreateJobFromCronJob and others, the asks_* helpers,
test_k8s_cronjob_routing.py / test_k8s_node_routing.py. Flaky a2a audit test: its "caf" needle matched uuid hex (3 in
36 runs); it now checks the exact value. Other reported one-off failures did not reproduce in about 100 stress and full
runs (unresolved, not fixed). Verified: full suite 3602 passed in plain and shuffled runs; kind 1+2 nodes 43 passed,
6 Flux skips.

## 2026-12-09 - docs/K8S_AGENT_INTERFACE.md rewritten as the caller's reference

What changed: docs/K8S_AGENT_INTERFACE.md is rewritten as the self-contained integration reference for the agent's
caller, with a table of contents: overview, the A2A contract (endpoints, message shape, task states, artifacts,
confirm/decline, what a FAILED confirmation means, timeouts, follow-ups, HTTP errors), authentication and approval in
full (API keys, request JWTs, approval tokens, the digest recipe and worked example moved here from DEVELOPER_GUIDE
section 11, single use, writes switch, lockout, every refusal text, key rotation, minting code), each capability with
its artifact fields, every action of the registry with its statuses, the proposal and result references, secrets and
fencing, version support, worked JSON examples taken from the test fakes, and limits. The change log and the "Needed
from other repositories" table are gone; the document states current behaviour only. DEVELOPER_GUIDE section 10 is cut
to an operator summary pointing to the interface document, and section 11's caller subsections (API keys, signed
request tokens, signed approvals) are replaced by a pointer; the operator settings, audit log, rotation and deployment
notes stay. Pointers updated in README.md, deploy/k8s-agent-e2e/README.md, docs/K8S_CAPABILITY_MATRIX.md (one sentence:
a server-side apply's category is apply:<Kind>), and comments in tests/test_a2a_security_approvals.py,
tests/test_k8s_live_script.py and tests/integration/fullstack/helpers.py.

Corrections against the code (the old interface doc or DEVELOPER_GUIDE section 10 said otherwise):
- A confirmation carries only confirm_pending_action.id (and approval_token); the agent applies the proposal from its own
  task store. sealed_operations/operations_digest are not passed back; they matter only for the approval digest.
- read_resources' step allows 420 s (not 240 s); a wait gets at most 300 s and what is left of the step less 30 s.
- verification_unavailable is a status of directly applied typed actions only; sealed proposals report applied_unverified.
- set_env/set_service_account on a Deployment cannot end reverted (the sealed rollout watch has no target to compare);
  on a StatefulSet/DaemonSet the rollout statuses are succeeded/in_progress/applied_unverified.
- create_deployment has no status "failed"; it reports the Deployment's rollout statuses.
- A request-level proposal's snapshot is the full snapshot, not {"sealed": true}.
- query_resources and read_resources refusals publish no artifact (only propose_change's refusal is an artifact).
- DEVELOPER_GUIDE section 10 said values are clamped and replicas never go below 1; neither holds (clamped is always
  empty; 0 is a critical risk). Skill name is "Kubernetes Operations".
- An apply-time refusal reaches the caller only through the model-written status message; only the API process's
  refusals (writes switch, unknown id, approval token, single-use record) are fixed texts.
- The digest worked example's canonical string is 147 characters / 148 bytes (the guide said 156 / 157); the digest
  itself was right.
- A secret-named key outside a Secret reads [REDACTED], not [MASKED ...]; env values are redacted only when their name
  names a secret.

Found while verifying (code reading, not exercised): a second confirmation sent while a confirmed change is still
running is not deduplicated; it fails the task (approval "already confirmed", or an internal error from the duplicate
workflow id) while the first run continues, so its action_result may not be published. Documented as "send a
confirmation once"; possibly worth a fix in the executor.

Verified: full suite on Python 3.12, 3602 passed, 134 skipped (after the last edit). By script: section anchors resolve;
every ACTIONS name and every status literal in src/k8s_agent appears in the document; the digest snippet and worked
example in the document reproduce the pinned canonical string and digest; every approval refusal text and the
executor's fixed texts appear verbatim; gitleaks finds nothing. With the API test fakes (scratch tests, not added to
the suite): a plain message on a paused task ends that task and a later confirmation gets 400 UNSUPPORTED_OPERATION; a
message without a data part gets HTTP 500 INTERNAL. Not verified: the duplicate-confirmation behaviour (code reading
only); the document states only that confirmations are not deduplicated.

**Security review fixes (2026-12-09).** (1) Proposals are never cut: operations_display is shown whole or the proposal is
refused past the display cap (see the follow-up below); each operation carries "executes" (containers, volumes, host namespaces,
ServiceAccount, RBAC, webhooks) taken from the body, and an operation in which scrubbing would alter any of it is
refused. A valid image reference under image/images and a volume's secretName are no longer pattern-redacted. (2) No
guess oracle: a write that sets a value reads hide is not_dry_runnable and diff refuses it; data writes to immutable
Secrets/ConfigMaps and creates of an existing Secret are refused at proposal; dry-run applies are forced; a 409/422 on
such writes is one fixed text. (3) Directly applied typed proposals seal their action, snapshot, target and created_at
(sealed_action, action_digest); apply uses only the sealed copy (set_image had applied the redacted image). (4) Text a
pod produced (logs, termination and waiting messages, events about pods) is scrubbed of the pod's Secret values in
unapproved reads, or withheld when those cannot be read (client.PodText, at most 50 pods per answer). (5) The k8s API
does not start with the development key, with no key, or without approval keys unless
AGENT_ALLOW_UNSIGNED_APPROVALS=true (user decision: an explicit opt-out switch). (6) Shared executor, all kinds: a
request that is not a valid confirmation leaves the task paused; a valid confirmation is recorded as used before the
change starts, with or without signed approvals; a confirmation while the task runs is a no-op; a message without a
data part is HTTP 400. (7) Every k8s capability leaves through stepkit.scrubbed_errors. Verified: unit suite 3734
passed; kind 41 passed (2 need two workers, 6 Flux skips); the reviewer's oracle and truncation scripts re-run on kind.
Not verified: full-stack (expectations updated, not run), live e2e on test. Known gaps: an approved unforced apply still
ends done or failed by value; after a failed reconcile a task stays WORKING; objects larger than the display cap cannot
be proposed.

**Correctness review fixes (2026-12-09).** A retried apply that finds the result in place reports partially_applied
unless the action reads its own mark (only certificate approve/deny, via its condition's reason and time); delete and
the generators do not retry after a failure before the first send. Each extracted value must be written beside its own
field in the request (shared policy.labelled / policy.quote_binds): a model that swaps a Secret's keys, a quota's
values, a limit and a request, an autoscaler min and max, or names another container is refused. Delete reads its kind
and names from its own clause ("remove X from <kind> <name>" is not a delete); a model-given kind must be written unless
it is the resolved object's; set_subject's direction must match the request's verb. One RBAC rating table
(cluster-admin, everyone subjects, wildcard/escalate/bind/impersonate) in operations.py is used by generic writes, the
generators and set_subject; CSR approval for a user bound to cluster-admin is critical. Deleting a Flux Kustomization or
HelmRelease states what Flux deletes and sets touches_agent_itself when the agent is in its inventory. Drain and taint
find the agent's pod from K8S_AGENT_SELF_NAMESPACE/NAMES. label/annotate/planned scale compare only the fields they write
on a first attempt; planned.listing pages through up to 5,000 objects (list_objects tool) and refuses past that; capped
risk counts say "1000+". set_env, set_service_account and set_resources refuse a paused Deployment or OnDelete. Typed
Deployment scale is uid-bound (kind: a wrong uid gets 409 from /scale). A collection delete of a controller's pods is
judged by the approved uids; all-namespaces queries are not narrowed; a size inside a PVC's name is ignored; CRD
resources are counted at a served version. Verified: full suite 3738 passed / 137 skipped. Not verified: Flux behaviour
when a suspended object is deleted; the CSR condition round trip on a real API server.

**Display cap, retry honesty, RBAC diff (2026-12-09, follow-up).** User decision: never cut, with the cap as large as an
object can travel. A proposal is refused past 262,144 characters (256 KiB), counting operations_display with the dry
runs' diffs, the targets' states, risks and targets. The figure is what the workflow carries end to end: one Temporal
payload (2 MiB) holds the proposal twice (artifact and data), each copy with the hex-sealed operations (seal limit
256 KiB of plaintext) beside the display; 1.5 MB, the first figure considered, cannot travel. Raising it would need the
result to carry the proposal once, a denser seal encoding and a larger seal limit. The response step's prompt gets a
bounded copy that says it is bounded (AgentMeta.prompt_view, kind-agnostic, default off; stepkit.prompt_view for k8s). A
diff read refuses an operation over 30,000 characters as shown. A retried delete_pod or rollout_undo that finds its
result in place returns partially_applied with the operation unknown and claims nothing (user decision: retries report
honestly; only certificate approve/deny can prove its own mark). JSON-patch and merge-patch RBAC writes are rated on the
object they leave behind, each reason shown once, in proposals and diff reads alike. Verified: unit suite 3753 passed
(two full runs). Final kind and full-stack runs: see the verification entry below.

**Final verification (2026-12-09, after all review fixes).** Unit suite: 3753 passed, 137 skipped, three runs. Local
full-stack suite (FULLSTACK=1, real API process, worker pod in kind, Temporal): 85 passed. Kind integration suite on
throwaway 1 control plane + 2 worker clusters with the Flux CRDs: 49 of 49 on each of v1.30.13, v1.33.12, v1.35.8 and
v1.37.0 (two kind tests were made version-aware: whoami's credential id exists from 1.32, /flagz only with the
ComponentFlagz gate). gitleaks over the tree: no findings outside gitignored files; fake test secrets carry inline
gitleaks:allow markers so the repo's gitleaks pre-commit hook passes. Chart (charts repo branch
II-25901-k8s-agent-api-key-secret): env names match the code, --no-proxy-headers, wildcard ClusterRole behind
rbac.allowClusterAdmin; the unsigned-approvals opt-out value was requested from the chart session. Not verified: any run
on the test environment (deploys are the user's), the mcp-service side (to be built later from
docs/K8S_AGENT_INTERFACE.md alone), real Flux controllers, metrics-server-backed HPA success. Known gaps: objects over
the 256 KiB display cap cannot be proposed in one operation; exec/attach stdin can rarely lose data under CPU load; an
approved unforced apply ends done or failed by value; three one-off test failures seen during parallel editing never
reproduced afterwards.

**Interface doc: which keys a caller holds (2026-12-11).** docs/K8S_AGENT_INTERFACE.md section 3.1 gains a table of the
keys a caller needs per AGENT_AUTH_MODE: with api_key (the default) the caller holds one private key, the approval key;
only a caller that sends request tokens (jwt, or api_key_or_jwt used with tokens) holds a second, different request key.
It also says why approvals must never be signed with the request key (the component that signs every call could then
approve its own proposals) and where the approval key should live. Section 3.4 and the minting example in 3.11 now say
the same; the earlier wording read as if two keys were always required. No code or chart change: the agent's
same-key start-up check and the chart's render check already apply only when JWT public keys are configured
(approval_token.py _shared_with_request_keys; charts _helpers.tpl). Verified: tests/test_a2a_security_approvals.py and
tests/test_k8s_live_script.py, 589 passed. Not verified: a doc-only consumer read of the new text.

**Pre-commit verification and chart version (2026-12-11).** Re-run before committing II-25901: unit suite
`uv run --frozen --all-extras pytest tests` 3753 passed, 137 skipped; kind suite on a throwaway v1.37.0 cluster (1
control plane + 2 workers) 43 passed, and the 6 Flux tests passed after the flux2 v2.10.2 CRDs were applied (49 of 49);
the cluster was deleted afterwards. Chart: charts main took oncallari 0.3.24 for an unrelated change (II-25859, on-call
worker capabilities), so the k8s agent chart branch was moved onto origin/main and is now oncallari 0.3.25; helm lint
clean, helm template renders with default values and with a test-style and a production-style ariK8sAgent values set.
Known test-runner gap (pre-existing, also on origin/main): a bare `pytest` from the repo root fails two tests
(test_a2a_agent_card code_analysis_fix skill, test_a2a_executor publish_result) that pass under `pytest tests`; not
investigated. Not verified: anything on the test environment.

**Merged into test (2026-12-11).** II-25901 merged into `test` (conflicts only in README.md, docs/DEVELOPER_GUIDE.md
and docs/MEMORY.md, resolved by keeping both sides; the README's short k8s live-script paragraph replaced by the full
one). Chart: charts PR #123 merged into main (821db72), so oncallari 0.3.25 is the chart for the test deploy. Verified:
`pytest tests` on the merge 3851 passed, 137 skipped, 1 failed: tests/test_sandbox_user.py
test_each_repository_gets_its_own_build_cache_home, which fails the same way on origin/test alone on macOS (not
investigated). Not verified: the deploy and live e2e on test.

**Deployed to test (2026-12-11).** test-fluxcd c71d0108: ari-k8s on oncallari 0.3.25 with its own Secret
`ari-k8s-agent-keys` (AGENT_API_KEYS, K8S_AGENT_SEALING_KEY, TEMPORAL_PAYLOAD_ENCRYPTION_KEY; created by hand, not in
git, new values), API keys mounted as a file, approvals.allowUnsigned true (until mcp-service signs approvals), audit
log on, writes switch ConfigMap `ari-k8s-writes-switch`; ari-coordinator's k8s entry reads the key from that Secret.
The shared ari-agent-api-key and the earlier per-kind encryption key are no longer used by ari-k8s (both had been in
test-fluxcd's git history in plaintext). Findings: (1) image automation pushed the new images before the chart bump,
so the new API refused to start (no approval keys) until the release moved to 0.3.25; (2) the release Secret
ari-k8s-secret kept AGENT_API_KEYS and TEMPORAL_PAYLOAD_ENCRYPTION_KEY from the first install (server-side apply by
the helm CLI owned them, helm-controller could not remove them), so the old shared key reached the API through
envFrom and was accepted next to the new one (api_keys_reloaded keys=2; an external caller used it once). The two
keys were removed by hand; after the reloader restart the API logs keys=1. Any release first installed with the helm
CLI and later managed by Flux needs the same check after upgrading. Verified: pods Running, coordinator reports k8s
available, agent card 200, unauthenticated call 401. Not verified: live e2e, a call from mcp-service with the new key.

**Live e2e on test, first full run (2026-12-11).** `scripts/k8s_agent_live_test.py --allow-writes` (no cluster scope) through
kubectl proxy against the deployed test agent (chart 0.3.25, images 2612110612-test), fixtures.yaml and fixtures-flux.yaml
applied with kubectl: 157 scenarios, 134 passed, 9 failed, 14 skipped (11 need --allow-cluster-scope, 2 need signed
approvals, writes_switch needs cluster scope). Every approved write was read back and put back; no failed scenario
changed a fixture. The nine, each rerun alone:
- Agent fixes (this entry, unit-tested, not yet verified live: need a new image):
  - attach: the generic operations format never named `stdin`, so the model wrote an attach with nothing to send
    (seen in the proposal); `kube_operations._FORMAT` now lists it.
  - read_diff: the diff read's operation did not list the patch types, and the model wrote `strategic-merge-patch` and
    then `application/merge-patch+json`; the read prompt lists them and `operations.normalize` maps kubectl's long
    names and the patch content types to merge / strategic / json / apply.
  - health_probe_kills: the kubelet's event spam filter stops updating a repeating Killing event (on test a
    startup-probe crash loop's event stopped at 6 of 9 kills, a few minutes in), so a container killed again and again
    had no kill event inside its last run and was reported `not_recorded` (startup) or nothing (liveness, exit 0).
    `kill_cause` now falls back to the newest kill of the same pod and container seen since the pod was created, for a
    run that ended with a signal or with exit 0 after restarts, marked `kill_recorded_for: an_earlier_run` (interface
    doc updated). The existing StatefulSet same-name test now sets the pod's creation time its comment describes.
    On fresh fixtures the liveness case passed live before the fix; the startup case failed live with the event 10
    minutes older than the last run.
- Script fixes: late_delete_pod_orphaned expected "is a bare pod", a message src never had; the agent's refusal
  ("no longer a pod of Deployment e2e-plain (now: no workload)") is now expected, and it passed rerun. masked_write_back
  wrote "token set to exactly ...", which the generator's key=value check refuses before the mask check; the prompt is
  now kubectl's --from-literal form, and it passed rerun with the masked-value refusal.
- Model choices (claude-haiku-5-5), not changed: ambiguous guessed e2e-web once (cancelled) and passed rerun;
  configmap_lifecycle's replace step was written as a generic update twice instead of create_configmap with replace;
  read_top was answered by a catalog query sorted by memory (valid rows) instead of a top read, twice.
- Timing: retry_done_by_someone_else needs kubectl's growth inside the 10 s retry wait; it took 11 s once (the agent's
  retry wrote first) and 8 s on the rerun, which passed.
Also verified: the new mcp-service API key authenticates (auth scenario). Not verified: cluster-scope scenarios, signed
approvals, the three agent fixes live.

Follow-up the same day, images 2612111054-test (3c0f645): read_diff and health_probe_kills passed live (the slowstart
fixtures had been crash-looping for over 40 minutes; both kills named, e2e-slowstart's from an earlier run). attach now
carried its stdin and was approved, but nothing came back: the client closed stdin (channel 0) after writing it, for
attach as for exec, and the line had no newline, so the fixture's `while read line` loop read end of input and ended for
good (later attaches got nothing; the pod was recreated). Fixed: stdin is closed only for an exec, never an attach (it is
the container process's own stdin), and the operations format says a line ends with \n. Unit-tested
(tests/test_k8s_client.py); not yet verified live.

Worker debug logs (same day, user's request): the worker never configured structlog, so LOG_LEVEL
(ariK8sAgent.logLevel) had no effect on it, and the agent had no debug logs. common/orchestration/worker.py now
configures the level as app_factory does; k8s_agent/tools/client.py logs `kube_api` per request (method, path cut at
/proxy/, dry_run, status, ms), `kube_stream` per exec/attach and `kube_portforward`, never bodies, commands, stdin or
query strings (DEVELOPER_GUIDE "Debug logs of the k8s worker"). test-fluxcd ari-k8s sets logLevel debug. Verified: unit
tests (tests/test_k8s_client.py), and the client against test through kubectl proxy printed kube_api lines (200, 404,
pod log) at debug and none at info. Not verified: the deployed worker's output.

Verified live on images 2612111124-test with logLevel debug (test-fluxcd f7938258): attach passed (the fixture echoed
"attach-echo: e2e-attach-ok"; the attach ran to its 30 s limit as designed), and the worker printed kube_api /
kube_stream lines for that task (GET pod, secret list for the scrub, attach stdin_bytes=14) with no body, command or stdin.

Cluster-scope scenarios (same day, --allow-writes --allow-cluster-scope, kubectl proxy): 12 run, 10 passed (node cordon
and taint applied and put back on one test node; drain proposed and cancelled because it would evict 10 pods outside
ari-k8s-e2e; ClusterRole, PriorityClass, namespace, CRD delete, CSR approve/deny, TokenReview and
LocalSubjectAccessReview applied; a cluster-admin binding was proposed as critical and never approved). Two failed:
- flagz: the planner sent "read the API server's /flagz endpoint" to read_resources, which refuses non-resource paths
  other than the safe ones, so the task completed with a refusal and no proposal. The planner guidance now routes such
  paths (control-plane logs, /debug, /flagz, /statusz) to propose_change (src/k8s_agent/meta.py; unit-tested, not live).
- writes_switch: flipping the switch ConfigMap restarted the API pod (503 during the Recreate rollout). The test
  Deployments still carry `reloader.stakater.com/auto: "true"`, owned by the field manager "helm" from the 2026-10-21
  install; the chart dropped it for secret.reloader.stakater.com/reload, but helm-controller's server-side apply does
  not remove a field another manager owns (as with the stale keys in ari-k8s-secret). With it, reloader restarts the
  pods on any mounted ConfigMap change, so the switch is not hot-reloaded. Needs the annotation removed by hand from
  ari-k8s-api and ari-k8s-worker on test (stg/prod may carry the same leftover; not checked). The switch ConfigMap was
  back at "true" after the run.

Verified live on images 2612111215-test: flagz passed (the /flagz read was proposed, approved and returned). After the
user removed the leftover reloader.stakater.com/auto annotation from ari-k8s-api and ari-k8s-worker on test,
writes_switch passed (off: the approval was refused as disabled by the operator; on again: accepted) and the API pod
did not restart. Of the 157 live scenarios, all have now run except approval_unsigned and approval_replay (need signed
approvals on the agent); configmap_lifecycle's replace step and read_top stay model choices (see above).


## 2026-12-11 - Interface doc checked by a doc-only caller (mcp-service integration, II-25901)

An mcp-service session that read only docs/K8S_AGENT_INTERFACE.md (not the agent's source) rebuilt its side of the
integration (signed approvals over the published pending_action digest, refused-confirmation handling, action names)
and listed what the doc got wrong or left open. Fixed here:
- Doc was wrong: with return_immediately, a confirmation answers TASK_STATE_SUBMITTED even when the API process refuses
  it (executor enqueues SUBMITTED, then requires_input); only a blocking send or the next read shows INPUT_REQUIRED
  with the refusal. Sections 2.3, 2.7, 2.11 and the 10.4 example now say so, and 2.7 says how a caller tells a refused
  confirmation from a new proposal (same pending_action.id, status text from 3.9).
- 3.9: each refusal (and each approval-token detail) now says what still works (same proposal with a new token, a new
  jti, only a fresh proposal, ...).
- 3.4/3.5: the digest covers the pending_action data only, not the model-written status message; the fields that
  describe the change for a person are listed. The token does not cover the confirming message's options
  (proposal_max_age_hours 0 is accepted for any age). approver is recorded as given; an automatic approval can only be
  marked there.
- 2.11: the error names are the reason to match on; status is the gRPC-style status.
- 5.1: the source path is marked as a maintainers' note.
- Contract version: the mcp-service build against 0.1.0 used scale_replicas/restart_rollout, and nothing told it the
  names changed (its on-call deny key restart_rollout silently stopped matching). AgentMeta has a per-kind version
  (default 0.1.0, k8s 0.2.0) that the Agent Card and FastAPI app report; new doc section 12 "Contract versions" lists
  what 0.2.0 changed from 0.1.0.
- Signed approvals are now visible in the Agent Card: with approval keys configured, capabilities.extensions has
  urn:insightfinder:ari:a2a:signed-approvals:v1 (required false; params field, algorithms, max_lifetime_seconds,
  audience, digest). Section 3 and 3.1 updated.
- Second pass (findings 11-13): section 12 lists the new action_result statuses (checked against origin/main's
  k8s_agent source: the 11 named are new) and the sealed result shape, plus the rule that any status means the change
  reached the API server; 3.5 says what a digest different from metadata.digest means (hash before rewriting for
  display); 3.1 says the agent cannot tell which component minted a token, so a token minted on a path a model can
  reach is the model's approval. 3.5 adds that a person shown only the status message has not seen everything signed. 7.4 and 12 no
  longer say every status means the change reached the API server: a retried attempt that finds the result in place
  sends nothing (partially_applied, operations unknown), so it is "was or may have been sent" (finding 14).
- Finding 15 (live, chat with the writes switch off): a refused confirmation's status text ended with an instruction
  for the calling program ("confirm it again with a valid confirmation, or ask again for a fresh proposal"), shown
  as is to the person in chat. It now ends "The proposal is unchanged and still waiting for approval."
  (common/a2a_server/executor.py STILL_WAITING); 3.9 says the texts are for people, fixed, and matched by their start.
- The doc-only session also ran approval_unsigned and approval_replay live (both passed, signed approvals switched on
  for the test run) and a chat run on TST with signed approvals: a model-written approve was not signed and changed
  nothing, the person's own "approve" was signed and applied (approver recorded), reject cancelled the task, and with
  the writes switch off a signed approve was refused with the 3.9 text and the task stayed paused.
- The respond note no longer asks the model to report clamped values (clamped is always empty; the status message said
  "Clamping: none ... applied as given" on a proposal).
Verified: tests/test_a2a_agent_card.py (version per kind, extension only with approval keys), full suite on 3.12 3765
passed, 137 skipped; MessageToDict of the k8s card shows version 0.2.0 and the extension. Not verified live: the card
change and the respond note need a new image.

Verified live on images 2612111333-test (after the mcp-service session restored test): Agent Card version 0.2.0 and no
signed-approvals extension (test runs with AGENT_ALLOW_UNSIGNED_APPROVALS=true and no approval keys, as expected); a
scale proposal's status message no longer mentions clamping; a confirmation with a wrong id left the task
INPUT_REQUIRED with the text ending "The proposal is unchanged and still waiting for approval." (task cancelled after).
Not verified live: the card extension with approval keys configured (unit test only).
Swap recipe note from that session: env vars added with kubectl set env during a swap survive the HelmRelease resume
(Helm's three-way merge keeps fields the chart does not own); remove them with kubectl set env VAR- before or after
reconciling. Left on test by that run: Secret insightfinder/mcp-service-k8s-approval-key (user-created; deleted 2026-12-16, unused since signing was removed).


## 2026-12-14 - Interface doc checked by a second doc-only caller: reads, generic operations, request tokens (II-25901)

A fresh session given only docs/K8S_AGENT_INTERFACE.md (as of 5d65740) wrote a minimal caller from scratch (agent card,
x-api-key, request-token and approval-token minting checked offline, every read and artifact type, typed and generic
writes, decline, refused and duplicate confirmations) and ran it against test through kubectl proxy. 88 of 92 live
checks and 24 of 24 offline checks passed; writes stayed in namespace ari-k8s-e2e and were restored (e2e-plain at 2
replicas, probe ConfigMap and label removed). One read probe of /debug/pprof/heap from its first run was left paused
(nothing ran; task id not recorded). Its findings, checked against the code and fixed here:

- Duplicate confirmation (2.7, 2.8, 2.10): the doc said a repeat during the run answers WORKING at once. The SDK's
  ActiveTask takes one request per task at a time, so on the API process running the change the repeat waits until
  the run ends and gets the ended task (seen live: about 58 s, then COMPLETED, one action_result). WORKING at once only
  holds on another API process or after a restart. Doc now says so and tells callers to GET the task after a lost
  response instead of resending.
- "A confirmation on a task that never paused ends FAILED" (2.7, 3.9): the reachable case is a confirmation sent as a
  new task (no task id); a confirmation on an ended task is 400 UNSUPPORTED_OPERATION. Reworded.
- Routing (4.1, 4.5): the text is the whole request; no field names a capability, read or action; the plan can differ
  between runs, any request can end with a refusal or no artifact, and per-verb errors appear only when the plan reached
  that verb. The 4.5 example "can you delete pods in shop" was planned as a delete (2 of 2 runs); replaced with "are you
  allowed to delete pods in shop", which was a can-i read in 4 of 4 runs on test.
- risk_tier (code bug, 6.4, 10.2): a directly applied typed action added the GitOps/Helm owner's medium risk without
  raising risk_tier (seen live: scale of e2e-helm-labelled had risk_tier low with a medium risk), while the doc and
  the sealed path raise the tier to the highest risk. propose_change._proposal now raises the tier for that risk
  (an "info" notice is still listed but does not rate the change). Example 10.2 now shows medium; section 12 lists it.
- 10.3: the example text "create configmap feature-flags ..." is planned as create_configmap, not kube_operations
  (live). The example now uses a whole-object request (live: kube_operations) and says which wording gets which action.
- 3.3: header typ is not checked (row added); the bearerAuth card description's fixed wording is spelled out.
- 9: features answers carry server_version_emulated; api_server_gates is left out when over the read's size limit,
  which is smaller when the read shares a request.
- 2.10: a plain "approve" on a paused task confirms nothing and its model-written status message need not say the
  proposal was closed.

Verified: tests/test_k8s_capabilities.py (new assert: Helm-owned scale is risk_tier medium; fails without the fix);
full suite on 3.12: 3763 passed, 137 skipped, 2 failed. The 2 failures (test_agent_card_has_the_code_analysis_fix_skill,
test_publish_result_completed_with_pr_and_root_cause) fail the same way on 5d65740 without these changes, only in the
full run (test-order dependent), and pass alone. Live probes on images 2612111333-test (proposals cancelled): routing of
the 10.3 wordings and the can-i wording, and the risk_tier bug. Not verified live: the risk_tier fix (needs a new image).

Verified live on images 2612140530-test (built from test 23fee2e): a scale proposal for Helm-rendered e2e-helm-labelled
now has risk_tier medium with its medium owner risk; an unowned e2e-plain scale stays low with no risks. Both proposals
were cancelled; nothing changed.

## 2026-12-14 - Full branch review of II-25901: fixes, performance, and the slow-run report from stg

**Review.** Six parallel reviewers (entry security, client and leak layer, generic operations and propose/apply,
workload typed actions, other typed actions, docs and scripts) and one independent verifier of the fixes. Every
finding was fixed; each fix has a regression test that asserts the correct behaviour.

Leaks closed: `wait` judged and returned watch-event pod text without PodText scrubbing (also an oracle on pod text,
no approval needed); a Secret value cut by a size limit left its prefix (literal scrub now drops trailing and leading
fragments of 4+ characters, pattern redaction runs before the bound); a Node proxy to kubelet pod paths
(containerLogs, run/exec/attach, portForward, logs/pods) is scrubbed of that pod's Secrets and sends nothing when they
cannot all be read; the kubelet's `/pods` is read whole (up to 32 MB), cleaned as Pods, then bounded, and withheld when
it cannot be parsed; `pod_secret_values` reports incomplete when a pod's own values exceed the cap.

What executes vs what was approved: `rollout_undo` and `create_job_from_cronjob` record a keyed digest of the template
(own HKDF/HMAC subkeys) and refuse at approval and again just before the write when it changed; `rollout_undo` now
needs TEMPORAL_PAYLOAD_ENCRYPTION_KEY to propose; a deletecollection with up to 500 listed matches runs as per-object
deletes with uid preconditions (`result.deleted`, `result.skipped`); above 500 the selector delete and its window stay
(documented); sealed `scale` refuses under an HPA or KEDA ScaledObject at proposal and again at approval (new async
`PlannedAction.approval_drift` hook).

Risk metadata raised: server-side apply that creates an RBAC object is rated on its body (critical where create is);
generic Pod/ephemeralcontainers is high and not reversible, touches_secrets with targetContainerName or
shareProcessNamespace; token requests and certificate approvals set touches_secrets, and generic CSR approvals use the
typed rules (`tools/client_certs.py`, also critical for groups bound to a wildcard/escalate/bind/impersonate
ClusterRole; a kubelet client CSR for system:node:* rates critical as a system identity, kept critical by user
decision 2026-12-14); Node proxy is high except
GET/HEAD on healthz, stats/summary and metrics paths; cluster-scoped deletecollection sets touches_agent_itself from
its matches; taint eviction honours tolerationSeconds; create_job, run, node/copy debug are not reversible;
delete_pod is critical only when the deleted pod is the only ready one.

Other fixes: set_env switching literal <-> valueFrom nulls the other form; autoscale refuses a controller-owned
object; expand_pvc keeps Helm annotations after the write; create_token refuses < 600 s at plan time; expose/run refuse
malformed model output; drain PDB selectors use full LabelSelector semantics; `_differs` compares quantities
numerically only in quantity fields and skips server-set metadata; a named wait watches without a resourceVersion and
an expired (410) version is never reused. Entry security (kind-agnostic, other kinds unchanged with no setting set): a
confirmation recorded as used whose workflow never started is failed with a fixed "ask again" text (reconciler at start,
or a repeat confirmation once the marker is 60 s old; audit outcome `confirmation_not_started`); clock skew 0..300 s is
checked whenever approvals are required; lockout window/length must be positive when AGENT_AUTH_MAX_FAILURES > 0;
`workflow_input["approval"]` and `Settings.api_key_set` removed. Docs: interface doc sections 1.4, 2.7, 2.8, 3, 3.5
(exact float formatting of the approval digest), 3.6, 3.9, 4.5, 5.3, 5.6-5.10, 6.1, 6.4, 8.2, 11; DEVELOPER_GUIDE worker
settings table and section 11; deploy/k8s-agent-e2e/README.md chart path (sealingKeySecret, rbac.allowClusterAdmin,
api.security.approvals.allowUnsigned; checked with helm template against charts main 821db72). Live script: every
approval goes through one chokepoint that requires the scenario's guard (AST test), and a kubectl-proxy URL is checked
to reach the test cluster (kube-system namespace uid). local_fullstack.py no longer echoes the Secret manifest.

**The slow-run report (Slack #911-stg, 2026-12-02).** Two OnCallInvestigationWorkflow runs in stg mcp-oncall took about
2.5 h. In both, the sub-agent calls finished in the first minutes and the gap was inside mcp-service; the cause was an
exponentially backtracking redaction regex in mcp-service (fixed by insightfinder-mcp-service PR #92, merged
2026-12-08). Not an agent problem. The k8s agent's own Temporal histories (read-only, namespace k8s-ari-agent):
stg (main-branch image 2612091430-staging, claude-haiku-4-5, 77 runs since 12-07) p50 13 s, p90 23 s, max 43 s, most of
it in model calls: respond 4-24.5 s (inputs up to 101 KB, answers up to 11 KB), query_resources 5.5-11.7 s, one
find_workload 16.1 s; test (this branch, claude-haiku-5-5, 459 runs since 12-10) p50 11 s; apply_approved_change up to
660 s is rollout verification, by design.

**Performance.** Workload/PVC/namespace/Flux name listings are metadata-only and concurrent; check_health,
query_resources and read_resources run independent reads concurrently; Secret values are read once per namespace/pod
per step; namespace_contents counts with a one-item metadata list; watch/proxy/raw/non-resource reads stream with byte,
event and wall-clock caps and a collection watch starts from a fresh list's resourceVersion; the k8s prompt_view
compacts records only after its cutting rounds (src/common/respond.py untouched). Local benchmark (fake API server,
20 ms per call, 300 namespaces x 20 Deployments, 50 nodes), HEAD -> working tree: find_workload by name 0.86 s/13 calls ->
0.40 s/4; check_health of a 240-pod namespace 2.83 s/105 -> 0.35 s/46; query_resources 1.18 s/23 -> 0.62 s/4;
read_resources 0.93 s/15 -> 0.65 s/7; respond prompt 102 K -> 61 K characters.

**Verified.** Full suite on Python 3.12: 3953 passed, 148 skipped, 0 failed; ruff F/E9 clean on the changed files
(one F401 in tests/test_k8s_security_fixes.py predates this branch); every k8s_agent module imports on 3.12; the
original review repros that asserted defects now fail; the benchmark above. Kind integration suite on a throwaway
local v1.37 cluster (1 control plane + 2 workers, Flux CRDs): 60 of 60, including the new
tests/integration/kind/test_read_paths_kind.py (metadata-only listings, remainingItemCount counting, watch from a fresh
resourceVersion, named wait, byte caps, a real kubelet's /pods and containerLogs scrubbed) and
test_generic_fixes_kind.py (per-object deletecollection with replaced/gone/new objects, SSA RoleBinding to
cluster-admin critical, sealed scale refused at approval after an HPA appears). **Not verified:** any live run on test
with these changes (needs a new image), a real kubelet /pods answer over 64 KB (unit-tested only), the model-time
effect of the smaller respond prompt.

**Live e2e on test and follow-ups (2026-12-14, later).** CI's "Build and Push Docker Images for ARI Agents" workflow is
disabled_manually, so images were built locally from the merged test tree (`git archive`, linux/amd64) and pushed as
`<yymmddHHMM>-test`; Flux's ImagePolicy picks the newest tag and rolls ari-k8s on test. Full run on 2612140749-test
(test 250bdd2), `--allow-writes --allow-cluster-scope` through kubectl proxy: 157 scenarios, 149 passed, 3 skipped
(approval_unsigned/approval_replay need approval keys on test, writes_switch needs its ConfigMap), 5 failed. Reruns:
portforward passed; health_probe_kills passed after `kubectl --context test apply -f deploy/k8s-agent-e2e/fixtures.yaml`
and deleting the e2e-slowstart pods (a two-day crash loop had no fresh kill event); configmap_lifecycle (replace step
written as a generic update; the new approval chokepoint refused to approve it) and read_top (answered by a catalog
query) are the same model routing choices as on 2026-12-11.

Automated security review of the pushed commits: a JSON patch of a CSR's `approval` subresource could avoid being
rated an approval (a scalar written into a condition field, a whole-document or malformed pointer, a move/copy/remove
or unknown op under /status). `operations.approves_certificate` now fails closed; tests in test_k8s_generic_ratings.py.

**Target of a change must be singled out by the request (user decision 2026-12-14).** "scale the web deployment to 2
replicas" (Deployments e2e-web and e2e-web-gateway) gave, on the old code, 1 refusal with candidates and 2 guesses in 3
live runs: find_workload's model picked e2e-web, and once the generic path's model picked it from the candidates.
Now find_workload's model also returns `quote` (the request's words naming the workload); code checks the quote is in
the request and, filler words aside, fits that workload alone (a whole name fits only itself); propose_change refuses
a model-made resolution that is not singled out, with candidates; kube_operations refuses a generic operation on a
candidate (or its pod) the request does not name verbatim; a workload named like a namespace that the request says
once, as a namespace, is neither a verbatim hit nor the target (the change is planned as one about the namespace).
Reads keep the model's match. Interface doc 4.2 updated. Live on 2612141112-test: ambiguous refused 5 of 5 runs.

A proposal-only full run on 2612141112-test had 13 failures, 10 of them HTTP 503 while ari-k8s was rolled to
2612141124-test, an image this session did not build (worker created 11:28 UTC, api 11:24 UTC; builder and commit not
known). On that image the 10 plus ambiguous, startup_probe, expose_and_selector and node_beside_workload passed 14 of 14
(proposal only). expand_pvc fails proposal-only because data-e2e-disk-0 is already 2Gi after the write run (fixture
state). Unit suite 3967 passed; on the test branch one oncall test (test_sandbox_user build cache home) fails, as it
does on origin/test before these merges. Not verified: the source of 2612141124-test; signed approvals and the writes
switch live.

**Routing fixes for the remaining live failures (2026-12-14, evening).** read_top: the planner sent "show the top pods by
memory in namespace ari-k8s-e2e" to query_resources (2 of 2 live runs). `policy.asks_top` ("top pods/nodes/containers",
"kubectl top") now makes the k8s plan policy use read_resources, and read_resources replaces the model's reads with a
`top` read built from the request when the model wrote none. The step policy gets the request as a third argument
(common/orchestration/activities.py passes it only to a policy with three parameters; oncall's two-argument policy is
called as before). configmap_lifecycle: the create_configmap extraction line now says a replace of an existing ConfigMap
is that one change, not two (a deterministic re-ask was tried and dropped: it added a model call to every genuine
"other" and broke requests about two changes). Real traffic check, stg Temporal (k8s-ari-agent, 86 requests, all
written by mcp-service's coordinator in plain language): none uses kubectl syntax; the kubectl forms come from the
live script. Live script: health_probe_kills recreates the slowstart pods (--allow-writes) when no recent kill event
exists, else skips; expand_pvc skips in proposal-only mode when data-e2e-disk-0 is already larger than 1Gi. Verified on
2612141223-test (test 294a671): read_top, configmap_lifecycle and ambiguous passed 3 of 3 runs each with --allow-writes;
health_probe_kills and expand_pvc passed with --allow-writes; expand_pvc skipped as designed without it. Unit suite
3977 passed.

**Plain-language requests (user, 2026-12-14: callers never send kubectl commands).** 28 of the live script's 93 prompts
were kubectl commands; they are now written as mcp-service's coordinator writes requests ("Create a ConfigMap named X in
namespace Y with key e2e set to one", "Expose deployment X ... as a Service named Y on port 80, forwarding to container
port 8080", "Taint node N with key K, value V and effect E", ...). Run live, 7 of the 25 scenarios they feed failed;
fixed in the agent: autoscale's gate reads "HorizontalPodAutoscaler" as one word; the generators' gate also takes
"replace / recreate / overwrite" right before the kind; `policy.labelled` takes "is set to", "should be", "equals", "with
the value"; a quota value may come before its resource ("500 configmaps"); Service ports in words ("port 80 targeting
port 8080", a lone port not followed by a link to another); an Ingress rule in words (`routes`: host, path, service and
port written together in one sentence, each beside its own word; a host the sentence names must be in the rule); a
taint "key K, value V"; "force the upgrade" is a Flux --force; a RoleBinding's ServiceAccount "service account ci in
namespace shop" (the namespace written beside the account must be the subject's). The automated security review of
the pushed commits flagged the first ingress and ServiceAccount versions (parts not bound together, a namespace that
could be swapped); both were tightened as above. Verified on 2612141433-test: all 25 scenarios passed with
--allow-writes --allow-cluster-scope on 2612141402-test, and the 5 touched again (role_and_binding, gen_ingress,
gen_service, expose_and_selector, node_taint) passed on 2612141433-test; unit suite 4001 passed. Not verified: phrasings
other than the ones in the script.

**E2E realism pass and the routing fixes it found (2026-12-14, night).** Review of the live script against the 89
requests mcp-service's coordinator sent to stg (Temporal k8s-ari-agent, read only): every real request has `options: {}`
(no namespace), 87 end with the coordinator's "## Current time" section, 31 carry "## Context from previous steps", 86
are reads (multi-part, time windows, name patterns), the 3 writes were startup probe changes, and stg runs
claude-haiku-4-5 while the e2e runs had used claude-haiku-5-5. Live script changes: no default namespace (only
health_default_namespace sends one); every first message ends with the coordinator's time section (US/Eastern);
`_with_context` adds a context section; prompts rewritten in plain words (no `$secretRef`, "server-side apply",
"can-i:"); the run header prints the model. New scenarios: 12 `real_*` reads written as the coordinator writes them, 4
`quiet_*` reads whose words name a change (nothing may be proposed), 26 `para_*` changes worded freely
(`PARAPHRASES`, typed or generic accepted, always cancelled), daemonset (restart, image, memory, env, delete pod),
keda_min with a context section, startup_probe_as_written (the two stg requests), flux_helmrelease_suspend_resume,
secret_rotate_and_delete, delete_service_and_job, node_label, node_taint's removal in words, and the reads
api-resources, rollout-status, can-i list, top nodes, previous logs. Unit tests: every paraphrase is sent by a
scenario; requests carry no namespace and end with the time section; a proposal passes when it is one of the
accepted shapes.

Agent fixes, each found by these scenarios on claude-haiku-4-5:
- "Remove the dedicated taint from node X" was offered to `delete` (a removal of a named label, annotation or taint
  is not a delete) and the taint gate now takes up to two words between the verb and "taint".
- Gates: "tag deployment X with the label k=v" (label), "set E2E_MODE to debug" / "set the environment variable X to
  Y" (set_env; without the env noun only an upper-case name with an underscore), "put an HPA on" (autoscale), "make
  ... reachable ... as the service" (expose), "mark node X unschedulable" with an EKS node name (the dots inside the
  name ended the sentence for the cordon and uncordon gates).
- expose: an unstated ClusterIP (the default) is no longer refused as "not written"; NodePort and LoadBalancer must
  still be written.
- set_startup_probe: a request that also states initialDelaySeconds, timeoutSeconds or successThreshold (the stg
  wording) goes the generic way (`ActionSpec.beyond`), so no stated value is dropped; before, it was refused.
- find_workload: a Deployment named like a namespace that the request says only as a namespace, also when a context
  section repeats "Namespace: X", is not one of the named workloads (keda_min was refused as ambiguous).
- "Which nodes are using the most memory" / "the busiest nodes" is a `top` read of nodes (it was answered from a
  container table capped at 200 of 359 rows).
- set_selector: when the request writes "service" and not the kind the model gave (it wrote Deployment for
  e2e-rollout-svc), the Service is the target (`planned.named_object` default kind); the resolved workload's name is then not taken for
  it unless the request writes that name (from the commit security review).
- Review kinds: a name the model gives a TokenReview or SubjectAccessReview is dropped (they are not stored); a
  SubjectAccessReview-kind spec with its attributes written straight into spec (claude-haiku-4-5 every time:
  `{"resource": "pods", "verb": "list", "user": ...}`, a 422 only after approval) has its string attributes moved
  into resourceAttributes (nonResourceAttributes with a path).
- Live script: token_review is asked as "Create a TokenReview for the token stored in ... to see whether it is still
  valid" ("Check with a TokenReview whether ..." was read as a question 3 of 5 times).

Verified on test only, through kubectl proxy, LLM_MODEL=claude-haiku-4-5, --allow-writes --allow-cluster-scope,
images 2612141539-test to 2612142002-test (the test branch tree plus this branch's uncommitted src files):
all 212 scenarios run (the first full run stopped at its 2 h limit after 162; the rest, every failure, and the 33
that need ARI_WORKER_DEPLOYMENT / ARI_API_DEPLOYMENT / ARI_API_SERVICE were run again on the later images). Last result
of each: 206 passed, 3 skipped (approval_unsigned, approval_replay, writes_switch), 3 failed (below). Unit suite 4196 passed (Python 3.12). Still failing, not fixed: node_drain (the e2e
node picked from an e2e-plain pod also runs the agent, so the drain touches the agent and is cancelled; a node the
fixtures have alone, E2E_NODE, would pass); read_explain ("explain the field spec.replicas of a Deployment" is
answered from the model's knowledge with no explain read, 4 of 4 since the time section was added; the answer was
right); real_workloads_across (one listing reads one kind, so "Deployments and StatefulSets whose names contain X"
gets one of them; 1 of 3 runs; supporting it changes the query_result artifact the coordinator reads, left for a
decision). Decided 2026-12-15 by the user: not supported. Sub-agents offer deterministic capabilities only; a
request naming several kinds is split and managed by mcp-service. real_workloads_across now asks for Deployments only,
and the interface doc (4.4) states one kind per request. Live on test (image 2612150333-test): real_workloads_across 3/3.

read_explain fixed (2026-12-15): the worker log showed the plan was `respond` alone. The planner took "explain the field
spec.replicas of a Deployment" for a plain question needing no cluster data (its guidance: empty step list), so the
answer came from the model's memory. It was not the time section. Now `policy.asks_explain` ("kubectl explain",
"explain" with "field(s)", "schema" or a dotted path within the sentence, "schema/fields of <Kind>") makes
`_keep_plans_safe` plan `read_resources` (replacing a `query_resources` step, or alone when the plan is empty), and
the planner guidance lists schema questions under read_resources. "explain why ..." and "explain the incident" are not
matched; none of the 89 stg requests and no other live-script prompt matches. Verified: unit suite 4204 passed; on
test, image 2612150333-test (test branch plus this change), read_explain 3/3 with an explain read, and read_top_nodes,
read_describe, quiet_why_restarted, quiet_oom_check, real_namespace_overview passed.

gen_ingress and node_drain fixed (2026-12-15):
- gen_ingress: for "sends every path of host X to service Y on port Z", claude-haiku-4-5 often returned the rule in
  kubectl's form ("X/=Y:Z") instead of as a route in words, and create_ingress refused it as not written verbatim.
  A kubectl-form rule not written verbatim is now parsed into host/path/service/port and checked with the same
  words check (`CreateIngress._route`: each part beside its own word in one sentence); a `,tls` rule is still
  refused. Unit test fails with the fix reverted. Live on test, image 2612150426-test: gen_ingress 6/6 (was 3/6).
- node_drain: the e2e node (the first e2e-plain pod's node) can also run the agent, and the scenario's guard
  refused any proposal that touches the agent, so it failed. The scenario now checks the drain proposal with that flag
  set aside, requires a drain that touches the agent to also evict pods outside ari-k8s-e2e, and cancels it (never
  approves). Live: node_drain on the node running ari-k8s-worker passed twice, touches_agent=True, no node left
  cordoned. No test node holds only e2e pods, so an approved drain was not run (unchanged; needs E2E_NODE). Flaky on the model: gen_ingress (the model sometimes writes the kubectl rule form, refused as not
written; 3 of 6 runs passed), read_rollout_status (once answered by a wait read). Not verified: signed approvals and
the writes switch (skipped: no keys or switch ConfigMap on test).


API key only; key pairs removed (2026-12-15):
- Decision (user, 2026-12-15): access to the k8s agent is managed with API keys only. Reason: several independent
  mcp-service deployments (test's own, stg's, and others) connect to the test agent, and a signing key pair per
  deployment is hard to manage and configure. Each mcp-service reads the API key from the Kubernetes card configured in
  the UI and sends it as x-api-key; it needs no key id. One key per caller deployment, one line per key in the agent's
  key file; removing a line stops that caller only. Key ids (AGENT_API_KEY_IDS) stay optional, for audit-log names only.
- Removed from common/a2a_server (all kinds): signed request tokens (AGENT_AUTH_MODE, AGENT_JWT_*,
  request_token.py), signed approvals (AGENT_APPROVAL_*, AGENT_TOKEN_CLOCK_SKEW_SECONDS, AGENT_ALLOW_UNSIGNED_APPROVALS,
  approval_token.py, metadata.digest on artifacts, the card's bearerAuth scheme and signed-approvals extension, the
  "approval" field of k8s action results), and jws.py. KeyConfigError and WatchedFile moved to watched_file.py; the
  single-use confirmation code moved to confirmations.py. The k8s kind now starts with real API keys and no approval
  setting (it still refuses the dev key and an empty key set). A confirmation is a bare id; it is still single use,
  and two confirmations of one pending action racing in one API process now run once (in-process claim in the
  executor; before, only signed approvals had that).
- A process still given a removed signing setting (AGENT_AUTH_MODE other than api_key, AGENT_JWT_PUBLIC_KEYS[_FILE],
  AGENT_APPROVAL_PUBLIC_KEYS[_FILE]) refuses to start (any kind), so a deployment that relied on signatures does not
  quietly fall back to API keys; AGENT_ALLOW_UNSIGNED_APPROVALS is ignored (chart 0.3.25 still renders it on test).
  Raised by an automated security review of the first commit; unit tests cover each setting for k8s, jenkins, oncall.
- Trade-off accepted: whoever holds an API key can propose and confirm. The interface doc (section 3, rewritten)
  tells the caller to confirm only on a person's own action, never on a path a model can reach.
- Chart (charts repo, charts/oncallari, uncommitted): 0.3.26 drops authMode, jwt.* and approvals.* values and their
  env; setting authMode other than api_key, jwt.publicKeys or approvals.publicKeys fails rendering with a message
  that they are gone. test-fluxcd still pins 0.3.25 with approvals.allowUnsigned: true; that value is ignored by the
  new image and can be dropped when the pin moves to 0.3.26 (old image + chart 0.3.26 would not start the k8s API).
- Docs: K8S_AGENT_INTERFACE.md section 3 rewritten (3.1 API keys and key ids, with the one-key-per-caller rule; 3.2
  single use; 3.3 writes switch; 3.4 lockout; 3.5 refusal texts; 3.6 key rotation), contract 0.2.0 list no longer
  lists signed approvals or request tokens (0.2.0 not released past test); DEVELOPER_GUIDE section 11, README,
  deploy/k8s-agent-e2e. Live script: signing support and approval_unsigned / approval_replay removed.
- Verified: unit suite 4071 passed, 3 skipped (Python 3.12; the drop is the deleted signing tests); the in-process
  claim test fails with the claim removed; integration suite collects (105), not run (needs FULLSTACK=1 and kind);
  helm template with the test-fluxcd values renders, and authMode=jwt / approvals.publicKeys fail as intended; helm
  lint passes. Live on test, image 2612151320-test (origin/test plus this change, set by kubectl set image): agent
  card lists only apiKeyAuth, no extensions; auth, scale, gate_text_yes, gate_wrong_id, gate_cross_task,
  gate_cancelled, gate_replay, double_approve all passed (8/8, claude-haiku-5-5). Not verified: the fullstack
  integration run, writes_switch (no switch ConfigMap on test), mcp-service against the new image (it sends a bare
  confirmation already, since test never had signing on).
- Deployed on test 2026-12-15 via test-fluxcd 64a7b22d: HelmRelease ari-k8s v169, chart oncallari 0.3.26, image
  2612151320-test; API env has no signing variables; public agent card lists only apiKeyAuth; no key gives 401.
  Live: auth, scale, gate_wrong_id, gate_replay, double_approve passed (5/5). The test-branch image with the
  removed-settings refusal was not built yet at that time.


## 2026-12-15 - Interface doc review and a third doc-only caller: mcp-service integration on API keys only (II-25901)

**Doc review.** An independent review of docs/K8S_AGENT_INTERFACE.md against the code after the API-key-only change
found leftovers, all checked against the code and fixed: example 10.3 still said a digest covered the sealed fields; the
reserved `verified_approval` key (nothing strips it any more); callers were told to keep sealed fields byte for byte
(a confirmation sends only the id); section 12 did not record that 0.2.0 dropped signed requests and approvals (row
added; version stays 0.2.0, it never left test); the same-moment duplicate guarantee holds per API process only;
malformed confirmations (an empty object or null is no confirmation; a non-string id shows as ''); the card has no
`capabilities.extensions` field (absent, not empty); the API also refuses to start with a removed signing setting; the
DEVELOPER_GUIDE link text. Stale comments fixed in k8s_agent/meta.py and tools/sealing.py.

**Old mcp-service companion branch deleted.** II-25901-k8s-agent-signed-requests-and-approvals (local only, never
pushed, uncommitted changes for request JWTs and signed approvals) was deleted at the user's request. New companion
branch II-25901-k8s-agent-integration from mcp-service origin/main f266ecc, uncommitted, for integration tests only.

**Doc-only caller, full matrix.** A fresh session that read only the interface doc updated mcp-service (A2A client
proposal display and 0.2.0 statuses, refused-confirmation handling in on-call resume, agent card version check that
only warns, arik8s.yaml capability description and timeouts; mcp-service policy unchanged) and ran 162 live scenarios
on test with that image swapped in (mcp-service image *-k8sint, 06:38-07:07 UTC, then restored to 2612072333-test and
HelmRelease insightfinder resumed): chat through mcp-service (every read, 58 proposals; namespaced ones approved on
ari-k8s-e2e fixtures and restored, cluster-scoped ones declined), the on-call path, and direct calls (auth/HTTP errors,
every confirmation path). 144 PASS, 8 FAIL, 10 SKIP (writes switch, lockout, key rotation, push notifications, per-caller
scope, real uncordon/CSR proposals, forced timeouts). No secret canary appeared in any reply. mcp-service unit tests:
765 passed, 13 failed, the same 13 failing on origin/main.

Doc fixes from its findings: confirming one of two proposals on a task ends the task, so the other can no longer be
confirmed (2.10; the review's earlier "each stays confirmable" sentence was wrong live); the "already confirmed once"
refusal is reachable only by two confirmations racing in one API process (3.5); example 10.4 now shows a wrong-id
refusal (verified live 2026-12-11) instead of an unreachable case; a plain "approve" reply can say there was nothing to
approve (2.10); 4.1 says reworded requests can lose the typed action (live examples).

**Known gaps (agent behaviour, not fixed here):**
- 4.2 candidates: "Scale the web deployment in namespace ari-k8s-e2e to 2 replicas" did not refuse with candidates
  e2e-web / e2e-web-gateway as documented; directly the model targeted a Deployment "web" (dry run 404), through chat
  the agent said no Deployment "web" exists. Either the singling-out check does not run when the model picks a name
  absent from the cluster, or the doc example is wrong; not investigated.
- set_subject: "Add the user e2e-alice as a subject of rolebinding e2e-readers" was refused ("does not ask for a
  subject to be added"); "Add the user e2e-alice to rolebinding e2e-readers" worked.
- create_rolebinding refused a subject written as "ari-k8s-e2e:e2e-int-sa" (kubectl form; plain wording passed).
- For mcp-service's team (their policy, not changed): arik8s.yaml still says it never changes a ScaledObject or HPA
  and refuses set_autoscaler_bounds; the on-call deny list does not cover the new 0.2.0 actions.
Evidence: scenario matrix and raw replies in the session scratchpad (integration/matrix.md), not kept in the repo.
Not verified: the doc edits of this entry were not re-run live by a caller.

Follow-up fixes (2026-12-15, same day):
- find_workload: when the model names a workload the cluster lacks ("web"), the workloads the request's words fit
  become candidates (one fit is the match); a namespace the request names is not read as part of a name; a
  Deployment named like that namespace is dropped from the candidates (also when the model picked it); and when the
  model settles on the namespace or nothing, a word written beside a workload kind ("the web deployment") that fits
  several workloads gives those as candidates. kube_operations refuses with the candidates an operation that names a
  workload by part of a candidate's name.
- set_subject: "add X as a subject of rolebinding Y" counts as an add.
- Verified: each new unit test fails without its fix; full suite on 3.12: 4094 passed, 3 skipped. Live on test with
  worker image 2612151635-test (set by kubectl set image on ari-k8s-worker; test-fluxcd still pins 2612151320-test):
  "Scale the web deployment in namespace ari-k8s-e2e to 2 replicas" refused with candidates e2e-web and
  e2e-web-gateway 4/4 (before: 1/4 on the previous image, the others guessed "web" or gave no candidates); "the web
  deployment" without a namespace refused with candidates 3/3; "Add the user e2e-alice as a subject of rolebinding
  e2e-readers" proposed set_subject 3/3 (cancelled); live scenarios ambiguous, health, health_default_namespace,
  health_missing, real_namespace_overview, real_find_namespace, scale, rolebinding_subject: 8/8 PASS.
- Not verified: the full e2e matrix on the new image; mcp-service chat path for these wordings.


Full e2e on the Jenkins image (2026-12-15, evening):
- Images 2612151045-test (Jenkins build of the test branch at dcadf2d), worker and API, on test, fixtures deleted and
  re-applied fresh first. Full run, --allow-writes --allow-cluster-scope, through kubectl proxy, LLM_MODEL
  claude-haiku-5-5 (the local scripts/.env; stg's coordinator uses claude-haiku-4-5): 210 scenarios, 205 passed,
  2 skipped (writes_switch: no switch ConfigMap on test; resume_after_restart: ARI_API_SERVICE was not set, and it
  passed twice when run with it), 3 failed.
- read_rollout_status and real_instance_health failed 4/4 and 6/6 on claude-haiku-5-5 and passed 3/3 each on
  claude-haiku-4-5, so the cause is the model. read_rollout_status: haiku-5-5 often asks for a `wait` read with
  for=rollout, which the agent runs exactly like rollout-status, but the scenario counts only a read whose verb is
  rollout-status. real_instance_health: the health report of StatefulSet e2e-sts lists no names of healthy pods, and
  haiku-5-5's answer says the pod details were not established instead of naming e2e-sts-0.
  Both were fixed later the same night, for claude-haiku-5-5, which the coordinator will move to (next entry).
- retry_done_by_someone_else was fixed in the script. It needs the quota's delete and kubectl's growth to land
  inside the 10 s before the agent's retry. It took 15 s and 18 s today because it polled the worker log (three
  kubectl calls per poll) and then used two more kubectl calls; each kubectl call on EKS fetches a token first and
  takes seconds. Now the worker's log is read as a live stream (`kubectl logs -f`, one stream per pod, starting a
  minute back so a line written while it connects is not missed). The quota's delete and the growth go through the
  verified kubectl proxy when ARI_BASE_URL is one, with field manager kubectl-patch; plain kubectl is the fallback.
  The note now gives both times. Verified live, image 2612151045-test, claude-haiku-4-5: 3/3 passed (growth
  3.2 to 5.6 s after the approval, against the retry at about 11 s). One earlier attempt with the stream but still
  kubectl for the writes passed 2/3: one growth came 11.3 s after the approval, the retry wrote first, and the agent
  owned the size. tests/test_k8s_live_script.py: 679 passed. deploy/k8s-agent-e2e/README.md updated.
- Fixtures after the runs: data-e2e-disk-0 Bound at 1Gi, no e2e-retry-quota, no e2e-late-owner. The planted failing
  pods are in their usual states.

Fixes for claude-haiku-5-5 (2026-12-16, night): the user switched the e2e model back to claude-haiku-5-5, which the
system will also use. Everything that could be fixed was fixed.
- read_rollout_status: on haiku-5-5 the read planner mostly read the Deployment with get and describe, with no
  rollout read; once it wrote a `wait` for=rollout. Agent: `policy.asks_rollout_status` matches "rollout status",
  "status of the rollout" and "has the rollout ... finished/complete/stuck". When it matches and the model wrote no
  rollout read, read_resources puts a rollout-status read first, for the workload one of the model's reads names (a
  Deployment, StatefulSet or DaemonSet), else for the workload find_workload resolved. It works like the top
  override. Of the live script's prompts and paraphrases, only rollout_status matches. Script: a wait read with
  for=rollout counts as a rollout-status read (the agent runs rollout-status as that same wait). The check also
  requires the result to be the rollout of e2e-plain.
- real_instance_health: the health report had no row for a healthy pod, so a question about the pods themselves
  ("list any pods with this name, their status, restart counts") could not be answered from it. haiku-5-5 said so
  instead of naming e2e-sts-0. health_report now has `pods`: one row per pod of the scope, healthy ones included,
  unhealthy first. Each row has namespace, name, phase, ready ("1/1"), restarts summed over containers, node,
  deleting when true, and usage per container when metrics-server reports it. Up to 50 rows (30 for the cluster);
  `pods_omitted` counts the rest. The respond guidance says to answer pod questions from these rows, and the prompt
  view writes them one compact line per pod. docs/K8S_AGENT_INTERFACE.md 4.3 documents the field. This only adds a
  field, so the contract version stays the same.
- Seen once and not reproduced: real_probe_config got a 500 from the API server's service proxy on GET /tasks. The
  agent's API logged 200 for every request of that task, so it was the proxy hop. real_autoscalers missed e2e-hpa
  once on haiku-5-5, then passed 3/3; the full run below found the cause.
- Verified: unit suite 4104 passed (Python 3.12), with new tests for the pod rows, the usage in them and their limit,
  the rollout-status override and the wording gate. Live on test, worker image 2612151611-test (origin/test plus
  these files, hand-built, tag in UTC), claude-haiku-5-5: read_rollout_status 4/4, real_instance_health 2/2,
  real_autoscalers 3/3, real_probe_config, health_statefulset and health passed. On the previous image 2612151549-test
  (the pod rows alone), all health_*, real_*, quiet_* scenarios passed, except the three listed above.

Full e2e on worker 2612151611-test, claude-haiku-5-5 (2026-12-16, night): 210 scenarios, 206 passed, 3 failed, 1
skipped (writes_switch: no switch ConfigMap on test). All three were fixed:
- delete_by_label: refused with "which kind of object to delete is not stated". The prompt says "ConfigMaps"; the
  model wrote the kind as "ConfigMap", and the delete's check that the kind is written in the request matched whole
  words only. `_stated_word` in actions/delete_resource.py now also accepts the word's plural (s or es).
- flux_helmrelease_suspend_resume: the resume's planner answer was a stray tool-call tag
  (`<parameter__rationale>placeholder</parameter__rationale>`), not JSON, so the fallback steps (find_workload,
  check_health) ran and nothing was proposed. common/: `AgentMeta.planner_retries` (default 0, so oncall is
  unchanged) asks the model again that many times before the fallback; each retry logs
  `planner_output_unusable_retrying` with the raw answer. The k8s kind sets 1. docs/ARCHITECTURE.md documents it.
  Unit-tested only: the stray answer did not come back in the reruns.
- real_autoscalers: the prompt asked for KEDA ScaledObjects and HPAs in one request. query_resources lists one kind
  per request (multi-kind requests are split by the coordinator), so the answer held e2e-hpa only when the model
  picked HPAs. The check was wrong, not the agent: the prompt is now two, real_autoscalers (ScaledObjects, must name
  e2e-keda) and real_hpas (must name e2e-hpa).
- Verified: unit suite 4108 passed (Python 3.12); tests/test_k8s_live_script.py 682 passed. Live on test, worker
  image 2612151923-test (local test plus these files, hand-built, tag in UTC): delete_by_label 3/3,
  flux_helmrelease_suspend_resume 2/2, real_autoscalers 3/3 and real_hpas 3/3 with the split prompts.
- Fixtures after the runs: e2e-bulk-1..3 present, e2e-hr not suspended, data-e2e-disk-0 Bound at 2Gi (grown by the
  expand scenarios), no ResourceQuota.
- After the push (2026-12-16): Jenkins built 2612160121-test (worker and API) and Flux deployed it. On it, delete_by_label,
  flux_helmrelease_suspend_resume, real_autoscalers, real_hpas, read_rollout_status, real_instance_health and health
  all passed (7/7, claude-haiku-5-5).
- Larger models on the same image (2026-12-16): the caller's llm.model runs every model call of the agent, so 18 read and
  proposal scenarios were run once each with claude-sonnet-5-5 and claude-opus-5-5 (no writes approved): 17 passed and 1
  skipped (para_taint needs --allow-cluster-scope) on each, with no unusable planner answer in the worker log. Not run on
  them: applying approved changes, and the rest of the suite. The 4096-token cap found here is fixed in the next entry.

LLM output limit (2026-12-16; common/, so it applies to every agent kind, oncall included): common/llm/client.py capped
an Anthropic answer at 4096 tokens and never read stop_reason. Thinking is on by default on the 5.5 models and counts
toward that cap, so a long answer could come back partial or empty and be used as if whole (not seen live).
- The default cap is now 16000. An answer cut off at its limit, Anthropic or OpenAI, raises `LLMOutputTruncated`. The
  step's normal retries apply: planning or a step then fails with that reason; a reply step that fails twice gives the
  fixed fallback text, with the artifacts intact.
- `llm.max_tokens` in a request overrides the cap for oncall only: the k8s request schema has no such field and drops it.
- Verified: unit suite 4115 passed (Python 3.12). Real API, through this client, on claude-haiku-5-5, claude-sonnet-5-5
  and claude-opus-5-5: the default cap is accepted, and an answer cut at 40 tokens raises the error. Live on test, worker
  image 2612160227-test (origin/test plus client.py, hand-built): on each of the three models, 16 of 16 read and proposal
  scenarios and 3 of 3 approved-write scenarios passed (delete_by_label, flux_helmrelease_suspend_resume,
  secret_rotate_and_delete). That image carried this branch's client.py, without the Kimi (moonshotai) support that only
  `test` has, so Kimi requests to the k8s agent on test failed from about 02:33 to 03:13 UTC. Replaced by 2612160306-test,
  built from the merged tree: real_instance_health, read_rollout_status and delete_by_label passed on each model.
  Jenkins then built 2612160321-test from the pushed `test` (b3b2ef3), now running for worker and API: the same three
  scenarios passed on each model.
  The Kimi call on `test` still has its own 4096 default and no cut-off check. Not run: the full e2e on this image, a cut-off answer inside a deployed task, oncall live.

## 2026-12-16 - Full review of the k8s agent and its fixes (II-25901)

A review of the k8s agent's code, tests and docs found errors that the suite did not cover. All findings rated P1 or P2
and the documentation errors are fixed on the feature branch, each with a regression test. What changed, and why:

- Request and background are separate (stepkit.py: `split_request`, `request_only`). The coordinator appends "## Context
  from previous steps" and "## Current time"; an object, size or action named only there could become the target of the
  change. Gates and stated values now read the request alone. Tests: tests/test_k8s_request_context.py.
- Relative amounts (tools/amounts.py): "add 2 replicas", "by 512Mi", "double" are worked out from the value now, with
  words and sum in `requested`. "by N" could be taken as the total, which turned an increase into a decrease.
- Generic operations: a selector written outside `options` is no longer dropped (it widened a delete to every object);
  taking finalizers off is not reversible; a delete that narrows its objects ("failed", "except x") never becomes every
  object; a request for two changes to one workload is planned whole. Typed actions that cannot hold a stated value hand
  over to the generic path instead of dropping it.
- Generic path, model answers: JSON that does not parse is asked for once more (claude-haiku-4-5 leaves out a closing
  brace of a nested patch; the refusal used to blame the request). A selector that wants one key to have two values is
  answered with an error instead of an empty list. When every read finds nothing, the refusal says what was looked for.
- Wording gates: many ordinary phrasings are accepted. A verb inside a name is not a request: "set the image to
  registry.k8s.io/pause:3.9" was read as a second change, a rollout pause.
- Redaction: more secret names (`*_PASS`, `*_KEY`, `*_AUTH`), name/value pairs inside text, and every annotation of a
  Secret that copies its manifest. Useful values that are not secret (booleans, counts, Secret names) are shown.
- Reads: table filters are compared as the request words them (tools/table_filters.py), and one that cannot be compared
  is reported instead of matching nothing. Pod status as kubectl prints it, event series times, node events, init
  containers and sidecars, StatefulSets and DaemonSets in health reports.
- Verification: StatefulSet partitions and OrderedReady, init container failures, paused and 0-replica workloads, HPAs at
  0 replicas. `expand_pvc` is `reversible: false`.
- common/ (every agent kind): the request's keys are taken off the message before a task is stored; a cancel always
  reaches the workflow, also after an API restart; a finished task does not change state again; the single-use record
  counts only once it is on disk; a plain message on a running task returns it unchanged; finished tasks leave the API's
  memory; a refused or cut-off model answer is an error.
- Docs: docs/K8S_AGENT_INTERFACE.md is updated for all of the above (section 12 lists the added fields; the contract stays
  0.2.0). The removed signing settings are gone from README.md and .env.example.
- Correction to the entry above on the LLM output limit: the k8s kind does honour `llm.max_tokens`. The request's config is
  passed on unvalidated, so the field is not dropped.

Existing tests whose expectation changed, because the behaviour did: the audit test now sees the cancel as accepted; the
.env.example test leaves out five settings that exist only to be refused; the masked-column test uses the header "Client
Secret"; `test_scale_refuses_negative_and_unquoted_numbers` uses "to a few". The fake cluster now honours `status.phase`.

Verified on the final code (Python 3.12): unit suite 4972 passed, 3 skipped. tests/integration/kind 60 passed on a local
three-node kind cluster (Kubernetes 1.37, Flux CRDs). tests/integration/fullstack 45 passed (API, Temporal, worker pod).
Real models against the fake cluster, 42 requests three times each on claude-haiku-5-5 and claude-haiku-4-5: no wrong
target or amount proposed. After that run only the generic path's answer handling changed; three requests were run again
eight times each on claude-haiku-4-5.
Not verified: nothing is deployed, so the live e2e on test has not run, including the new scenarios of
scripts/k8s_agent_live_test.py (para_scale_by, para_memory_by, para_undo, ctx_restart, ctx_scale, ctx_pvc and others).
The review's P3 findings are not fixed.

Known and left: task files written before this fix can hold a key until the 7-day prune. "Evict pod X" is not read as a
pod delete, and "half a core" is not understood. A value such as `DATABASE_URL=hunter2pw`, with nothing that marks it as a
credential, is not masked. claude-haiku-4-5 sometimes invents an object in "all except x" deletes; the dry run refuses it.

Full live e2e on test (2026-12-16, image 2612160557-test for API and worker, claude-haiku-5-5, 05:54-09:21 UTC; this
covers the "nothing is deployed" note above): 223 scenarios, 220 passed, 2 failed, 1 skipped (writes_switch: the test
deployment mounts no switch ConfigMap). Afterwards the fixtures matched deploy/k8s-agent-e2e (kubectl diff is empty), no
node was left cordoned and no test object was left over. Both failures are agent bugs, fixed here:
- ctx_scale: "Scale the plain deployment in namespace ari-k8s-e2e" was refused as unclear, 2 of 2 times. A Deployment has
  the same name as that namespace, so it alone was offered to the model and e2e-plain was not in the list. A workload the
  request names only as a namespace no longer narrows the list, and a namespace quoted with the name is not read as that
  workload (capabilities/find_workload.py). Real models on the fake cluster with the fixtures' Deployments: 12 of 12 right
  on claude-haiku-5-5 and on claude-haiku-4-5, against 0 of 12 before.
- reviews: the model sometimes (1 of 8 proposals) asks for the base64 form of the token in a TokenReview's `$secretRef`, so
  a valid token was reported as "invalid bearer token". `encoding` is now set by the field where Kubernetes fixes it:
  base64 in a Secret's `data` and a ConfigMap's `binaryData`, the value itself in `stringData`, a ConfigMap's `data` and
  a TokenReview (tools/operations.py, _set_encodings; interface doc, "$secretRef"). Elsewhere, such as an env value, what
  the model wrote stands and is shown in `operations_display`.
Verified: unit suite 4975 passed, 3 skipped; tests/integration/kind 60 passed on a local three-node cluster, with the
TokenReview test now also asking for the base64 form. Not verified: the two fixes are not deployed, so ctx_scale and
reviews have not been run again on test.
Seen on the merged `test` tree, not from this work: tests/test_sandbox_user.py::
test_each_repository_gets_its_own_build_cache_home fails, and failed on test before the merge too (b3b2ef3).

The two fixes live on test (2026-12-16, image 2612160933-test for API and worker, claude-haiku-5-5; this covers "the two
fixes are not deployed" above): 20 of 20 scenario runs passed: ctx_scale 3 times, reviews 5 times, and once each
ambiguous, ctx_restart, ctx_memory, ctx_pvc, ctx_namespace, para_scale_by, scale, create_secret, secret_rotate_and_delete,
configmap_lifecycle, generic_apply and health_prefix. The fixtures matched deploy/k8s-agent-e2e afterwards. The log does
not show whether the model asked for the base64 form in any of the five reviews runs (it did in 1 of 8 proposals before);
the kind test covers that form. The other scenarios of the full run were not repeated on this image.

## 2026-12-16 - Integration test through ARI Chat on test with the updated mcp-service branch, and the agent fixes it led to (II-25901)

**Set-up.** mcp-service was built from its `test` branch plus the uncommitted companion changes (branch
`II-25901-k8s-agent-integration`) and swapped in temporarily; 91 scenarios in plain language (reads, health, writes with
approve and reject, drain, RBAC, Secrets, approval edge cases) ran against system TST with claude-haiku-4-5. 37 were typed
in the ARI Chat page; when the account's daily token quota ran low the rest, and every later full pass, went through the
same mcp-service's `/api/v1/message`. Writes went to `ari-k8s-e2e` only, except node and cluster-scoped proposals.

**Agent fixes (not committed):**
- `find_workload`: a workload named like the namespace (Deployment `ari-k8s-e2e` in `ari-k8s-e2e`) was taken as the target
  when the request wrote the namespace without the word ("everything in X", "is web in X healthy", "the X cluster").
  Seen live: a namespace with crash loops reported healthy, a Deployment that does not exist reported healthy, and writes
  refused as two names. Such a name is now a place: the other workload named is the target, else the model chooses from
  the whole namespace.
- Reply guidance (`meta.py`): the output of an exec, attach, cp, proxy or portforward is always quoted, or said to be empty.
- `kube_operations`: a GET asked for over a port-forward is written as its payload; it was dropped without a word.
- `create_service`: an unstated type is ClusterIP (it was refused); any other type must still be written. A request that
  mentions a workload or pods without labels goes the generic way, so the selector is never `app=<service name>` by mistake.
  The refusal test that expected the old behaviour was changed.
- `drain`: an unowned pod and an owned pod that both use emptyDir broke the proposal with a TypeError;
  `empty_dir_workloads` now names the first `Pod/<namespace>/<name>`.
- K8S_AGENT_INTERFACE.md: shapes of `ignored`, `gaps` and the drain lists, where background ends, what a FAILED
  confirmation leaves, the state seen after a duplicate confirmation, 500 against "Internal error", section 12 additions.

**Verified.** Unit suite on Python 3.12: 4991 passed, 108 skipped. Full pass before the fixes 72 of 91, after most of them
82 of 91; on the last image (2612161227-k8sint) the 45 scenarios that read, had failed or were high-value were repeated,
leaving 84 of 91. In the page after the fixes: creating a Service, namespace health, a missing Deployment, RBAC and the
ConfigMap life cycle passed. **Not verified live:** the `drain` fix (unit test only; the new test fails on the old code).

**The 7 left.** One is a check that was too strict (approve after a proposal lapsed makes a new proposal; nothing runs). Six
come from how mcp-service's coordinator model words or splits the request: "in place" dropped from a pod resize, one of two
labelled ConfigMaps asked for, a dry run asked again as a change, a question about a namespace, a subject kind or a system
the user had given. All writes still waited for approval.

**For mcp-service.** After one approved change in a session the coordinator wrote the next proposal, and its success, itself
without calling the agent (offline with claude-haiku-4-5: the agent was called in 1 of 10 tries, also with the history as
its main branch stores it). The companion branch rewrites earlier proposals in the history as tool calls: 28 of 30 called
it. Its unit suite: 13 failed, 781 passed; the same 13 fail without the changes.

**Test environment afterwards.** Both mcp-service Deployments and `ari-k8s-worker` are back on 2612072333-test and
2612160933-test, the fixtures match deploy/k8s-agent-e2e, and the `insightfinder` HelmRelease, suspended during the run, is
resumed.

**The fixes live on test (2026-12-16, images 2612161303-test, then 2612161309-test, API and worker; claude-haiku-4-5, calls
straight to the agent).** The five changed source files in the worker equal `origin/test`. All passed: namespace health and
"the X cluster" health list the failing pods, a missing Deployment is reported as not found, `date` run in a pod is quoted in
the reply, a port-forward GET is sent and its answer quoted, a Service with no type is created as ClusterIP (for a named
Deployment with that Deployment's labels), and `drain` is proposed for a node with an unowned and owned emptyDir pods (the
proposal was cancelled; the drain itself was not run). The reply quotes output inline as often as in a code block, so
the interface doc says either. Three calls got 503 while the second image replaced the single API pod; repeated after it,
they passed. The fixtures match deploy/k8s-agent-e2e again.

## 2026-12-17 - Pull request titles start with the target branch

- The CVE scan pipeline sends the same fix separately for test, staging, the production branch and customer
  branches such as visa-sep-30-2026, and the resulting pull requests had identical titles, so a reviewer could not
  tell from a list which branch each one targeted.
- Asking for a branch tag in the request did not work. On stg, five pull requests opened from requests that asked
  for "[<branch> branch]" at the start of the title came out without it (InfrastructureCore #18818, #18819, #18823;
  AI-WatchTower-Backend #1028, #1029): generate_change's own instruction asks the model for a short title under
  70 characters, and plan_pr then puts "ARI: " in front of whatever it writes.
- `publish_pr.plan_pr` now adds the tag in code: the title is "[<base_ref> branch] ARI: <title>", using the same
  base_ref the pull request targets. Any copy of the tag the model or the planner already wrote is removed first,
  so it is never doubled. The fix branch name is still derived from the untagged title, so branches keep the
  ari/ari-... shape.
- Tests: five new cases in tests/test_propose_pr.py (default base, base_ref override, tag already present,
  planner title, branch name). tests/test_propose_pr.py and tests/test_capabilities.py pass (75). Full suite on
  Windows: 874 passed; the remaining failures and collection errors are the known Windows-only gaps (fcntl,
  opentelemetry.sdk), not run here.

## 2026-12-22 - New agent kind `cve`: fixes scanner findings with a fixed plan (II-26473)

- Why its own kind: CVE findings went to the on-call agent as prose. Its planner replaced that prose with a short
  `params.instruction` for `generate_change`, so the rules (same version on every branch, whole artifact family) were
  lost, and the prose was also cut at 8,000 characters upstream. InfrastructureCore pull requests 18797 and 18823
  moved jackson-core/databind to 2.23.1 and left jackson-annotations at 2.22.
- `AgentMeta.fixed_plan` (new, optional): the plan comes from a function of the config and `plan_task` makes no LLM
  call. Other kinds are unaffected. This was preferred over a planner policy, which would still pay for, and depend
  on, a planner answer that is then thrown away.
- Everything that can be decided from files is (`triage`, the check after the edit, title, body, reply). The model
  only writes the edit and runs the build. An open pull request counts as covering a finding by the content of its
  head commit, not by title or author, so a wrong one cannot block the right one.
- Lockstep families are a list in `manifests.py`, not derived from the groupId: dev.langchain4j versions its
  integrations apart from its core.
- A pom under the Spring Boot parent can pin a package by overriding the parent's property (`jackson-2-bom.version`)
  with no entry of its own. `manifests.py` lists those properties; without it, AI-WatchTower-Backend pull request 1024
  (visa branch, correct) was judged incomplete and would have been opened a second time.
- The step names `clone_repo`, `generate_change` and `verify` equal the on-call kind's because the opencode agent,
  build cache and lost-sandbox re-clone are chosen by those names. Renaming one silently loses that.
- `verify` compiles only. The full InfrastructureCore suite outlasts the step, and reports failures the branch had.
- `tools/workdir.py` uses `common/sandbox_user.py` when the branch has it (II-25859; staging and test do, main does
  not yet). Drop the ImportError fallback once main has it.

Added 2026-12-23, after the first live run on test (chart oncallari 0.3.27, images 2612230324-test):
- The first `skip_pr` run (AI-WatchTower-Backend staging, tomcat-embed-core 11.0.27 to 11.0.29) completed in 11m17s
  with the expected two-line pom.xml change. About ten of those minutes were opencode at full CPU doing nothing useful.
- Cause: opencode 1.18.31 installs `@opencode-ai/plugin` into its config directory at every start (`config.ts`,
  `npm.ts`), in process and with no switch. Our config directory is new for each request, and the sandboxed path
  (II-25859) also gives each request a new HOME, so there is never an npm cache. Meanwhile the event loop is blocked:
  a finished mvn stayed a zombie until the install ended. This affects every kind that runs opencode.
- `common/opencode_runtime.skip_plugin_install` writes what opencode checks before it installs. Recheck
  `Npm.install` when raising the opencode version: if the check changes, the stall returns silently.
- Measured in the test worker pod with a stand-in model server, cpu per 5 s: without an npm cache 87-136% and still
  going after 62 s; with one, about 30 s of it; with the install skipped, 2% from the tenth second on.
- Ruled out before that: size of the models.dev catalog, file watcher, default plugins, fff search, snapshots.
- Still to do: the reply of a `skip_pr` run does not say whether the build passed.

Added 2026-12-23, second live run and the build result (images 2612231157-test):
- The same `skip_pr` request with the install skipped completed in 2m41s instead of 11m17s, with the same upgrade:
  `generate_change` took 17s (279s before) and `verify` 138s (about 390s), two builds of about a minute each.
- That reply did not say how the build went, which closes the "Still to do" above: the reply now states it whenever a
  file was edited, and it no longer points at a pull request's CI when no pull request was opened.
- New artifact `build` (`verify.build`). It is absent when Temporal cuts `verify` off, because the workflow then writes
  the step's result itself; only `passed` may be read as "it builds".
- Not verified live yet: the new reply and artifact, and a run that opens a pull request.

Added 2026-12-28, first pull request, and families found instead of listed:
- Verified live on test (images 2612231348-test): the reply with `Build: passed`; a run that opened
  AI-WatchTower-Backend 1048 in 1m42s; the same request again, which named 1048 and opened nothing.
- InfrastructureCore pull requests 18871 and 18874 (on-call agent) raised kafka-clients and left kafka-streams at
  3.8.1. This kind would have done the same, because `org.apache.kafka` was not a listed family.
- For Maven a family is now also every package of the same group that Maven Central published within a day of the
  target release (`Repository.family_members`, `tools/maven_central.py`). Sharing a group and a version number is not
  enough: commons-text and commons-csv both have a 1.10.0, 126 days apart. Real families measured: minutes at most.
- `LOCKSTEP_FAMILIES` stays for what this cannot find: families across several groups, and jackson-annotations, whose
  version string differs. This replaces the 2026-12-22 note that families are only listed.
- When the fix changes the major version, a member on any release of the old major moves too (kafka-streams 3.8.1 is
  not 3.9.2). Within one major a mix the branch already had is left alone, so a small fix does not grow.
- A package the manifest did not pin is compared by the scanner's `current_version`, so raising a transitive
  openhtmltopdf-core also takes the openhtmltopdf-pdfbox entry along.
- The family is named in the model's instruction, enforced by the check after the edit, and listed in the pull request.
- Maven Central is asked only when such a candidate exists. A failed read fails the step, as a GitHub read does; it is
  not taken for "no family". A release Central does not have is not a member.
- `kafka.version` is the Spring Boot property for kafka.
- Checked read-only with `triage` on the real repositories: kafka-streams is found on InfrastructureCore test and
  staging, langchain4j and langchain4j-open-ai for langchain4j-ollama (not langchain4j-chroma), nothing for commons-text.
- Not verified: a live run with a family found this way, and whether InfrastructureCore compiles with kafka 4.2.2.
- Known gap: npm, Go and Python packages have no family check.

Added 2026-12-28, the build result no longer comes from a model:
- InfrastructureCore 18879 (kafka-clients and kafka-streams 4.2.2, the first family found by publish time) was right,
  but its text said the project was built and compiled. Its CI failed at testCompile
  (ConsolidationDampeningProcessorTest:354), as it had for 18874. `verify` was told to compile the test classes, met
  that error, and still ended with `RESULT: PASS`, which was all the step read.
- `verify` now runs fixed commands itself (`tools/build.py`) and reads the exit code; it makes no model call. The
  on-call kind's `verify` still trusts that line.
- When the build fails, the branch is built once more without the edit, in a second worktree beside the checkout, and
  the errors are compared. `failed` is only what the edit broke, and only that goes back to `generate_change`.
  `already_broken` (the branch did not build before either) and `unfinished` (no time, killed, nothing to compare)
  still open the pull request, which says so. They are separate names because the workflow sends `failed` and
  `inconclusive` back to `generate_change`.
- Jars kept in the repository (InsightfinderSDK, IFUtility) are installed when Maven reports them missing, by file
  name, as the repository's CI does.
- `reserve_build_cache_home` takes a repository URL only where the sandbox users exist (not on main yet).
- The reply and the `cve_report` artifact now name the packages moved together (`moved_together`). An edit that only
  shifts indentation is sent back once, never refused.
- Checked in the test worker with this code on InfrastructureCore test and kafka 4.2.2: `already_broken`, the same
  line as CI, two builds of 180 s each, run as the sandbox user. Not verified: a complete run of the deployed agent, a
  change that breaks the build live, and the Go, npm and Python commands against real projects.

Added 2026-12-30, one pull request for each group of related packages:
- Asked for by the user when the pull requests of the old flow were reopened: one pull request with every finding of a
  branch can only be merged or reverted as a whole, so one bad upgrade holds back the others.
- `cve_agent/groups.py` decides the groups from the request alone, before GitHub is read, because the plan is made
  then. Related: a shared advisory id, a listed family, or the same Maven group / npm scope with the same current or
  fixed version. A shared Maven group alone is not enough (commons-text and commons-csv).
- The steps `triage` to `publish_pr` run once per group. `next_group` returns `inconclusive`, which is only the status
  the workflow's `on_failure: goto` acts on, to go back to `triage`. A loop was chosen over repeating the steps in the
  plan: `goto` finds the first step of a name, and `results` holds one result per step name.
- Because of that last point a step can see an earlier group's result. Each step's result carries its `group`;
  read it through `groups.of_current_group` wherever a leftover would matter (the build failure sent to the model, the
  reply). The workflow writes the result of an interrupted `verify` itself, without that number.
- `workflow.py` (all kinds): when a step sends the run back, the attempt counters of the steps in between start again.
  Without it the second group had no second edit after a failed build. No other kind has one loop inside another.
- With several groups, `generate_change` and `verify` report a final failure (`refused`, `rejected`) instead of ending
  the run; `conclude` fails the task when every attempted group failed. A request with one group plans the same five
  steps and behaves as before.
- Each later group is cloned into `group-<n>/` of the workspace and the previous checkout is deleted.
- `manifests.changed_elsewhere` rejects an edit that adds, removes or moves any dependency outside the group (Maven,
  npm, pip; not Go, where `go mod tidy` raises others). Seen live the same day with one package per request: cron pull
  request 32 (certifi) took an oauthlib line over from main's excerpt, and on InfrastructureCore langchain4j-chroma,
  which has its own beta releases, was set to langchain4j's 1.11.14, which does not exist for it.
- Limits: all groups share the 3000 s budget. A worker killed during `generate_change` still ends the run. With
  `require_approval` only the first group is proposed. The reply lists what was not reached; sending the request again
  continues, because opened pull requests count as covered.
- Pull requests of one branch edit the same file, so merging one can put the next in conflict.
- Verified: whole runs through the real workflow and steps with stand-in tools (tests/test_cve_groups.py), each of four
  deliberate defects caught by them; every other test file gives the same result with and without the change on Windows.
- Not verified: a live run with several groups.

Added 2026-12-31, a package the pom does not declare is fixed by raising what brings it:
- AI-WatchTower-Backend 1053 and 1055-1057 fixed springdoc-openapi-starter-common with an exclusion and a second pin,
  18 added lines, where raising springdoc-openapi-starter-webmvc-ui from 3.1.1 to 3.3.1 was enough. The user asked why.
  The rule said to exclude and pin every transitive package, and the check refused an edit without that pin.
- `carried_by` (triage) names the family members that bring the package at the target version, read from the poms on
  Maven Central (`brought_version`). Then only their version may change: an entry or exclusion for it is sent back.
  Exclude and pin stays for a carrier of another project, an existing exclusion, or a version the parent pom sets
  (`parent_manages`), because that one wins over what a dependency brings.
- Everything that asks "is it fixed here" had to learn this too (`Repository.fixed_version`): a branch or pull request
  with only the raised carrier would otherwise count as not fixed and get a second pull request.
- After the build `resolved_versions` reads `mvn dependency:tree`. When Maven still uses another version, the run goes
  back once and pins it (`not_carried`). When Maven cannot say, the pull request leaves that sentence out.
- A branch that pins the package explicitly is not shown to the model as the example; it would copy the pin.
- Maven Central answers a blocked address with 404 and `Retry-After: 86164`, not 429 (seen 2026-12-31 on a laptop).
  `release_time` took that for "no such release", which silently drops family members. It is now refused with a clear
  message. Poms are kept in memory per worker to ask less often. Do not probe Maven Central in loops.
- Verified: tests/test_cve_carried.py, six deliberate defects caught; triage read-only on AI-WatchTower-Backend staging
  and dev finds openhtmltopdf-pdfbox as the carrier of openhtmltopdf-core. Other test files fail the same on Windows
  with and without the change.
- Not verified: a live run, and `mvn dependency:tree` in the worker.

Verified: new unit tests (tests/test_cve_*.py) on Python 3.12, on main's code and on staging's; every other test file
gives the same result with and without the change on Windows. `triage` and the edit check were run read-only against
the real InfrastructureCore, with test, staging and dev set back to the commits before their jackson fixes: 18797 and
18823 were judged incomplete, the edits that were merged passed, and the generated titles equal those of 18830-18832.
The same read-only `triage` on the live AI-WatchTower-Backend (test, staging, dev, visa-sep-30-2026) and
InfrastructureCore test matched each finding to the right open pull request or to what is already merged.
Not verified: a run with a live opencode and LLM key, the built image, `refresh_lock` against real go/pnpm projects
(a go.mod with private modules needs credentials `go mod tidy` does not get here), and the sandboxed path on Linux.

Checked against earlier entries before the first deploy:
- The correction rounds in `generate_change` now share one step deadline. Each opencode call is bounded by the whole
  step's (see 2026-09-25), so a second or third round could have been killed by Temporal with nothing reported.
- `verify` asks for at most three build commands, as the on-call kind does since 2026-12-08 (II-25920), but not for
  `mvn -o` first: a version that was just raised is not in the local cache yet, so the offline build would always fail.

Deployment (prepared 2026-12-22, not deployed):
- charts: oncallari 0.3.27 adds `ariCveAgent`, the on-call kind's shape (repo and build cache PVCs, 6Gi worker,
  the II-25859 securityContext) with `-cve-` in every resource name. `helm template` of the on-call, k8s and action
  releases with test's values is unchanged.
- test-fluxcd: release `ari-cve` (`fullnameOverride: ari`, so ari-cve-api and ari-cve-worker, in-cluster only) and
  Temporal namespace `cve-ari-agent`. It reuses test's on-call payload key and agent API key Secrets.
- The Jenkins publish job lists its Dockerfiles by hand; `Dockerfile.cve` has to be added there per branch. The
  GitHub workflow that also lists it is disabled.
- Order: this code, then the image build, then the chart, then test-fluxcd. An API image without this code does not
  fail on `AGENT_KIND=cve`: `agent_meta._agent_package` falls back to the on-call kind.

## 2026-12-22 - Usage on pod listings, and a default order for pods and containers (II-26469)

Asked for by the mcp-service side, which picks the columns a user sees and needs the facts from here.

- `tools/table.py`: a `Pod` table has the six usage columns of the `Container` table. The amounts are the sum over the
  pod's containers; each percentage is the highest of its containers, because a container is killed at its own memory
  limit and a sum hides one that is nearly full beside an idle sidecar. Unknown is null, and finished pods keep their row.
- `Pod` and `Container` tables are sorted by restarts, then memory and CPU % of limit, then memory and CPU % of request,
  descending, when the request states no order. It is applied before any cut and echoed in `query.sort`; a stated order replaces it.
- Tables return every matching row; the cap of 200 (and of 60,000 characters for kinds read through discovery) is gone.
  `query.limit` is null unless the request states one. Catalog kinds are read and reduced page by page
  (`Kube.list_page`), so one table covers up to 20,000 objects (`read.MAX_LISTED`, was 5,000), a bound for the
  worker's memory. Past it, or when a table is too large for one result (`table.carried`), the result says so.
- `common/orchestration/payload_codec.py` (every agent kind): a payload over 256 KB is masked, then compressed with xz.
  Temporal refuses payloads over 2 MB and a run's last payload holds the table twice: 5,000 pods did not fit before. Such
  a payload is not readable in Temporal's UI. The API and the worker must both have this version before one is sent.
  A payload unpacks to at most 128 MB, so a small crafted one cannot use up the process's memory.
- `query_resources`: every Pod listing also reads PodMetrics, beside the pod list. Metrics that cannot be read are a gap
  only when there are rows. The query prompt keeps a request for pods with their usage on kind `Pod`; `Container` is for a
  request per container and for the configured requests or limits, which a Pod row does not have.
- Health reports, full reads and operation outputs are whole too. The agent's job is to return everything; what a caller
  does with it is the caller's decision. `check_health`: every finding, pod, event group and crash log tail (each
  container's last 2,000 lines or 64,000 characters). `read_resources`: whole lists, logs and events, 20 reads a request; a
  limit counts only when the request states the number. exec, attach, proxy and port-forward: 4 MB (was 64,000 bytes).
- What still bounds a result, always marked in it: 8,000,000 characters per request (the worker's memory), 20,000 objects
  per kind, and what one Temporal payload carries (`tools/carry.py`: 1.5 MB compressed, two copies). The newest part of a
  log is kept. The kubelet's `limitBytes` keeps the oldest part, so the client no longer uses it.
- Whole lists made one old cost visible: scrubbing re-read the same Secrets for every pod, one request at a time, and
  the read-only check below had not finished on test after 10 minutes. `client.PodText` now reads each Secret once per answer and scrubs ten objects
  at a time. The number of pods it covers per answer is 2,000 (was 50); text of further pods is withheld.
- The summary-writing model still gets a shortened copy (`stepkit.prompt_view`) and is told that the caller has the rest.
- Memory limits are set per environment in its fluxcd repo, not in the chart (no chart release for a resource change). The
  chart defaults (worker 512Mi, API 256Mi) are too small for large results: use worker 1Gi and API 512Mi. test-fluxcd sets
  both. Four reads of a 6.5 MB log at once peaked at 503 MB on a laptop.
- Tests whose expectation was an old cap were changed to expect the whole result; new tests cover each remaining bound.
- docs/K8S_AGENT_INTERFACE.md sections 4.3 to 4.5, 5.10, 8.2, 11 and 12, and docs/K8S_CAPABILITY_MATRIX.md. The schema stays `k8s.query_result/v1` (additions only).
- One existing test expected API order for a pod listing; its expected order now has the pod with restarts first.

- A request can also state how much it wants, for every capability that returns several things; without a number the result
  stays whole. A number counts only when the request states it, in digits ("1,000") or words ("ten", "the latest event"):
  `table_filters.number_stated` drops one the model made up, `stated_count` supplies one the model left out.
  - `check_health`: findings, pods, warning events and crash log lines (`limits` in the report; the omitted counts say the rest).
  - `read_resources`: `top` and a list of full objects missed a stated number when the model left it out. New: the first N lines of a
    log (`headLines`) or of a text `raw` answer, and N events of a `describe`, revisions of a `rollout-history`, `api-resources`.
    `sinceSeconds` is dropped when the request states no time.
  - A limited list of Events took the first ones by name; it now takes the newest. `Event` tables are sorted newest first.
- Two fixed cuts were left and are gone: a proposal's dry-run `diff` (60 fields of 300 characters) is whole unless the proposal
  would be too large to show, and a feature's `kubelet` groups name every node read (was 10).
- One test expected no limit for "top 50 pods" when the model answered 5; it now expects 50, the number the request states.

Verified (tables): unit suite on Python 3.12, 5001 passed, 108 skipped. This code run locally, read-only, against the test
cluster: all 240 pods and all 309 containers returned, in the right order. The real workflow and codec on a local Temporal
server with generated rows and stubbed activities: 5,000 and 20,000 pods come back whole (0.4 s and 1.7 s; the 20,000 are
a 0.7 MB payload); with compression off 5,000 fail on Temporal's 2 MB limit. The query prompt on claude-haiku-5-5 (through the Claude Code
CLI, nine requests twice): kind and sort right 18 of 18.

Verified (health, reads, outputs): unit suite on Python 3.12, 5013 passed, 108 skipped. This code
run locally, read-only, against the test cluster: a cluster-wide health check listed all 232 pods, 9 findings and 8 crash
logs in 23 s; a full pod list had all 232 pods (18 s), Events 454 of 454, ConfigMaps 163 of 163; a 6,498,624-character log came
back whole. The real workflow and codec on a local Temporal server with stubbed activities: a health report with 5,104
pods and 60 crash logs (5.7 million characters) came back whole; a 9.1 million character log of random ids was cut to its newest
5.8 million, marked as cut, and the run completed.

Verified (stated quantities): unit suite on Python 3.12: 5077 passed, 108 skipped, and the one test described above failed; it
passes since its expectation was changed (no other change after that run). This code run locally, read-only, against the
test cluster, with claude-haiku-5-5 as the planner and reader (through the Claude Code CLI): 23 different requests with and without a number
over health, tables, logs, `top`, events, revisions, kinds and full objects each returned the stated number, or everything.
The pod described had no events, so a limited `describe` is covered by unit tests only, as are the whole `diff` and the `raw` limit.

Verified (deployed on test, images 2612230324-test, 2026-12-23): 11 read-only requests through the agent's API with
claude-haiku-5-5, all completed. Whole: a cluster health check (236 pods, 9 findings), a pod table (236 of 236, 226 with
usage), the full objects of all 236 pods (1.9 million characters). Stated quantities: 3 findings with 10 log lines, 10 pods, the
last 5 events, top 5, 3 ConfigMaps, 30 log lines, 2 revisions. Peak memory since start: API 150 MiB of 512, worker 373 MiB of 1024.

Checked again against the request (test, images `2612240036-test`, 2026-12-24, claude-haiku-5-5, 12 read-only requests four times each):
kind, whole tables (274 of 274 pods), default order, its echo in `query.sort` and stated orders are right in every table, and the memory
percentages of the pods agree with their containers'. Two findings:

- The model sometimes narrowed `columns` when a request only mentions usage, which the prompt forbids and no code checked. "list the
  pods in namespace X with their CPU and memory usage" lost the percentages, `restarts` and all other columns in 1 of 4 runs,
  "each container's CPU and memory" in 1 of 4. A plain "list the pods" never did. Fixed on 2026-12-24: `table_filters.columns_stated`
  lets a selection through only when the request asks for only some columns ("only the name and status", "the columns name
  and node", "nothing else"); otherwise every column is returned and `ignored` names the ones dropped. In doubt it returns
  every column. Two tests that selected columns without the request asking for only those now ask for them.
- "sorted by memory usage" is sometimes a `top` read, not a table (section 4.5 of the interface doc). Not changed.

Verified (the fix): unit suite on Python 3.12, 6264 passed, 114 skipped. The query capability with claude-haiku-5-5
over a fake cluster, 8 requests four times each: columns right 32 of 32; in 3 of them the model had narrowed and the code put the
columns back. The live scenario `count_pods_usage` now checks the columns, and `query_only_columns` is new.

Verified (the fix, deployed on test, images `2612240330-test`): nine listing scenarios of the live script passed, those two among them.
The requests above and two that ask for only some columns, 14 in all, four times each: 54 of 56 came back as tables, all with the right
columns, rows and order (the code put the columns back in 4 of them); the other two were "sorted by memory usage" answered by `top`.

Verified (through mcp-service on test, 2026-12-24): its image `2612231945-test` has its side of this ticket (stg and main do not yet).
17 read-only messages to its `/api/v1/message` with claude-haiku-4-5, not typed in the ARI chat page: 15 reached the agent, and all 15
answers were complete tables (up to 276 pods): the four % columns, most restarts first, and only the stated order when there is one;
"only name and restarts" shows just those, and images and owner when asked for next. The other two ("list the pods of system TST", "all
pods in the cluster of system TST") ended in a question back from its coordinator, before the agent was called; with "Kubernetes cluster
of system TST" they worked. K8S_AGENT_INTERFACE.md 4.4 and 10.1 now list the columns, give an example and say that a listing
by CPU or memory use can be a `top` read.

Verified (ARI chat page on test, signed in, System set to TST, 2026-12-24): with the system named in the message, or given when the chat
asks for it, every listing came back as a table in the page with the right columns and order: a namespace (112 pods), the whole
cluster (274), usage, by age (oldest first), by memory (highest first), per container (122), and only name and restarts. Seen on
the chat's side, not the agent's: the system chosen in the page's System list does not reach mcp-service (its handshake log
has no `system_name`), so a message that does not name one is answered with "which system?", and so is "list the pods of system
TST"; asked to also show images and owner, it wrote its own 93-row copy of the table above the complete one (112), and took 88 s.

Not verified: no run on a cluster without metrics-server (unit test only), the memory for several of the largest results at once was not measured in
the container, and a large command output was tested only with fakes.

## 2026-12-23 - Second full review of the k8s agent, and the fixes (II-25901)

A review of the whole branch (code, tests, fixtures, docs), the fixes, then a review of the fixes and a second round. What a
caller sees is in the history of docs/K8S_AGENT_INTERFACE.md (2026-12-23); this is what changed inside and why.

Reading the request (the cause of most wrong proposals):

- `tools/request_places.py` (new) is the one reader of the namespaces a request mentions. Each is attached to the object,
  set aside (left alone, or where another thing is) or unclear. Before, a namespace said without the word was ignored and
  the default one was changed. Unclear, or several attached: a change is refused. For a workload the model is asked, and
  one unclear namespace is used when it reads the same one. It is long because it reads free text; extend it with a test on both
  sides, and let new cases end up unclear rather than attached.
- A stated kind that does not match, a workload in another namespace than the one named, and several containers with none
  named are refusals now; they were proposals about something else.
- Several changes in one request become one generic proposal. A typed action that cannot hold a stated field goes the
  generic way instead of dropping it. Names a request excludes are never targets.
- Direction words ("scale up ... by 2"), "newest/oldest N", and numbers that only describe the cluster are read in code
  (`tools/amounts.py`, `tools/table_filters.py`).

Writes and streams (`tools/client.py`, `write.py`, `operations.py`):

- No redirect is followed. A pod or Service behind the API server's proxy could answer a proxied request with a redirect to
  the API server, which was then sent with the agent's own credentials (reproduced on kind: a GET returned the
  namespace's Secrets, a DELETE deleted a ConfigMap).
- No write is sent twice; urllib3 re-sent one after a dropped connection. Reads of the API server are asked again.
- exec, attach and port-forward run on our own websocket loop with one deadline and a byte limit. The client library read
  the whole output first: `yes` ran for 50 s and took 3.1 GB, now it stops at the limit (0.1 s, 87 MB). An exec that ends
  without an exit code is failed, or unknown when the connection was lost; it was reported as done.
- An approval is refused when what the change replaces or names by position changed since the proposal.

`common/` (every agent kind):

- `redaction.py`: status words, code, test ids and object names are no longer masked; credentials after `Authorization: Basic`,
  `Token` and others are. The first version of this fix showed credentials that were masked before; it was turned round, so that
  only a closed set of clear cases stays readable.
- A cancel that crosses the start of a confirmed run stops that run (the task was cancelled while the change went on). A
  cancel of a run that has ended waits for its result, which was lost before.
- A paused task leaves the API's memory after 10 minutes. Results of 1 MB and more are published one at a time.
- `pyproject.toml`: a bare `pytest` collects `tests/` only.

Tests changed openly, besides new ones: two sidecar tests now name the container, "restart checkout on staging" moved to the
requests without a place, "web can't reach the api in namespace staging" expects shop/web, seven redaction samples that
were readable are masked, and the test of a request whose answer is lost uses a proxied GET, since plain reads are asked again.

Memory: the API holds a result several times while publishing it. A table of 20,000 rows brought it to about 450 MB, three at
once to about 590 MB (on a laptop). test ran it with 512Mi and has 1Gi since the same day (test-fluxcd); stg and
prod get the same limit for the API and the worker from eks-fluxcd since 2026-12-24 (`6960d1bcc`, both rolled out and ready).

Verified: unit suite on Python 3.12, 6216 passed, 114 skipped. `tests/integration/fullstack`: 45 passed. `tests/integration/kind` on a
local 3-node cluster: 66 passed. Both integration runs were before the last fix below, which only touches `table_filters.py`.

Verified (live on test, images `2612230638-k8s-e2e`: `origin/test` plus this branch): `scripts/k8s_agent_live_test.py --allow-writes
--allow-cluster-scope` with claude-haiku-5-5, all 240 scenarios, none skipped: 239 passed, 1 failed. The failure was a bug of the agent:
"Only 2 pods of e2e-plain are running. List all pods ..." returned 2 pods, since "of e2e-plain" between the count and the verb hid that
the number describes the cluster. Fixed in `table_filters.py` (`_OF_THEM_ARE`) with unit tests on both sides. With the fix deployed (images
`2612231045-k8s-e2e`) 55 scenarios were run again (all that read health, tables, objects or counts, plus the agent card, one scale and
`late_pvc_terminating`): 55 passed, the fixed one with 41 of 41 pods. The other 185 were not run again on the second image.

An earlier, stopped run had one failure, `late_pvc_terminating` with an HTTP 500. The API had logged no such request, and the local
`kubectl proxy` had logged a reset connection at that moment; it passed in the full run and in the last one.

After that run: a redirect's `Location` is shown only when it is written as a URL, since a pod writes it, and Secret values are
masked in their percent-encoded forms too (`client._shown_location`, `scrub_forms`). Unit tests: the full suite on this branch, 6227
passed, 114 skipped. The full live run below is on images that have this change, and its `proxy_redirect` passed: a pod's redirect
comes back with its location and is not followed. A location that is not a URL, and the percent-encoded forms, have unit tests only.
Both integration suites were run again on 2026-12-24, on `3ab204b`, which has both fixes: `tests/integration/kind` 66 passed,
`tests/integration/fullstack` 45 passed.

Verified (live on test, the images Jenkins built from the `test` branch after the merge, API memory limit now 1Gi in test-fluxcd): the same
command, all 240 scenarios, none skipped: 238 passed, 2 failed, and both passed when run again right after. Neither failure reached the
agent:

- `late_autoscaler_changed_hpa`, HTTP 503: a push to `test` made Flux replace the API pod at that moment (the API has one replica
  and the Recreate strategy). The run started on `2612231303-test` and went on with `2612231348-test`, which differs only in the
  CVE agent.
- `node_label`, HTTP 500: the local `kubectl proxy` logged a reset connection to the API server, and the API logged no such request.

Hold pushes to `test` during a live run, about three and a half hours: each one replaces the pods.

Left on test: the fixtures in `ari-k8s-e2e` and the StorageClass `ari-k8s-e2e-expand`, with no drift from the manifests. No node is
cordoned or holds a test label or taint, and the writes switch is on.

Not verified: a websocket through an HTTP proxy, a cluster that speaks only the older websocket protocol (v4), and the API's memory in the
container with several of the largest results at once.
