"""Who controls a Deployment's replica count, and who owns its manifest.

Two separate questions with separate consequences:

- **Autoscaler** (KEDA ScaledObject or HPA) — decides whether a replica
  change can be made on the Deployment at all. A manual `replicas` change
  under an autoscaler is overwritten within seconds, so the only real
  lever is the autoscaler's own min/max, and only on explicit request.
- **Ownership** (Flux Kustomization / Helm / none) — never blocks a
  change, but decides what the user must be told about it lasting.
"""

import re
from datetime import datetime, timedelta, timezone

KEDA_GENERATED_HPA_PREFIX = "keda-hpa-"


def find_autoscaler(deployment_name: str, scaledobjects: list[dict], hpas: list[dict], kind: str = "Deployment") -> dict | None:
    """The autoscaler governing the `kind` (a Deployment, or a StatefulSet) named `deployment_name`, KEDA first.

    A KEDA-generated HPA (`keda-hpa-*`, owned by a ScaledObject) is never
    returned as the thing to change — KEDA would overwrite it — but if it is
    all that is visible, the workload is still reported as KEDA-managed.
    """
    for so in scaledobjects:
        target = so.get("target") or {}
        if target.get("name") == deployment_name and (target.get("kind") or "Deployment") == kind:
            return so
    keda_hpa = None
    for hpa in hpas:
        target = hpa.get("target") or {}
        if target.get("name") != deployment_name or (target.get("kind") or "Deployment") != kind:
            continue
        if hpa.get("owned_by_scaledobject") or (hpa.get("name") or "").startswith(KEDA_GENERATED_HPA_PREFIX):
            keda_hpa = hpa
            continue
        return hpa
    if keda_hpa:
        return {
            "kind": "ScaledObject",
            "name": None,
            "namespace": keda_hpa.get("namespace"),
            "target": keda_hpa.get("target"),
            "min": keda_hpa.get("min"),
            "max": keda_hpa.get("max"),
            "inferred_from_hpa": keda_hpa.get("name"),
        }
    return None


def autoscaler_fingerprint(autoscaler: dict | None) -> dict | None:
    if not autoscaler:
        return None
    return {
        "kind": autoscaler.get("kind"),
        "name": autoscaler.get("name"),
        "uid": autoscaler.get("uid"),
        "generation": autoscaler.get("generation"),
        "min": autoscaler.get("min"),
        "max": autoscaler.get("max"),
    }


def classify_ownership(labels: dict, annotations: dict | None = None) -> dict:
    labels = labels or {}
    annotations = annotations or {}
    helm_release = labels.get("helm.toolkit.fluxcd.io/name")
    if helm_release:
        return {
            "class": "helm",
            "flux_helmrelease": {
                "name": helm_release,
                "namespace": labels.get("helm.toolkit.fluxcd.io/namespace"),
            },
        }
    if labels.get("app.kubernetes.io/managed-by") == "Helm" or annotations.get("meta.helm.sh/release-name"):
        return {
            "class": "helm",
            "helm_release": {
                "name": annotations.get("meta.helm.sh/release-name") or labels.get("app.kubernetes.io/instance"),
                "namespace": annotations.get("meta.helm.sh/release-namespace"),
            },
        }
    kustomization = labels.get("kustomize.toolkit.fluxcd.io/name")
    if kustomization:
        return {
            "class": "kustomization",
            "flux_kustomization": {
                "name": kustomization,
                "namespace": labels.get("kustomize.toolkit.fluxcd.io/namespace"),
            },
        }
    return {"class": "unowned"}


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def upgrade_activity(history: list[dict], now: datetime | None = None) -> dict:
    """How often a HelmRelease has been upgraded lately — the best available
    estimate of how soon a direct change to it will be overwritten."""
    now = now or datetime.now(timezone.utc)
    times = [t for t in (_parse_time(h.get("last_deployed")) for h in history or []) if t]
    recent = [t for t in times if now - t <= timedelta(hours=24)]
    return {
        "upgrades_last_24h": len(recent),
        "last_upgrade_at": max(times).isoformat() if times else None,
    }


