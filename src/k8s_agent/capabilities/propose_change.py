"""Works out exactly what would change, checks it, dry-runs it, and stops.

Two paths (every Kubernetes operation is offered, and the caller decides
what is allowed):

- The typed actions come first. For a Deployment, StatefulSet, DaemonSet,
  CronJob, node or Flux object `find_workload` resolved, the model's only job is to say
  which change the request asks for among the typed actions offered for that
  kind (`spec.workload_kinds`), quoting the words it took each value from;
  when that is a typed action (`actions/REGISTRY`) and the request's own words
  ask for it (`spec.accepts`), everything below is decided in code.
- Where the generic path would be taken, the request-level typed actions
  come first (`actions/request_level.py`): when the request's own words ask
  for one ("delete namespace X", "create secret generic ...", "approve csr
  Y"), the model is asked once which one and to copy out its values, and
  code plans it; when they do not, or the model answers "other", nothing
  changes.
- A request for more than one change to a workload ("set the image to X and
  scale to 5") takes the generic path whole: a typed action makes one
  change, and the other would be lost.
- Everything else takes the generic path (`actions/kube_operations.py`): a
  change no typed action covers ("other"), a target no typed action is
  offered for (a namespace, the cluster), or a request that is about no
  workload at all ("exec 'df -h' in pod X", "add a ClusterRole from this
  manifest"). There the model writes the Kubernetes operations out and code
  checks, dry-runs and seals them.

Every typed proposal carries the guardrail metadata a generic one does
(`kubernetes_change`, `targets`, `verbs`, `risk_tier`, `reversible`,
`touches_agent_itself`, `touches_secrets`), so a caller's guardrail reads one
shape whatever the action.

A typed change that takes no value (a restart, a pod delete) is proposed
only when the request's own words ask for it; when they do not, it is
refused, not handed to the generic path (the model's choice alone never
proposes a change).
The one typed change not on a Deployment is growing a disk (`expand_pvc`): a PVC
`find_workload` resolved from a disk-resize request is planned by code alone
(the size is read from the request's words; no model call); what it grows
and which risks it lists are in `actions/expand_pvc.py`.
For a typed change everything else is code: whether the Deployment is managed
by KEDA/HPA, what the nodes can give a container, the capacity and
Cluster Autoscaler outlook, the pre-flight risks, the risk tier, the
ownership/drift notice and the persistence hint. The resulting
`pending_action` is built here from those checked values, never taken as
JSON from the model.

This capability cannot change the cluster: its tools list in
configs/k8s/capabilities.yaml has only reads, `dry_run_patch` and
`dry_run_operations`, which are always a server-side dry run (exec, attach
and proxy, which have none, are not run at all). The real write is reachable only from
`apply_approved_change`, and only after a person approves this proposal.
"""

import json
import re
import uuid
from datetime import datetime, timezone

from common.capabilities_base import StepContext
from common.llm_json import extract

from .. import actions
from ..actions import kube_operations, planned, request_level
from ..actions.base import API_VERSIONS, CLUSTER_SCOPED
from ..actions.node import covers
from ..actions.set_resources import init_container_meant
from ..stepkit import finish, name_list, options, refusal, request_only, request_text, resolved_target, scrubbed_errors
from ..tools import capacity, governance, operations, persistence, policy, quantities, sealing
from ..tools.client import api_status, safe_error
from ..tools.flux import FLUX_KINDS

_SENTINEL = "CHANGE_JSON:"
# How the API server words a denial by a ValidatingAdmissionPolicy or an admission webhook.
_ADMISSION_DENIAL = re.compile(r"ValidatingAdmissionPolicy|admission webhook .* denied the request", re.IGNORECASE)
_SYSTEM = (
    "You read a request to change something in a Kubernetes cluster and report exactly what it asks for. You never invent or round a number. For every number you report "
    "you also give the exact words of the request it came from (a verbatim quote). If the request does not ask "
    "for a concrete change, say so."
)
# What the model answers when the request asks for a change none of the typed actions is: the generic path.
_OTHER = "other"

# The changes to a workload that a request's own words can ask for, each with what reads them, and which of them each
# typed action makes or brings with it (an image change replaces the pods, so it is the restart asked for beside it).
# One of these asked for beside the action the model chose, and not among that action's, would be lost.
_ASKED = {
    "replicas": policy.asks_replicas,
    "resources": policy.asks_resources,
    "image": policy.asks_new_image,
    "restart": policy.asks_restart,
    "rollback": policy.asks_rollout_undo,
    "pod": policy.asks_delete_pod,
    "pause": policy.asks_rollout_pause,
    "resume": policy.asks_rollout_resume,
}
_COVERED = {
    "scale": {"replicas"},
    "set_autoscaler_bounds": {"replicas"},
    "set_resources": {"resources", "restart", "pod"},
    "resize_pod": {"resources", "restart", "pod"},
    "set_image": {"image", "restart", "rollback"},
    "set_startup_probe": {"restart"},
    "rollout_restart": {"restart", "pod"},
    "rollout_undo": {"rollback", "image", "restart"},
    "delete_pod": {"pod", "restart"},
    "rollout_pause": {"pause"},
    "rollout_resume": {"resume", "restart"},
    "set_env": {"restart"},
    "set_service_account": {"restart"},
    "autoscale": {"replicas"},
}
# The actions that change one of the template's containers. They reach no init container and no native sidecar.
_ONE_CONTAINER = ("set_image", "set_resources", "resize_pod", "set_startup_probe")


