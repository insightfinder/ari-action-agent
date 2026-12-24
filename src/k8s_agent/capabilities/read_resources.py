"""Reads anything the API server serves and returns it as it is, sanitized.

`query_resources` answers "list / which / how many" with a table of whitelisted columns for the kinds the
catalog knows. This capability is for everything a table is not: one object in full ("show me the checkout
Deployment's spec", "describe the ingress"), a kind the catalog has no view for (a custom resource, RBAC, a
Secret), a pod's log, a short watch, or a non-resource path (/version, /healthz, /metrics, /openapi/v3).

It also has the reads kubectl adds on top of the API: `describe` (the object, its events, its owner chain, a
pod's container states), `explain` (a kind's or field's schema), `wait` / `rollout-status` (a bounded wait for a
condition, a value, creation, deletion or a finished rollout), `diff` (what a change would do, from a server-side dry
run, only where that dry run is known to be one), `top` (CPU and memory from metrics.k8s.io), `rollout-history`,
and the agent's own access: `can-i`, `can-i-list`, `whoami` (never for another user: that is a proposed
SubjectAccessReview). A wait is bounded by what is left of this step's time as well as by its own limit.

A `features` read is the one that does not go through `kube_read`: "does this cluster support in-place pod resize",
"which features are enabled" are answered by `read.get_cluster_features` (tools/features.py), the API server's and the
kubelets' own feature-gate state (kubelets sampled), with the static table of gate stages by version as the
fallback. It is a GET of two metrics endpoints, reduced to the gate list; nothing else of them is kept. It is the
registered tool `get_cluster_features` (`ctx.tool`), listed on this capability in configs/k8s/capabilities.yaml: a
bounded read like the others, which the model and the plan cannot turn into anything more.

The model only says which reads the request asks for. Each one goes through `kube_read`, that is through the
client's sanitized verbs: a Secret's values are masked ("[MASKED len<16 hmac=...]"), credentials elsewhere
are scrubbed, and logs and other free text are fenced as untrusted. Every answer is whole: a list ends early or a log is
its first or last lines only when the request states how many to return (a number that says how many there are does not), or past what the worker can hold (`kube_read.MAX_RESULT_CHARS`) or
one result can carry (`tools/carry.py`), and then the answer says so. Nothing here needs an approval because nothing here can change the cluster or run anything in it; exec, attach and proxy are not
reads and are proposed through `propose_change`.
"""

import asyncio
import json
import re
import time

from common.capabilities_base import StepContext
from common.llm_json import extract

from ..stepkit import finish, options, refusal, request_only, request_text, scrubbed_errors
from ..tools import policy, table_filters
from ..tools.client import clean_value, safe_error
from ..tools.request_places import NOT_A_NAMESPACE, stated_namespaces
from .query_resources import _ALL_NAMESPACES
from ..tools.kube_read import MAX_RESULT_CHARS, fit, fit_together

_SENTINEL = "READS_JSON:"
MAX_READS = 20
# What a read takes only from the request: a number the model made up would cut the answer.
_STATED = ("limit", "tailLines", "headLines", "maxEvents")
# How a request states how far back a log goes; without one, a `sinceSeconds` is the model's own.
_SINCE_STATED = re.compile(r"(?i)\d\s*(?:s|m|h|d)\b|\b(?:seconds?|secs?|minutes?|mins?|hours?|hrs?|days?|weeks?|today|yesterday|since|recent(?:ly)?|just now)\b")
_KEYS = ("verb", "kind", "apiVersion", "namespace", "name", "subresource", "labelSelector", "fieldSelector", "limit", "container",
         "previous", "tailLines", "headLines", "sinceSeconds", "timestamps", "timeoutSeconds", "maxEvents", "resourceVersion", "path", "query", "gate",
         "for", "field", "operation", "sortBy", "containers", "revision", "resourceVerb", "group",
         # Kept so that a can-i about someone else is refused by kube_read, not answered for the agent itself.
         "as", "asGroups", "asUid", "user", "groups", "uid", "impersonate")