def drift_notice(ownership: dict, chain: dict | None = None) -> str:
    """One plain sentence about how long a direct change will last."""
    cls = ownership.get("class")
    chain = chain or {}
    if cls == "kustomization":
        interval = (chain.get("kustomization") or {}).get("interval")
        when = f" (reconcile interval {interval})" if interval else ""
        return (
            "This object is applied directly by a Flux Kustomization: a direct change is reverted at the "
            f"next reconcile{when}."
        )
    if cls == "helm":
        activity = (chain.get("helmrelease") or {}).get("upgrade_activity") or {}
        detail = ""
        if activity.get("upgrades_last_24h") is not None and chain.get("helmrelease"):
            detail = (
                f" Its release was upgraded {activity['upgrades_last_24h']} time(s) in the last 24h"
                + (f", most recently at {activity['last_upgrade_at']}" if activity.get("last_upgrade_at") else "")
                + "."
            )
        return (
            "This object is rendered by a Helm release: a direct change lasts only until the next upgrade "
            "of that release (including one triggered by an image update), which silently restores the "
            f"chart's value.{detail}"
        )
    return "This object has no GitOps or Helm owner: the change persists, but nothing in version control records it."


def deployment_of(pod: dict) -> str | None:
    """The Deployment that owns `pod` (a pod view), read from its ReplicaSet owner and pod-template-hash label."""
    owner = pod.get("owner_name")
    template_hash = (pod.get("labels") or {}).get("pod-template-hash")
    if pod.get("owner_kind") == "ReplicaSet" and owner and template_hash and owner.endswith(f"-{template_hash}"):
        return owner[: -len(template_hash) - 1]
    return None


async def confirmed_deployment_of(ctx, pod: dict) -> tuple[str | None, str | None]:
    """`(deployment, None)` when `pod`'s ReplicaSet is controlled by the Deployment its name points to, else
    `(None, what controls it)`. For a change to the pod itself (delete, in-place resize), the owner is read from
    the ReplicaSet rather than taken from `deployment_of`'s name match."""
    name = deployment_of(pod)
    if not name:
        return None, pod.get("owner_kind") or "none"
    controller = await ctx.tool("get_replicaset_controller")(pod["namespace"], pod["owner_name"])
    if controller == {"kind": "Deployment", "name": name}:
        return name, None
    held_by = f"{controller['kind']} {controller['name']}" if controller else "no controller"
    return None, f"ReplicaSet {pod['owner_name']} ({held_by})"


# The workload kinds this agent resolves a request to (find_workload) and changes as a whole.
WORKLOAD_KINDS = ("Deployment", "StatefulSet", "DaemonSet")


def workload_of(pod: dict) -> tuple[str, str] | None:
    """`(kind, name)` of the workload that owns `pod` (a pod view): a Deployment through its ReplicaSet, or a
    StatefulSet or DaemonSet directly. None for a bare pod, a Job's pod or a static (mirror) pod."""
    deployment = deployment_of(pod)
    if deployment:
        return "Deployment", deployment
    if pod.get("owner_kind") in ("StatefulSet", "DaemonSet") and pod.get("owner_name"):
        return pod["owner_kind"], pod["owner_name"]
    return None


# What find_workload resolves a request to: the workloads above, plus a CronJob.
RESOLVABLE_KINDS = (*WORKLOAD_KINDS, "CronJob")


# The name `create_job_from_cronjob` gives the Job it creates: `<cronjob>-manual-<5 characters>` (fixed at proposal time).
MANUAL_JOB_INFIX = "-manual-"


def manual_job_prefix(cronjob: str) -> str:
    """What stands before `-manual-<5 characters>` in the name of a Job made from `cronjob`: its name, cut to what the 63
    characters of a Job's name leave, and never ending in the "." a cut can end on (no name part may end so)."""
    return cronjob[: 63 - len(MANUAL_JOB_INFIX) - 5].rstrip(".")