def _without_data(prompt: str, change: dict) -> str:
    """The request without the variables, labels and annotations the change sets, which are data whatever they say
    ("REPLICAS=3", a note that reads "set image to 1.4")."""
    for item in (i for field in ("env", "labels", "annotations") for i in change.get(field) or [] if isinstance(i, dict)):
        key, value = item.get("name") or item.get("key"), item.get("value")
        if not isinstance(key, str) or not key:
            continue
        said = re.escape(key)
        if value not in (None, ""):
            said += rf"[`'\"]?(?:\s*[=:]\s*|\s+(?:(?:to|as|with|value|is)\s+)*)[`'\"]?{re.escape(str(value))}[`'\"]?"
        prompt = re.sub(rf"(?<![\w./-]){said}(?![\w/-])", " ", prompt)
    return prompt


def _left_out(action: str | None, prompt: str, change: dict | None = None) -> list[str]:
    """The changes to the workload the request asks for that `action` (None: no typed action) does not make."""
    prompt = _without_data(prompt, change or {})
    covered = _COVERED.get(action, set())
    return [name for name, asks in _ASKED.items() if name not in covered and asks(prompt)]


def _container_summary(workload: dict) -> list[dict]:
    return [{"name": c["name"], "resources": c["resources"]} for c in (workload.get("template") or {}).get("containers") or []]


def _probe_summary(workload: dict) -> dict:
    """Which probes each container has, with their timing (never their checks)."""
    return {
        c["name"]: {
            kind: {k: v for k, v in probe.items() if k != "check_digest"}
            for kind in ("startup", "liveness", "readiness")
            if (probe := c.get(f"{kind}_probe"))
        }
        for c in (workload.get("template") or {}).get("containers") or []
    }


def _images(workload: dict) -> list[str | None]:
    return [c.get("image") for c in (workload.get("template") or {}).get("containers") or []]


def _ref(workload: dict) -> str:
    kind = workload.get("kind") or "Deployment"
    return f"{kind} {workload['namespace']}/{workload['name']}" if workload.get("namespace") else f"{kind} {workload['name']}"


def _offered(kind: str) -> list:
    return [spec for spec in actions.REGISTRY.values() if kind in spec.workload_kinds]


# The fields every typed extraction asks for; an action's `extract_fields` adds only the ones not here.
_BASE_FIELDS = (
    '"action": "replicas": "replicas_quote": "min": "min_quote": "max": "max_quote": "container": "pod": "resources": '
    '"startup_time_quote": "failure_threshold": "failure_threshold_quote": "period_seconds": "period_seconds_quote": '
    '"image": "tag": "revision": "revision_quote": "reasoning":'
)