_SELF_REVIEWS = ("can-i", "auth-can-i", "can-i-list", "auth-can-i-list", "rules", "whoami", "auth-whoami")
# A step's time when the worker did not say, and what is kept back from it for the rest of the step.
_DEFAULT_STEP_SECONDS = 240
_STEP_MARGIN_SECONDS = 30
_SYSTEM = (
    "You read a request to look at something in a Kubernetes cluster and say which reads answer it. You never "
    "invent a name: use the names the request gives. You only read; a request to change something, or to run a "
    "command in a container, gets no reads."
)


async def _features(ctx: StepContext, request: dict, limit: int) -> dict:
    """The cluster's feature map (or one gate's), bounded: the list of every gate the API server reports goes first
    when the answer is too long."""
    gate = request.get("gate")
    if gate is not None and not isinstance(gate, str):
        return {"error": "gate is a feature gate name"}
    try:
        result = dict(await ctx.tool("get_cluster_features")(gate))
    except ValueError as exc:
        return {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 — one failed read must not lose the others
        return {"error": f"feature state could not be read: {safe_error(exc)}"}
    result.pop("summary", None)
    if len(json.dumps(result, default=str)) > limit:
        result.pop("api_server_gates", None)
    return fit(result, limit)


# What stands before the count of a top request, besides "top": "the 3 nodes using the most memory", "which 5 pods use ...".
_TOP_COUNT = rf"(?:{table_filters.ASKS_FOR}|\b(?:the|which|what)\s+|^)"


def _top_read(prompt: str, default_ns: str | None) -> dict:
    """The `top` read a top request asks for, from its words: nodes or pods, the namespace it names, the sort, how many."""
    text = table_filters.numbers_in_digits(prompt)
    nodes = policy.asks_top_nodes(prompt)
    stated = sorted(stated_namespaces(prompt))
    sort = "memory" if re.search(r"\b(?:memory|mem|ram)\b", text) else ("cpu" if re.search(r"\b(?:cpu|busiest|heaviest)\b", text) else None)
    read = {"verb": "top", "kind": "nodes" if nodes else "pods"}
    if not nodes:
        read["namespace"] = stated[0] if len(stated) == 1 else default_ns
        if re.search(r"\bcontainers?\b", text):
            read["containers"] = True
    top = re.search(r"\btop\s+(\d{1,6})\b(?!\s+(?:seconds?|minutes?|hours?|days?)\b)", text)
    count = int(top.group(1)) if top else (
        table_filters.stated_count(prompt, "nodes" if nodes else "pods", _TOP_COUNT) or (None if nodes else table_filters.stated_count(prompt, "containers", _TOP_COUNT))
    )
    if count:
        read["limit"] = count
        sort = sort or "cpu"  # the first N of an unsorted list are not the top N
    if sort:
        read["sortBy"] = sort
    return read


# The count each read takes: its field, and what the request counts (None: the kind the read lists).
_COUNTED = {
    "list": ("limit", None), "watch": ("maxEvents", "events"), "describe": ("maxEvents", "events"), "logs": ("tailLines", "lines"),
    "rollout-history": ("limit", "revisions"), "api-resources": ("limit", "kinds"),
}


def _counts(read: dict, field: str) -> str:
    """What a number field of a read counts, as a request names it."""
    if field in ("tailLines", "headLines") or _verb(read) == "raw":
        return "lines"
    counted = "events" if field == "maxEvents" else _COUNTED.get(_verb(read), (None, None))[1]
    return counted or str(read.get("kind") or "")


def _stated_only(read: dict, prompt: str) -> dict:
    """The read without the numbers the request does not state as how many to return."""
    if _verb(read) in _SELF_REVIEWS:
        return read
    return {k: v for k, v in read.items() if k not in _STATED or table_filters.limit_stated(v, prompt, _counts(read, k))}


def _with_stated_count(read: dict, prompt: str) -> dict:
    """The read with the count the request states for it, when the model left it out ("the yaml of 3 configmaps")."""
    field, counted = _COUNTED.get(_verb(read), (None, None))
    if field is None or any(read.get(f) is not None for f in _STATED):
        return read
    if field == "tailLines":
        first = table_filters.stated_count(prompt, "lines", r"\bfirst\s+")
        if first:
            return {**read, "headLines": first}
    count = table_filters.stated_count(prompt, counted or str(read.get("kind") or ""))
    return {**read, field: count} if count else read


_TOP_PLACE = re.compile(r"(?<![\w-])(?:in|within|from|of|for)\s+(?:the\s+)?([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?![\w-]|\.\w)")
# What stands there without being a place: "in terms of memory", "of the cluster", "for each node".
_NOT_A_PLACE = NOT_A_NAMESPACE | frozenset(
    "cluster namespace namespaces ns terms total order descending ascending use usage consumption cpu memory mem ram pod pods node nodes container "
    "containers workload workloads deployment statefulset daemonset now last past me us resource resources millicores cores mi gi mib gib".split()
)


async def _top_place(ctx: StepContext, read: dict) -> list[str]:
    """Narrows a `top` read of pods to the namespace the request names without saying "namespace" ("top pods in shop"),
    once the cluster has one of that name; says what is not one instead of dropping it."""
    if read["kind"] != "pods" or stated_namespaces(ctx.prompt):
        return []
    if _ALL_NAMESPACES.search(ctx.prompt):
        read["namespace"] = None  # the caller's default does not narrow it
        return []
    places = [p for p in dict.fromkeys(_TOP_PLACE.findall(ctx.prompt.lower())) if p not in _NOT_A_PLACE and not p.isdigit()][:3]
    found = await asyncio.gather(*(ctx.tool("kube_read")({"verb": "get", "kind": "Namespace", "name": p}) for p in places))
    known = [p for p, answer in zip(places, found) if not (isinstance(answer, dict) and answer.get("error"))]
    if len(known) == 1:
        read["namespace"] = known[0]
    scope = f"namespace {read['namespace']}" if read.get("namespace") else "every namespace"
    return [f"{p} could not be read as a namespace, so the usage is not narrowed to it: it covers {scope}" for p in places if p not in known]


_ROLLOUT_KINDS = frozenset({"deployment", "deployments", "deploy", "statefulset", "statefulsets", "sts", "daemonset", "daemonsets", "ds"})


def _verb(read: dict) -> str:
    return str(read.get("verb") or "").strip().lower().replace("_", "-").replace(" ", "-")


def _is_rollout_status(read: dict) -> bool:
    return _verb(read) == "rollout-status" or (_verb(read) == "wait" and str(read.get("for") or "").strip().lower() == "rollout")


def _rollout_status_read(wanted: list[dict], resolved: dict) -> dict | None:
    """A rollout-status read of the workload the model's own reads name (the first Deployment, StatefulSet or
    DaemonSet one of them names), else of the workload find_workload resolved; None when neither names one."""
    for read in wanted:
        kind = str(read.get("kind") or "").strip()
        if kind.lower().split(".")[0] in _ROLLOUT_KINDS and read.get("name"):
            return {"verb": "rollout-status", "kind": kind, "namespace": read.get("namespace"), "name": read["name"]}
    if resolved.get("name") and resolved.get("scope") in ("deployment", "workload"):
        kind = resolved.get("kind") or "Deployment"
        if kind.lower() in _ROLLOUT_KINDS:
            return {"verb": "rollout-status", "kind": kind, "namespace": resolved.get("namespace"), "name": resolved["name"]}
    return None


@scrubbed_errors
async def run(ctx: StepContext) -> dict:
    ctx = request_only(ctx)
    default_ns = ctx.params.get("namespace") or options(ctx).get("namespace")
    resolved = ((ctx.results.get("find_workload") or {}).get("resolution") or {}) if isinstance(ctx.results.get("find_workload"), dict) else {}
    known = ""
    if resolved.get("name"):
        where = f"{resolved['namespace']}/" if resolved.get("namespace") else ""
        known = f"The request was resolved to {resolved.get('kind') or 'Deployment'} {where}{resolved['name']}, which exists.\n"
    user_prompt = (
        f"{request_text(ctx)}{known}"
        f"Default namespace when the request names none: {default_ns or 'none'}\n\n"
        f"Which reads answer it (at most {MAX_READS})? End your response with a line reading exactly '{_SENTINEL}' "
        'followed by ONLY a JSON object: {"reads": [<read>, ...]}. A read is one of\n'
        '- {"verb": "get", "kind": "<kind, plural or short name>", "apiVersion": "<only when needed>", "namespace": "<null for a cluster-scoped kind>", "name": "<name>"}\n'
        '- {"verb": "list", "kind": ..., "namespace": "<null for all namespaces>", "labelSelector": "<optional>", "fieldSelector": "<optional>", "limit": <only a number the request states>}\n'
        '- {"verb": "logs", "namespace": ..., "name": "<pod>", "container": "<optional>", "previous": true|false, "tailLines": <the last lines, only a number the request states>, "headLines": <the first lines, only a number the request states>, "sinceSeconds": <only a time the request states>} (the whole log otherwise)\n'
        '- {"verb": "watch", "kind": ..., "namespace": ..., "name": "<optional>", "timeoutSeconds": <at most 60>, "maxEvents": <only a number the request states>} '
        '(what changes from now on; a named object starts with its current state)\n'
        '- {"verb": "raw", "path": "/version" | "/healthz" | "/readyz" | "/livez" | "/metrics[/...]" | "/openapi/v3[/...]" | "/api" | "/apis" | '
        '"/.well-known/openid-configuration" | "/openid/v1/jwks", "limit": <first lines of a text answer, only a number the request states>} (objects are read with get or list; control-plane logs, /debug and '
        'other paths are not read here: they are proposed as a change)\n'
        '- {"verb": "api-resources", "limit": <only a number the request states>} for the kinds the API server serves.\n'
        '- {"verb": "describe", "kind": ..., "namespace": ..., "name": ..., "maxEvents": <only a number of events the request states>} for an object with its events, owners and (a pod) container states.\n'
        '- {"verb": "explain", "kind": ..., "field": "<optional dotted path, as spec.template.spec.containers.resources>"} for a schema.\n'
        '- {"verb": "wait", "kind": ..., "namespace": ..., "name": "<or labelSelector>", "for": "condition=Ready" | "condition=Available=False" | '
        '"jsonpath={.status.phase}=Running" | "delete" | "create" | "rollout", "timeoutSeconds": <at most 300>} '
        '({"verb": "rollout-status", ...} waits for a rollout).\n'
        '- {"verb": "diff", "operation": {"verb": "create" | "update" | "patch" | "apply", "kind", "namespace", "name", "body", "patch_type": "merge" | "strategic" | "json" | "apply"}} '
        'for what a change would do (a dry run; nothing is changed).\n'
        '- {"verb": "top", "kind": "pods" | "nodes", "namespace": ..., "sortBy": "cpu" | "memory", "containers": true|false, "limit": <only a number the request states>} for CPU and memory use.\n'
        '- {"verb": "rollout-history", "kind": "Deployment" | "StatefulSet" | "DaemonSet", "namespace": ..., "name": ..., "revision": <optional>, "limit": <only a number of revisions the request states>}\n'
        '- {"verb": "can-i", "resourceVerb": "<get, create, delete, ...>", "kind": "<kind or *>", "namespace": ..., "name": "<optional>", '
        '"subresource": "<optional>"} or {"verb": "can-i", "resourceVerb": "get", "path": "/healthz"}: what the agent itself may do; '
        '{"verb": "can-i-list", "namespace": ...} lists it; {"verb": "whoami"} is the agent\'s identity.\n'
        '- {"verb": "features"} for which Kubernetes features this cluster supports (in-place pod resize, sidecars, user '
        'namespaces, ...), or {"verb": "features", "gate": "<FeatureGateName>"} for one feature gate, as the API server and the kubelets report them.\n'
        'Use {"reads": []} when the request asks for no read.'
    )
    raw = await ctx.tool("llm_complete")(ctx.config["llm"], _SYSTEM, user_prompt)
    try:
        parsed = extract(raw, _SENTINEL)
    except RuntimeError:
        parsed = {}
    gaps: list[str] = []
    wanted = parsed.get("reads") if isinstance(parsed, dict) else None
    wanted = [_stated_only(r, ctx.prompt) for r in wanted if isinstance(r, dict)] if isinstance(wanted, list) else []
    if policy.asks_top(ctx.prompt) and not any(str(r.get("verb") or "").strip().lower() == "top" for r in wanted):
        # kubectl's top is the metrics read, whatever the model chose instead (a list of the pods, for one).
        wanted = [_top_read(ctx.prompt, default_ns)]
        gaps += await _top_place(ctx, wanted[0])
    elif policy.asks_top(ctx.prompt) and len(wanted) == 1:
        # "top 5 pods by memory": the number and the order are in the request, whether or not the model passed them on.
        stated = _top_read(ctx.prompt, default_ns)
        wanted = [{**wanted[0], **{k: stated[k] for k in ("limit", "sortBy") if stated.get(k) and not wanted[0].get(k)}}]
    if len(wanted) == 1:
        wanted = [_with_stated_count(wanted[0], ctx.prompt)]
    if policy.asks_rollout_status(ctx.prompt) and not any(_is_rollout_status(r) for r in wanted):
        # kubectl's rollout status, whatever the model chose instead (a get or a describe of the Deployment).
        rollout = _rollout_status_read(wanted, resolved)
        if rollout:
            wanted = [rollout, *wanted]
    if not wanted:
        return refusal(
            "The request does not name something to read from the cluster. Nothing was read. Ask again naming the "
            "kind and, for one object, its name and namespace (for example 'show configmap app-config in namespace shop')."
        )
    if len(wanted) > MAX_READS:
        gaps.append(f"the request takes {len(wanted)} reads, more than one answer makes ({MAX_READS}): the last {len(wanted) - MAX_READS} were not made")
        wanted = wanted[:MAX_READS]
    reads = []
    started = time.monotonic()
    budget = (ctx.step_deadline_seconds or _DEFAULT_STEP_SECONDS) - _STEP_MARGIN_SECONDS
    limit = MAX_RESULT_CHARS // len(wanted)

    async def one(request: dict) -> tuple:
        verb = str(request.get("verb") or "").strip().lower().replace("_", "-").replace(" ", "-")
        if verb in _SELF_REVIEWS:
            # Every field the model wrote reaches kube_read, which refuses what a self review does not take (an
            # impersonation field under any spelling) instead of answering for the agent itself.
            request = {k: v for k, v in request.items() if isinstance(k, str) and v is not None}
        else:
            request = {k: request[k] for k in _KEYS if request.get(k) is not None}
            if verb == "list":
                # "the last 3 jobs" are the newest ones: the API lists objects by name.
                order = table_filters.time_order(ctx.prompt, str(request.get("kind") or ""), request["limit"]) if request.get("limit") is not None else None
                request = {**{k: v for k, v in request.items() if k != "sortBy"}, **({"sortBy": order} if order else {})}
            if not _SINCE_STATED.search(ctx.prompt):
                request.pop("sinceSeconds", None)
        if str(request.get("verb") or "").strip().lower().replace("_", "-") in ("wait", "rollout-status"):
            # A wait cannot outlast the step: what is left of it (less a margin for the rest) caps its own limit.
            left = max(1, int(budget - (time.monotonic() - started)))
            asked = request.get("timeoutSeconds")
            request["timeoutSeconds"] = min(asked, left) if isinstance(asked, int) and not isinstance(asked, bool) and asked > 0 else min(30, left)
        result = await _features(ctx, request, limit) if request.get("verb") == "features" else await ctx.tool("kube_read")(request, limit)
        return request, result

    # The reads are independent: they run at once (a wait among them is bounded by what is left of the step).
    answers = await asyncio.gather(*(one(r) for r in wanted))
    results, cut = fit_together([result for _, result in answers])
    if cut:
        gaps.append("the answer is larger than one result can carry: what is marked truncated is not whole. Ask for less at a time")
    for (request, _), result in zip(answers, results):
        shown = clean_value({k: v for k, v in request.items() if k != "operation"})
        if "operation" in request:
            # A diff's operation is echoed as a proposal displays it (a Secret's values as [SET ...]), never as written.
            op = request["operation"] if isinstance(request["operation"], dict) else {}
            shown["operation"] = result["operation"] if isinstance(result, dict) and isinstance(result.get("operation"), dict) else clean_value(
                {k: op.get(k) for k in ("verb", "apiVersion", "kind", "namespace", "name", "subresource") if isinstance(op.get(k), str)})
        if isinstance(result, dict) and result.get("error"):
            gaps.append(f"{shown.get('verb')} {shown.get('kind') or shown.get('path') or ''} {shown.get('name') or ''}".strip() + f": {result['error']}")
        reads.append({"request": shown, "result": result})
    return finish({"resources": {"reads": reads, "gaps": gaps}})