def is_cronjob_job(job: str | None, cronjob: str) -> bool:
    """Whether a Job name is one `cronjob` makes on its schedule (`<cronjob>-<minutes since epoch>`) or one this
    agent's `create_job_from_cronjob` made from it (`<cronjob>-manual-<5>`). Read from the name: a pod view carries its
    Job, not the Job's own owner. A Job someone made by hand (`kubectl create job --from=cronjob/...`) has a name
    of their choosing and is not counted."""
    if not job:
        return False
    prefix = re.escape(manual_job_prefix(cronjob))
    return (
        re.fullmatch(rf"{re.escape(cronjob)}-\d{{8,}}", job) is not None
        or re.fullmatch(rf"{prefix}{MANUAL_JOB_INFIX}[a-z0-9]{{5}}", job) is not None
    )


def owned_by(pod: dict, kind: str, name: str) -> bool:
    if kind == "CronJob":
        return pod.get("owner_kind") == "Job" and is_cronjob_job(pod.get("owner_name"), name)
    return workload_of(pod) == (kind, name)


# ---------------------------------------------------------------- draining a node


def workload_key(pod: dict) -> str | None:
    """`Kind/namespace/name` of what owns `pod` and replaces it once it is evicted: its Deployment,
    StatefulSet or DaemonSet, else its direct owner (a Job, a bare ReplicaSet). None for a bare pod."""
    owner = workload_of(pod)
    if owner:
        return f"{owner[0]}/{pod.get('namespace')}/{owner[1]}"
    if pod.get("owner_kind") and pod.get("owner_name"):
        return f"{pod['owner_kind']}/{pod.get('namespace')}/{pod['owner_name']}"
    return None


def is_agent_pod(namespace: str | None, name: str | None, identity: dict) -> bool:
    """Whether the pod is one of the agent's own, from its configured identity (`operations.self_identity`): in the
    agent's namespace and, when names are configured, named after one of them (its Deployments' pods are
    `<name>-<hash>-<suffix>`). With no namespace known, nothing counts."""
    if not identity.get("namespace") or namespace != identity["namespace"]:
        return False
    names = identity.get("names") or []
    return not names or any(name == n or str(name or "").startswith(f"{n}-") for n in names)


def drain_plan(pods: list[dict]) -> dict:
    """What a drain does with each pod on the node, by kubectl drain's default rules: a DaemonSet's pod and a
    static pod's mirror stay (their controller would put them straight back; an eviction cannot move a mirror),
    a finished or already deleting pod is left alone, and every other pod is evicted. `bare` lists the evicted
    pods no controller owns (nothing recreates them; kubectl drain refuses them without --force, here they are a
    critical risk of the proposal), `empty_dir` those whose emptyDir data is lost. Needs the pod views of
    `read.list_node_pods` (`mirror`, `empty_dir`)."""
    plan: dict = {"evict": [], "bare": [], "empty_dir": [], "skipped": {"daemonset": 0, "mirror": 0, "finished": 0, "deleting": 0}}
    for pod in pods:
        if pod.get("phase") in ("Succeeded", "Failed"):
            plan["skipped"]["finished"] += 1
        elif pod.get("deleting"):
            plan["skipped"]["deleting"] += 1
        elif pod.get("mirror"):
            plan["skipped"]["mirror"] += 1
        elif pod.get("owner_kind") == "DaemonSet":
            plan["skipped"]["daemonset"] += 1
        else:
            plan["evict"].append(pod)
            if workload_key(pod) is None:
                plan["bare"].append(pod)
            if pod.get("empty_dir"):
                plan["empty_dir"].append(pod)
    return plan


# Taints that say something else cordoned a node to remove or replace it.
_GOING_AWAY_TAINTS = (
    "ToBeDeletedByClusterAutoscaler",
    "DeletionCandidateOfClusterAutoscaler",
    "aws-node-termination-handler",
    "karpenter.sh/disrupt",
    "node.kubernetes.io/out-of-service",
)


def going_away_taints(node: dict) -> list[str]:
    return [t["key"] for t in node.get("taints") or [] if t.get("key") and any(m in t["key"] for m in _GOING_AWAY_TAINTS)]