async def _extract(ctx: StepContext, workload: dict, autoscaler: dict | None) -> dict:
    offered = _offered(workload.get("kind") or "Deployment")
    context = {
        "workload": _ref(workload),
        "current_replicas": workload.get("replicas"),
        "containers": [{**c, "image": i} for c, i in zip(_container_summary(workload), _images(workload))],
        "probes": _probe_summary(workload),
        **({"paused": bool(workload.get("paused"))} if "paused" in workload else {}),
        **({"suspend": bool(workload.get("suspend"))} if "suspend" in workload else {}),
        **({"unschedulable": bool(workload.get("unschedulable"))} if "unschedulable" in workload else {}),
        "autoscaler": (
            {"kind": autoscaler.get("kind"), "name": autoscaler.get("name"), "min": autoscaler.get("min"), "max": autoscaler.get("max")}
            if autoscaler
            else None
        ),
    }
    user_prompt = (
        f"{request_text(ctx)}Current state:\n{context}\n\n"
        "Which change does the request ask for?\n"
        + "".join(f"- {spec.name}: {spec.prompt_line}\n" for spec in offered)
        + f"- {_OTHER}: a concrete change that none of the above is, to this workload or to anything else in the "
        "cluster (another field or kind of object, creating or deleting something, running a command in a pod, ...), "
        "or more than one of the changes above at once.\n"
        + "- none: no concrete change is requested.\n"
        f"End your response with a line reading exactly '{_SENTINEL}' followed by ONLY a JSON object:\n"
        '{"action": ' + " | ".join(f'"{n}"' for n in (*(spec.name for spec in offered), _OTHER, "none")) + ', '
        '"replicas": <int or null>, "replicas_quote": "<verbatim words or null>", '
        '"min": <int or null>, "min_quote": "<verbatim or null>", "max": <int or null>, "max_quote": "<verbatim or null>", '
        '"container": "<container name or null>", "pod": "<pod name exactly as written in the request, or null>", '
        '"resources": {"requests": {"cpu": {"value": "<quantity>", "quote": "<verbatim>"}, "memory": {...}}, '
        '"limits": {"cpu": {...}, "memory": {...}}}, '
        '"startup_time_quote": "<verbatim words stating how long the container may take to start, or null>", '
        '"failure_threshold": <int or null>, "failure_threshold_quote": "<verbatim or null>", '
        '"period_seconds": <int or null>, "period_seconds_quote": "<verbatim or null>", '
        '"image": "<full image reference exactly as written in the request, or null>", "tag": "<tag or version as written, or null>", '
        '"revision": <int or null>, "revision_quote": "<verbatim or null>", '
        + planned.extraction_fields([spec.extract_fields for spec in offered if spec.extract_fields], _BASE_FIELDS)
        + '"reasoning": "<one line>"}\n'
        "A change from the value now (\"add 2 replicas\", \"up by 2\", \"increase the memory limit by 512Mi\", \"double the memory limit\", \"back 2 "
        "revisions\") is a concrete change: report the amount as the request writes it, or the value it comes to, and quote the words that state it "
        "whole, with the word that makes it a change from the value now (\"add 2 replicas\", \"by 512Mi\", \"double the memory limit\").\n"
        "Omit resource fields the request does not name. Quantities use Kubernetes units (e.g. 500m, 2, 4Gi, 512Mi)."
    )
    raw = await ctx.tool("llm_complete")(ctx.config["llm"], _SYSTEM, user_prompt)
    try:
        return extract(raw, _SENTINEL)
    except RuntimeError:
        return {"action": "none", "reasoning": "the request could not be read as a concrete change"}


def _per_pod_requests(template: dict, override: dict | None = None) -> dict:
    total = {"cpu": 0, "memory": 0}
    for container in [*template["containers"], *(template.get("sidecars") or [])]:
        requests = capacity.effective_requests(container["resources"])
        if override and container["name"] == override.get("container"):
            requests.update(override.get("requests") or {})
        for resource in total:
            if requests.get(resource):
                total[resource] += quantities.to_units(resource, requests[resource])
    return total


def _startup_estimate(dep: dict) -> int | None:
    worst = 0
    for container in dep["template"]["containers"]:
        startup = container.get("startup_probe")
        readiness = container.get("readiness_probe")
        seconds = 0
        if startup:
            seconds += startup["initial_delay_seconds"] + startup["period_seconds"] * startup["failure_threshold"]
        if readiness:
            seconds += readiness["initial_delay_seconds"] + readiness["period_seconds"]
        worst = max(worst, seconds)
    return worst or None


_SCALE_DOWN_PDB = (
    "It does not block this scale-down, which removes pods through the ReplicaSet rather than by eviction; with "
    "fewer replicas it leaves less room for voluntary disruptions such as node drains."
)


def _pdb_risks(pdbs: list[dict], pod_labels: dict, message: str) -> list[dict]:
    risks = []
    for pdb in pdbs:
        if covers(pdb, pod_labels):
            risks.append(
                {
                    "level": "info",
                    "message": (
                        f"PodDisruptionBudget {pdb['name']} covers these pods (minAvailable={pdb.get('min_available')}, "
                        f"maxUnavailable={pdb.get('max_unavailable')}). {message}"
                    ),
                }
            )
    return risks


def _template_pod_labels(workload: dict) -> dict:
    # The pods carry the template's labels (a superset of the selector's); a PDB can key on either.
    return {**(workload["template"].get("labels") or {}), **(workload.get("selector") or {})}


# ------------------------------------------------------------------ run


async def _propose_pvc(ctx: StepContext, target: dict) -> dict:
    """A disk size change for the PVC `find_workload` resolved: decided in code (the size is read from the
    request's own words), never by the model."""
    spec = actions.REGISTRY["expand_pvc"]
    namespace, name = target["namespace"], target["name"]
    if not policy.asks_disk_size_change(ctx.prompt, [name, namespace]):
        return refusal(spec.not_asked.format(kind="PersistentVolumeClaim", name=name, namespace=namespace), asked_for=spec.name)
    try:
        state = await spec.load_state(ctx, {"kind": "PersistentVolumeClaim", "namespace": namespace, "name": name})
    except Exception as exc:  # noqa: BLE001 — a chart older than this action's RBAC: say which rule is missing
        if not spec.rbac_rule or (api_status(exc) != 403 and "HTTP 403" not in str(exc)):
            raise
        return refusal(_rbac_refusal(spec, exc))
    planned, refused = spec.plan(ctx, state, {}, {})
    if refused:
        return refused
    action, facts = planned
    risks = list(facts.get("risks") or [])
    tier = spec.base_tier(facts)
    for risk in risks:
        if risk.get("level") in ("medium", "high", "critical"):
            tier = policy.raise_tier(tier, risk["level"])
    return await _proposal(ctx, spec, state, action, facts, tier, risks, None, None)


def _rbac_refusal(spec, exc: Exception) -> str:
    return (
        f"The agent is not allowed to make this change in this cluster yet: its ServiceAccount lacks "
        f"{spec.rbac_rule}. Nothing was proposed. API answer: {exc if isinstance(exc, RuntimeError) else safe_error(exc)}"
    )


async def _resolved_state(ctx: StepContext, kind: str, namespace: str | None, name: str) -> tuple[dict | None, dict | None]:
    """`(view, autoscaler)` of the object `find_workload` resolved, as the extraction prompt and the plans read it."""
    if kind == "Deployment":
        return await ctx.tool("get_deployment")(namespace, name), await ctx.tool("find_autoscaler")(namespace, name)
    if kind == "Node":
        node = await ctx.tool("get_node_state")(name)
        return ({**node, "kind": "Node", "namespace": None} if node else None), None
    if kind in FLUX_KINDS:
        return await ctx.tool("get_flux_object")(kind, namespace, name), None
    view = await ctx.tool("get_workload")(kind, namespace, name)
    autoscaler = await ctx.tool("find_workload_autoscaler")(namespace, name, kind) if kind == "StatefulSet" else None
    return view, autoscaler


async def _generic_or_request_level(ctx: StepContext, target: dict, candidates: list, exclude: list = ()) -> dict:
    """A request no workload-level typed action takes: a request-level typed action when the request's own words ask
    for one and the model names it (`actions/request_level.py`, which states the contract), else the generic path.
    `exclude`: specs the model already declined for this request."""
    planned = await request_level.propose(ctx, target, [s for s in request_level.offered(ctx.prompt) if s not in exclude])
    return planned if planned is not None else await kube_operations.propose(ctx, target, candidates)


async def _in_place_generic(ctx: StepContext, target: dict) -> dict:
    """An in-place change of a pod no typed action resizes (a StatefulSet's or DaemonSet's): written out as operations,
    and refused when those change the workload's template instead, which would replace the pods."""
    kind, name = target["kind"], target["name"]
    result = await _generic_or_request_level(ctx, target, [], exclude=_offered(kind))
    made = (result.get("pending_action") or {}).get("categories") or []
    if not any(f"{verb}:{k}" in made for verb in ("patch", "update", "replace", "apply") for k in governance.WORKLOAD_KINDS):
        return result
    return refusal(
        f"The request asks for a running pod of {kind} {target['namespace']}/{name} to be changed in place, and the change written for it "
        f"would set the {kind}'s pod template, which replaces its pods. Nothing was proposed. Name the pod to resize in place, or ask for "
        f"the {kind}'s CPU/memory to be changed (that replaces its pods one after another)."
    )


async def propose_pod_delete(ctx: StepContext, namespace: str, name: str) -> dict:
    """`delete_pod` for a pod a request-level delete names, when a Deployment, StatefulSet or DaemonSet owns it: the
    pod is planned as that action plans it, its controller's replacement verified."""
    spec = actions.REGISTRY["delete_pod"]
    state = await spec.load_state(ctx, {"kind": "Pod", "namespace": namespace, "name": name})
    planned, refused = spec.plan(ctx, state, {}, {})
    if refused:
        return refused
    action, facts = planned
    risks = list(facts.get("risks") or [])
    risks.extend(_pdb_risks(await ctx.tool("list_pdbs")(namespace), facts.get("pod_labels") or {}, facts["pdb_message"]))
    tier = spec.base_tier(facts)
    for risk in risks:
        if risk.get("level") in ("medium", "high", "critical"):
            tier = policy.raise_tier(tier, risk["level"])
    return await _proposal(ctx, spec, state, action, facts, tier, risks, None, None)


def _reaches(proposal: dict, workloads: list[dict]) -> bool:
    """Whether the proposal acts on one of the `workloads`, or on a pod of one."""
    for t in [*(proposal.get("targets") or []), proposal.get("target") or {}]:
        for w in workloads:
            if t.get("namespace") != w["namespace"]:
                continue
            name = str(t.get("name") or "")
            if (t.get("kind") == w["kind"] and name == w["name"]) or (t.get("kind") == "Pod" and name.startswith(f"{w['name']}-")):
                return True
    return False


async def _propose_beside(ctx: StepContext, found: dict) -> dict:
    """A change whose words name a workload the cluster has only in another namespace or as another kind (`found`:
    `reason`, `namespace`, `workloads`). It may still be about something else there (a Service of that name, a Deployment
    to create), so it is written out; what cannot be, or would change the workload found, is refused with where that is."""
    target = {"scope": "namespace" if found.get("namespace") else None, "namespace": found.get("namespace"), "name": None, "kind": "Deployment"}
    result = await _generic_or_request_level(ctx, target, [])
    proposal = result.get("pending_action")
    if proposal and not _reaches(proposal, found["workloads"]):
        return result
    why = "" if proposal else (result.get("refusal") or {}).get("reason") or ""
    if not why or why == kube_operations.NOTHING_ASKED:
        why = "Nothing was proposed. Ask again with the kind, namespace and name of the object as it is in the cluster."
    labels = [f"{w['namespace']}/{w['name']}" + ("" if w["kind"] == "Deployment" else f" ({w['kind']})") for w in found["workloads"]]
    return refusal(f"{found['reason']} {why}", candidates=labels)


def _unclear_target(ctx: StepContext, target: dict) -> dict | None:
    """The refusal of a change whose workload the model picked when the request does not single it out: the words the
    model quoted from the request must fit that workload alone ("the web deployment" fits e2e-web and
    e2e-web-gateway). A workload named verbatim in the request never gets here."""
    found = ctx.results.get("find_workload") or {}
    if target.get("scope") not in ("deployment", "workload") or not target.get("name") or found.get("named_by") != "model":
        return None
    if found.get("unique_in_request"):
        return None
    chosen = f"{target['namespace']}/{target['name']}" + ("" if (target.get("kind") or "Deployment") == "Deployment" else f" ({target['kind']})")
    candidates = list(dict.fromkeys([*(found.get("quote_fits") or []), *(found.get("candidates") or []), chosen]))
    return refusal(
        "Which workload to change is not clear: the request does not name it as it is called in the cluster; "
        f"candidates: {name_list(candidates)}. Nothing was proposed.",
        candidates=candidates,
    )


@scrubbed_errors
async def run(ctx: StepContext) -> dict:
    ctx = request_only(ctx)
    target = resolved_target(ctx)
    found = ctx.results.get("find_workload") or {}
    if found.get("named_by") == "model" and found.get("namespace_named") and target.get("namespace"):
        # The workload the model picked only shares its name with the namespace the request names: the change is
        # about that namespace, so the operations are written out (generic path).
        target = {"scope": "namespace", "namespace": target["namespace"], "name": None, "kind": "Deployment"}
    kind = target.get("kind") or "Deployment"
    beside = found.get("not_there") or found.get("other_kind") or found.get("unclear_namespace")
    if beside:
        return await _propose_beside(ctx, beside)
    unclear = _unclear_target(ctx, target)
    if unclear is not None:
        return unclear
    if target.get("scope") == "pvc" and target.get("name") and target.get("namespace"):
        return await _propose_pvc(ctx, target)
    resolved = bool(target.get("name")) and (bool(target.get("namespace")) or kind in CLUSTER_SCOPED)
    if target.get("scope") not in ("deployment", "workload", "node", "flux") or not resolved or not _offered(kind):
        # A namespace, the cluster, no workload at all, or a kind no typed action is offered for: the operations are
        # written out and checked one by one. With nothing resolved and several workloads that could be meant, the
        # generic path refuses with those candidates unless the request turns out to be about something else.
        candidates = [] if target.get("name") else (ctx.results.get("find_workload") or {}).get("candidates") or []
        return await _generic_or_request_level(ctx, target, candidates)

    opts = options(ctx)
    threshold = policy.high_replica_threshold(opts)
    namespace, name = target.get("namespace"), target["name"]
    workload, autoscaler = await _resolved_state(ctx, kind, namespace, name)
    if workload is None:
        return refusal(f"{kind} {name} no longer exists; nothing was proposed.")
    change = await _extract(ctx, workload, autoscaler)
    spec = actions.REGISTRY.get(change.get("action"))
    if spec is not None and kind not in spec.workload_kinds:
        spec = None
    if spec is None and change.get("action") not in (None, "", "none"):
        # A change the request asks for that no typed action is ("other", or a name the model made up for it). The
        # request-level actions the model was just offered for this kind are not offered again.
        if kind in governance.WORKLOAD_KINDS and _left_out(None, ctx.prompt):
            # One of several changes may be a request-level action's, which would make that one alone.
            return await kube_operations.propose(ctx, target, [])
        return await _generic_or_request_level(ctx, target, [], exclude=_offered(kind))
    if spec is not None and spec.name == "set_resources" and policy.asks_in_place(ctx.prompt) and kind in actions.REGISTRY["resize_pod"].workload_kinds:
        # Found in ARI chat (2026-11-27): "resize pod X ... in place: cpu limit 100m" extracted as set_resources
        # rolled every pod. A request that asks for an in-place change is never a template change.
        spec = actions.REGISTRY["resize_pod"]
    elif spec is not None and spec.name == "set_resources" and policy.asks_in_place(ctx.prompt):
        return await _in_place_generic(ctx, target)
    if spec is not None and not spec.accepts(ctx.prompt):
        if not spec.fallback and spec.planned_for(kind):
            # A change that states its values, checked against the request's words whoever plans it: the model may have
            # named the wrong action for a request the generic path can write out.
            return await _generic_or_request_level(ctx, target, [], exclude=_offered(kind))
        if not spec.fallback:
            # The model's choice alone never proposes a change the request's own words do not ask for.
            return refusal(spec.not_asked.format(kind=kind, name=name, namespace=namespace or ""), asked_for=spec.name)
        spec = actions.REGISTRY[spec.fallback]
    if spec is not None and spec.beyond is not None and spec.beyond.search(ctx.prompt):
        # The request states fields this action does not set: written out as operations, every value as stated.
        return await _generic_or_request_level(ctx, target, [], exclude=_offered(kind))
    if spec is not None and kind in governance.WORKLOAD_KINDS and _left_out(spec.name, ctx.prompt, change):
        # The request asks for another change too ("set the image to X and scale to 5"): all of it is written out as
        # operations of one proposal, so none is dropped unsaid.
        return await kube_operations.propose(ctx, target, [])
    if spec is not None and spec.name in _ONE_CONTAINER and init_container_meant(ctx.prompt, change, workload.get("template")):
        if spec.name == "resize_pod":
            return await _in_place_generic(ctx, target)
        return await _generic_or_request_level(ctx, target, [], exclude=_offered(kind))
    if spec is None:
        # Nothing is proposed without a value the requester chose; hand back what is configured now
        # so a caller (an engineer, or the on-call coordinator) can ask again with one.
        if kind != "Deployment":
            return refusal(
                f"The request does not ask for a concrete change this agent can make to {_ref(workload)}. Nothing was "
                "proposed. Ask again with the exact change, naming the object and the value.",
                current={"kind": kind, "replicas": workload.get("replicas"), "containers": _container_summary(workload)},
            )
        return refusal(
            "The request does not ask for a concrete change this agent can make to "
            f"{kind} {namespace}/{name}"
            # The model's own reasoning is not passed on: it is free text this agent did not write.
            + ". Nothing was proposed. Ask again with the exact change, for example 'set the memory limit "
            f"of container {_container_summary(workload)[0]['name'] if workload['template']['containers'] else '<container>'} "
            f"in deployment {name} (namespace {namespace}) to <value>' or 'restart deployment {name} in namespace "
            f"{namespace}'.",
            current={"kind": kind, "replicas": workload.get("replicas"), "containers": _container_summary(workload)},
        )

    if spec.planned_for(kind):
        # Planned as exact operations (`actions/planned.py`): the resolved object is the target.
        planned_result = await spec.propose_request(ctx, {"kind": kind, "namespace": namespace, "name": name}, {"action": spec.name, "params": change})
        if planned_result is not None:
            return planned_result
        # The action has no field for something the request states: the generic path writes all of it out.
        return await _generic_or_request_level(ctx, target, [], exclude=_offered(kind))
    target_obj, refused = await spec.resolve_target(ctx, workload, change)
    if refused:
        return refused
    state = await spec.load_state(ctx, target_obj)
    nodes = pods = None
    if spec.needs_capacity:
        nodes = await ctx.tool("list_nodes")()
        pods = await ctx.tool("list_pods")(None, None, True)
    env = {"threshold": threshold, "headroom": policy.headroom_ratio(opts), "nodes": nodes, "pods": pods}
    planned, refused = spec.plan(ctx, state, change, env)
    if refused:
        return refused
    action, facts = planned

    risks: list[dict] = []
    tier = spec.base_tier(facts)
    if facts.get("high_replicas"):
        tier = "critical"
        facts["action_name"] = f"[HIGH REPLICA COUNT > {threshold}] {facts['action_name']}"
        risks.append(
            {
                "level": "critical",
                "message": f"The target replica count exceeds {threshold}. Check the number carefully before approving — this is the only confirmation.",
            }
        )
    for risk in facts.get("risks") or []:
        risks.append(risk)
        if risk.get("level") in ("medium", "high", "critical"):
            tier = policy.raise_tier(tier, risk["level"])
    if facts.get("rolls_pods"):
        risks.append({"level": "medium", "message": facts.get("roll_message") or "Every pod of this workload is replaced."})
        claims = [c for c in workload["template"]["pvc_claims"] if c] if kind == "Deployment" else []
        if claims and workload["strategy"]["type"] == "RollingUpdate":
            pvcs = await ctx.tool("get_pvcs")(namespace, claims)
            rwo = [p["name"] for p in pvcs if "ReadWriteOnce" in (p.get("access_modes") or []) or "ReadWriteOncePod" in (p.get("access_modes") or [])]
            if rwo:
                tier = policy.raise_tier(tier, "high")
                risks.append(
                    {
                        "level": "high",
                        "message": (
                            f"Pods mount ReadWriteOnce volume(s) {', '.join(rwo)}: a new pod may wait for the old pod to "
                            "release the volume, so the rolling update can stall instead of overlapping."
                        ),
                    }
                )
    if facts.get("scale_down") and workload.get("template"):
        risks.extend(_pdb_risks(await ctx.tool("list_pdbs")(namespace), _template_pod_labels(workload), _SCALE_DOWN_PDB))
    if facts.get("pdb_message"):
        risks.extend(_pdb_risks(await ctx.tool("list_pdbs")(namespace), facts.get("pod_labels") or {}, facts["pdb_message"]))

    outlook = None
    if facts.get("new_pods", 0) > 0 and workload.get("template"):
        nodes = nodes if nodes is not None else await ctx.tool("list_nodes")()
        pods = pods if pods is not None else await ctx.tool("list_pods")(None, None, True)
        per_pod = _per_pod_requests(workload["template"], facts.get("per_pod_override"))
        outlook = capacity.estimate_fit(nodes, pods, workload["template"], per_pod, facts["new_pods"])
        if outlook["unplaced"]:
            ca = await ctx.tool("get_ca_status")()
            ca_notes = capacity.ca_risks(ca, outlook["nodes_needed"], outlook["exceeds_every_node"])
            outlook["node_groups"] = capacity.node_group_summary(ca)
            tier = policy.raise_tier(tier, "medium")
            if not outlook["exceeds_every_node"]:
                risks.append(
                    {
                        "level": "medium",
                        "message": (
                            f"Estimate: {outlook['unplaced']} of {outlook['new_pods']} new pod(s) do not fit on current "
                            "nodes; they stay Pending until Cluster Autoscaler adds node(s)."
                        ),
                    }
                )
            risks.extend(ca_notes)
            if any(r["level"] == "high" for r in ca_notes):
                tier = policy.raise_tier(tier, "high")

    # Nothing restarts for an in-place resize without RestartContainer.
    startup = None if ("restart" in facts and not facts["restart"]) or not workload.get("template") else _startup_estimate(workload)
    return await _proposal(ctx, spec, state, action, facts, tier, risks, outlook, startup)


async def _proposal(ctx: StepContext, spec, state: dict, action: dict, facts: dict, tier: str, risks: list[dict], outlook, startup) -> dict:
    """The checked change's ownership notice, persistence hint and dry run, and the `pending_action` built from them."""
    changed = facts["changed_object"]
    chain = await ctx.tool("get_flux_chain")(changed["labels"], changed["annotations"])
    ownership = chain.get("ownership") or {}
    drift = spec.lifetime_notice(ownership, chain)
    level = spec.lifetime_risk(ownership)
    if level:
        if level != "info":
            # An info notice is listed with the risks but does not rate the change.
            tier = policy.raise_tier(tier, level)
        risks.append({"level": level, "message": drift})
    hint = persistence.build_hint(chain, facts["rendered_changes"], nothing_to_persist=facts.get("nothing_to_persist"))

    try:
        dry_run = await ctx.tool("dry_run_patch")(action)
    except RuntimeError as exc:
        # The cluster's own admission control (a ValidatingAdmissionPolicy or an admission webhook the cluster's
        # owners installed) said no: its answer is the reason, and nothing is proposed.
        if _ADMISSION_DENIAL.search(str(exc)):
            return refusal(f"The cluster's admission control denies this change, so nothing was proposed. Dry-run answer: {exc}")
        # A new image can reach a cluster before the chart that grants its RBAC does.
        if spec.rbac_rule and "HTTP 403" in str(exc):
            return refusal(_rbac_refusal(spec, exc))
        if "HTTP 403" in str(exc):
            return refusal(f"The agent's ServiceAccount is not allowed to do this in this cluster, so nothing was proposed. API answer: {exc}")
        raise

    # The guardrail metadata a generic proposal carries, from the checked plan: what the caller decides on.
    target = spec.target(action)
    verbs = list(facts.get("verbs") or spec.verbs)
    targets = facts.get("targets") or [_target_ref(target)]
    identity = operations.self_identity()
    touches_self = bool(facts.get("touches_agent_itself")) or any(_touches_self(t, verbs[0], identity) for t in [_target_ref(target), *targets])
    if touches_self:
        # `critical`, as for a generic operation, when the agent knows its own objects' names (K8S_AGENT_SELF_NAMES)
        # or evicts its own pod. Without the names everything in its namespace counts, and that namespace is often
        # shared with the services it looks after: the flag is set and the risk is `high`, not every change critical.
        level = "critical" if identity.get("names") or facts.get("touches_agent_itself") else "high"
        tier = policy.raise_tier(tier, level)
        risks.append(
            {
                "level": level,
                "message": "This change lands on the agent itself (its own namespace and objects): a mistake can stop the agent that would undo it."
                + ("" if level == "critical" else " The agent's own object names are not configured, so everything in its namespace counts as its own."),
            }
        )
    failed = (dry_run or {}).get("failed") if isinstance(dry_run, dict) else None
    if failed:
        tier = policy.raise_tier(tier, "high")
        risks.append({"level": "high", "message": "The dry run could not do all of it, so the change will end incomplete: " + name_list((f"{f.get('pod')}: {f.get('error')}" for f in failed), separator="; ")})

    pending_action = {
        "id": str(uuid.uuid4()),
        **action,
        # Beside `namespace`/`deployment`: the object the change is about, for actions whose target is not a
        # Deployment. See docs/K8S_AGENT_INTERFACE.md.
        "target": target,
        "kubernetes_change": True,
        "targets": targets,
        "verbs": verbs,
        "categories": spec.categories(action, facts),
        "operations_display": spec.display(action, facts),
        "reversible": bool(facts.get("reversible", spec.reversible)),
        "touches_agent_itself": touches_self,
        "touches_secrets": bool(facts.get("touches_secrets")),
        "action_name": facts["action_name"],
        "before": facts["before"],
        "after": facts["after"],
        "requested": facts.get("requested"),
        "clamped": facts.get("clamped") or [],
        "node_cap": facts.get("cap"),
        "risk_tier": tier,
        "risks": risks,
        "notes": facts.get("notes") or [],
        "capacity_outlook": outlook,
        "dry_run": dry_run,
        "ownership": chain.get("ownership"),
        "drift_notice": drift,
        "persistence": hint,
        "estimated_seconds_per_pod_to_ready": startup,
        "snapshot": spec.snapshot(state),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    exact = exact_plan(pending_action, action)
    # Every value this change executes is shown to the approver. One that redaction alters on the way (text that
    # reads as a credential) would be approved unseen, so the change is not proposed.
    altered = _altered(exact["action"], finish(exact["action"]))
    if altered:
        return refusal(
            f"This change holds a value that cannot be shown to the approver as it is ({', '.join(altered[:5])} reads as a "
            "credential and is redacted wherever it is shown), so nothing was proposed. Ask again without secret material "
            "in the value."
        )
    if sealing.available():
        try:
            pending_action["sealed_action"], pending_action["action_digest"] = sealing.seal(exact, pending_action["id"])
        except ValueError as exc:
            return refusal(f"The change is too large for one proposal ({exc}). Nothing was proposed.")
    elif _altered(exact, finish(exact)):
        # Without a sealing key the proposal itself carries what is compared when it is applied, through redaction.
        return refusal(
            "This change cannot be proposed here: redaction would alter a value its approval is later checked against ("
            f"{', '.join(_altered(exact, finish(exact))[:5])}), and this worker has no sealing key ({sealing.KEY_ENV}, at "
            f"least {sealing.MIN_KEY_CHARS} characters, from a Secret) to carry the exact plan past it. Nothing was proposed."
        )
    return finish({"pending_action": pending_action, "requires_approval": True})


def exact_plan(pending_action: dict, action: dict) -> dict:
    """What of a typed proposal is executed or compared when it is applied: the planned action's own values, the
    snapshot the approval is checked against, the target and the time it was made. Sealed under the proposal's id,
    so `apply_approved_change` runs this and not the copy that was shown and travelled through redaction."""
    return json.loads(json.dumps({
        "id": pending_action["id"], "action": action, "snapshot": pending_action["snapshot"],
        "target": pending_action["target"], "created_at": pending_action["created_at"],
    }, default=str))


def _altered(exact, shown, path: str = "") -> list[str]:
    """The paths at which `shown` (after redaction) no longer says what `exact` does."""
    if isinstance(exact, dict) and isinstance(shown, dict):
        return [p for key, item in exact.items() for p in _altered(item, shown.get(key), f"{path}.{key}" if path else str(key))]
    if isinstance(exact, (list, tuple)) and isinstance(shown, (list, tuple)) and len(exact) == len(shown):
        return [p for i, (a, b) in enumerate(zip(exact, shown)) for p in _altered(a, b, f"{path}[{i}]")]
    return [] if exact == shown else [path or "the value"]


def _target_ref(target: dict) -> dict:
    return {"apiVersion": API_VERSIONS.get(target.get("kind"), "v1"), "kind": target.get("kind"), "namespace": target.get("namespace"), "name": target.get("name")}


def _touches_self(target: dict, verb: str, identity: dict) -> bool:
    """Whether the object lands on the agent itself, by the rule the generic operations use (`operations.touches_self`:
    its namespace, or an object carrying one of its names)."""
    op = {"verb": verb, "kind": target.get("kind"), "namespace": target.get("namespace"), "name": target.get("name"),
          "resource": {"namespaced": target.get("namespace") is not None}}
    return operations.touches_self(op, identity)

