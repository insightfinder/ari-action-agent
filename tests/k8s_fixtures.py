"""Raw Kubernetes objects (camelCase, as the API returns them) for the k8s
kind's tests, plus a fake lightkube client that serves them."""

import copy
import json
from datetime import datetime, timedelta, timezone

from google.protobuf import json_format
from google.protobuf.struct_pb2 import Value

CANARY = "CANARY-7f3a9c1e5b2d"


def a2a_round_trip(data: dict) -> dict:
    """What an artifact becomes on the real A2A path: the executor publishes
    it with `json_format.ParseDict` into a protobuf `Value` and resumes a
    confirmation from `MessageToDict` (ints come back as floats; non-string
    keys or non-finite floats would be rejected outright)."""
    value = Value()
    json_format.ParseDict(data, value)
    return json_format.MessageToDict(value)


def iso(minutes_ago: float = 0) -> str:
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def deployment(
    name="checkout",
    namespace="shop",
    replicas=3,
    generation=7,
    containers=None,
    labels=None,
    annotations=None,
    status=None,
    node_selector=None,
    volumes=None,
):
    containers = containers or [
        {
            "name": "app",
            "image": "registry.example/checkout:1.2",
            "env": [{"name": "DB_PASSWORD", "value": CANARY}],
            "args": ["--token", CANARY],
            "resources": {"requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"cpu": "1", "memory": "2Gi"}},
            "startupProbe": {"initialDelaySeconds": 60, "periodSeconds": 10, "failureThreshold": 10},
            "readinessProbe": {"initialDelaySeconds": 60, "periodSeconds": 10},
        }
    ]
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": f"uid-deploy-{namespace}-{name}",
            "generation": generation,
            "labels": labels or {},
            "annotations": {
                "kubectl.kubernetes.io/last-applied-configuration": json.dumps({"env": CANARY}),
                "deployment.kubernetes.io/revision": "3",
                **(annotations or {}),
            },
        },
        "spec": {
            "replicas": replicas,
            "selector": {"matchLabels": {"app": name}},
            "progressDeadlineSeconds": 600,
            "strategy": {"type": "RollingUpdate", "rollingUpdate": {"maxSurge": "25%", "maxUnavailable": "25%"}},
            "template": {
                "metadata": {"labels": {"app": name}},
                "spec": {"containers": containers, "nodeSelector": node_selector or {}, "volumes": volumes or []},
            },
        },
        "status": status
        or {
            "observedGeneration": generation,
            "replicas": replicas,
            "readyReplicas": replicas,
            "availableReplicas": replicas,
            "updatedReplicas": replicas,
            "conditions": [{"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}],
        },
    }


# A pod-template-hash as Kubernetes generates them (safe-encoding alphabet).
TEMPLATE_HASH = "7d9f5c6b8"


def pod(
    name,
    namespace="shop",
    app="checkout",
    node="node-a",
    phase="Running",
    containers=None,
    owner_kind="ReplicaSet",
    requests=None,
    limits=None,
    conditions=None,
    created=None,
    resize_policy=None,
    qos_class="Burstable",
    probes=None,
):
    requests = requests if requests is not None else {"cpu": "500m", "memory": "1Gi"}
    container = {
        "name": "app",
        "env": [{"name": "API_KEY", "value": CANARY}],
        "resources": {"requests": requests, "limits": limits or {}},
    }
    if probes:
        container.update(probes)  # {"startupProbe": {...}, "livenessProbe": {...}, ...}
    if resize_policy:
        container["resizePolicy"] = [{"resourceName": k, "restartPolicy": v} for k, v in resize_policy.items()]
    statuses = containers or [{"name": "app", "ready": True, "restartCount": 0, "state": {"running": {"startedAt": iso(30)}}}]
    for st in statuses:
        if st.get("name") == "app" and "resources" not in st:
            st["resources"] = copy.deepcopy(container["resources"])
    return {
        "metadata": {
            "name": name,
            "uid": f"uid-{name}",
            "namespace": namespace,
            "labels": {"app": app, "pod-template-hash": TEMPLATE_HASH},
            "ownerReferences": [{"kind": owner_kind, "name": f"{app}-{TEMPLATE_HASH}"}],
            "creationTimestamp": created or iso(30),
        },
        "spec": {"nodeName": node, "containers": [container]},
        "status": {
            "phase": phase,
            "qosClass": qos_class,
            "conditions": conditions or [],
            "containerStatuses": statuses,
        },
    }


def node(name, cpu="8", memory="32Gi", labels=None, taints=None, ready=True, instance_type="m5.2xlarge", kubelet="v1.36.3-eks-cb19647"):
    return {
        "metadata": {
            "name": name,
            "uid": f"uid-{name}",
            "labels": {"node.kubernetes.io/instance-type": instance_type, **(labels or {})},
        },
        "spec": {"taints": taints or []},
        "status": {
            "allocatable": {"cpu": cpu, "memory": memory},
            "capacity": {"cpu": cpu, "memory": memory},
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "nodeInfo": {"kubeletVersion": kubelet},
        },
    }


def event(reason, name, message, namespace="shop", kind="Pod", type_="Warning", minutes_ago=1, count=1, field_path=None):
    involved = {"kind": kind, "name": name, "namespace": namespace}
    if field_path:
        involved["fieldPath"] = field_path
    return {
        "type": type_,
        "reason": reason,
        "message": message,
        "count": count,
        "lastTimestamp": iso(minutes_ago),
        "involvedObject": involved,
        "metadata": {"name": f"{name}.evt", "namespace": namespace},
    }


def scaledobject(name, target, namespace="shop", min_=1, max_=5, generation=2, labels=None, kind_in_ref=False):
    ref = {"name": target}
    if kind_in_ref:
        ref["kind"] = "Deployment"
    return {
        "metadata": {"name": name, "namespace": namespace, "generation": generation, "labels": labels or {}},
        "spec": {"scaleTargetRef": ref, "minReplicaCount": min_, "maxReplicaCount": max_},
    }


def hpa(name, target, namespace="shop", min_=2, max_=6, owned_by_so=False, generation=1):
    meta = {"name": name, "namespace": namespace, "generation": generation}
    if owned_by_so:
        meta["ownerReferences"] = [{"kind": "ScaledObject", "name": target}]
    return {
        "metadata": meta,
        "spec": {"scaleTargetRef": {"kind": "Deployment", "name": target}, "minReplicas": min_, "maxReplicas": max_},
        "status": {"currentReplicas": min_, "desiredReplicas": min_},
    }


CA_STATUS_YAML = """
autoscalerStatus: Running
clusterWide:
  scaleUp:
    status: NoActivity
nodeGroups:
- name: ng-general
  health:
    cloudProviderTarget: 6
    maxSize: 50
    minSize: 0
    status: Healthy
    nodeCounts:
      registered:
        total: 6
  scaleUp:
    status: NoActivity
    backoffInfo: {}
"""

CA_STATUS_BACKOFF_YAML = """
nodeGroups:
- name: ng-general
  health:
    cloudProviderTarget: 6
    maxSize: 50
    minSize: 0
    status: Healthy
  scaleUp:
    status: Backoff
    backoffInfo:
      errorInfo:
        errorCode: VcpuLimitExceeded
        errorMessage: You have requested more vCPU capacity than your current vCPU limit allows
"""


# The free-text status older Cluster Autoscaler versions write (shape copied from stg/prod/eu, CA 1.25-1.27).
CA_STATUS_TEXT = """Cluster-autoscaler status at 2026-11-26 07:18:21.287255465 +0000 UTC:
Cluster-wide:
  Health:      Healthy (ready=9 unready=0 (resourceUnready=0) notStarted=0 longNotStarted=0 registered=9 longUnregistered=0)
               LastProbeTime:      2026-11-26 07:18:20.971900674 +0000 UTC m=+442905.996350407
  ScaleUp:     InProgress (ready=9 registered=9)
               LastProbeTime:      2026-11-26 07:18:20.971900674 +0000 UTC m=+442905.996350407
  ScaleDown:   NoCandidates (candidates=0)

NodeGroups:
  Name:        eks-ng-general-4ecbd857
  Health:      Healthy (ready=6 unready=0 (resourceUnready=0) notStarted=0 longNotStarted=0 registered=6 longUnregistered=0 cloudProviderTarget=6 (minSize=0, maxSize=50))
               LastProbeTime:      2026-11-26 07:18:20.971900674 +0000 UTC m=+442905.996350407
  ScaleUp:     NoActivity (ready=6 cloudProviderTarget=6)
  ScaleDown:   NoCandidates (candidates=0)

  Name:        eks-ng-spot-00cbe66c
  Health:      Healthy (ready=3 unready=0 (resourceUnready=0) notStarted=0 longNotStarted=0 registered=3 longUnregistered=0 cloudProviderTarget=4 (minSize=1, maxSize=4))
  ScaleUp:     Backoff (ready=3 cloudProviderTarget=4)
  ScaleDown:   NoCandidates (candidates=0)
"""


def helmrelease(name="shop-release", namespace="flux-apps", inline_values=True):
    spec = {
        "chart": {"spec": {"chart": "shop-chart", "version": "1.4.2", "sourceRef": {"kind": "HelmRepository", "name": "charts"}}},
        "valuesFrom": [{"kind": "ConfigMap", "name": "shop-values", "valuesKey": "values.yaml"}],
    }
    if inline_values:
        spec["values"] = {"db": {"password": CANARY}}
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"kustomize.toolkit.fluxcd.io/name": "apps", "kustomize.toolkit.fluxcd.io/namespace": "flux-system"},
        },
        "spec": spec,
        "status": {"history": [{"lastDeployed": iso(10)}, {"lastDeployed": iso(70)}, {"lastDeployed": iso(60 * 30)}]},
    }


def kustomization(name="apps", namespace="flux-system", source_kind="GitRepository"):
    return {
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"path": "./clusters/example/apps", "interval": "10m", "sourceRef": {"kind": source_kind, "name": "fleet"}},
        "status": {"lastAppliedRevision": "main@sha1:0123456789abcdef"},
    }


def gitrepository(name="fleet", namespace="flux-system"):
    return {
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"url": f"https://deploy-bot:{CANARY}@git.example.invalid/acme/fleet.git?token={CANARY}", "ref": {"branch": "main"}},
        "status": {"artifact": {"revision": "main@sha1:0123456789abcdef"}},
    }


def helmrepository(name="charts", namespace="flux-apps"):
    return {
        "metadata": {"name": name, "namespace": namespace},
        "spec": {"url": f"https://reader:{CANARY}@charts.example.invalid/stable"},
    }


HELM_LABELS = {
    "app.kubernetes.io/managed-by": "Helm",
    "helm.toolkit.fluxcd.io/name": "shop-release",
    "helm.toolkit.fluxcd.io/namespace": "flux-apps",
}


# ---------------------------------------------------------------- fake lightkube client


def _leaf_paths(body, path=()):
    """`fieldsV1` paths of the values a patch body sets (list items keyed by name, as containers are)."""
    if isinstance(body, dict):
        for key, value in body.items():
            yield from _leaf_paths(value, (*path, f"f:{key}"))
    elif isinstance(body, list) and body and all(isinstance(item, dict) and "name" in item for item in body):
        for item in body:
            key = "k:" + json.dumps({"name": item["name"]}, separators=(",", ":"))
            yield from _leaf_paths({k: v for k, v in item.items() if k != "name"}, (*path, key))
    else:
        yield path


def _value_at(obj, path):
    for key in path:
        if key.startswith("k:"):
            name = json.loads(key[2:])["name"]
            obj = next((item for item in obj or [] if isinstance(item, dict) and item.get("name") == name), None)
        else:
            obj = (obj or {}).get(key[2:]) if isinstance(obj, dict) else None
        if obj is None:
            return None
    return obj


def _take_ownership(before, after, body, manager, subresource):
    entries = (after.setdefault("metadata", {})).setdefault("managedFields", [])
    for path in _leaf_paths({k: v for k, v in (body or {}).items() if k != "metadata"}):
        if _value_at(before, path) == _value_at(after, path):
            continue
        for entry in entries:
            _drop(entry.get("fieldsV1") or {}, path)
        entry = next((e for e in entries if e.get("manager") == manager and e.get("subresource") == subresource), None)
        if entry is None:
            entry = {"manager": manager, "operation": "Update", "fieldsV1": {}}
            if subresource:
                entry["subresource"] = subresource
            entries.append(entry)
        node = entry["fieldsV1"]
        for key in path:
            node = node.setdefault(key, {})


def _drop(fields, path):
    if not path or path[0] not in fields:
        return
    if len(path) == 1:
        del fields[path[0]]
        return
    _drop(fields[path[0]], path[1:])
    if not fields[path[0]]:
        del fields[path[0]]


def _deep_merge(base, patch, strategic=False):
    out = copy.deepcopy(base)
    for key, value in patch.items():
        if strategic and key == "containers" and isinstance(value, list):
            containers = out.get("containers") or []
            for change in value:
                existing = next((c for c in containers if c.get("name") == change.get("name")), None)
                if existing is None:
                    containers.append(copy.deepcopy(change))
                else:
                    merged = _deep_merge(existing, change, strategic)
                    containers[containers.index(existing)] = merged
            out["containers"] = containers
        elif isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value, strategic)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _matches_selector(labels: dict, selector: str | None) -> bool:
    if not selector:
        return True
    for term in selector.split(","):
        key, _, value = term.partition("=")
        if labels.get(key) != value:
            return False
    return True


def _pointer(obj, path: str | None):
    """The value at a JSON pointer, or None when there is none."""
    node = obj
    for part in [p.replace("~1", "/").replace("~0", "~") for p in str(path or "").split("/")[1:]]:
        if isinstance(node, list):
            try:
                node = node[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(node, dict):
            node = node.get(part)
        else:
            return None
    return node


def _matches_fields(obj: dict, selector: str | None) -> bool:
    if not selector:
        return True
    for term in selector.split(","):
        key, _, value = term.partition("=")
        if key == "type" and obj.get("type") != value:
            return False
        if key == "involvedObject.name" and (obj.get("involvedObject") or {}).get("name") != value:
            return False
        if key == "reason" and obj.get("reason") != value:
            return False
        if key == "spec.nodeName" and (obj.get("spec") or {}).get("nodeName") != value:
            return False
        if key == "status.phase" and (obj.get("status") or {}).get("phase") != value:
            return False
    return True


class FakeClient:
    """Implements `k8s_agent.tools.client.Kube` over raw objects keyed by kind;
    records patches."""

    def __init__(self, objects: dict, logs: dict | None = None):
        self.objects = {k: [copy.deepcopy(o) for o in v] for k, v in objects.items()}
        self.logs = logs or {}
        self.log_calls: list[dict] = []
        self.patches: list[dict] = []
        # When set, a real (non-dry-run) Deployment patch "rolls out" at once:
        # status catches up with spec and the Deployment's pods take on the
        # new container resources.
        self.auto_rollout = False
        # When set, a real (non-dry-run) pod resize is applied at once by the "kubelet": the container status
        # takes on the new resources, and the container restarts once under RestartContainer.
        self.auto_resize = False
        self.deletes: list[dict] = []
        # When set, a real pod delete is followed at once by the controller's ready replacement.
        self.auto_replace = False
        # When set, a real PVC size patch is followed at once by the volume reporting the new capacity.
        self.auto_expand = False
        # What discovery and /version answer.
        self.resize_supported = True
        self.server_git_version = "v1.36.5-eks-91f89a9"
        self.discovery_error: Exception | None = None
        # Kinds whose list answers 403 (not granted) or 404 (not served by this cluster).
        self.forbidden: set[str] = set()
        self.not_served: set[str] = set()
        # The generic verbs: what was sent, what exec/proxy answer, and failures to inject, keyed
        # by (verb, kind, name) and raised once.
        self.creates: list[dict] = []
        self.updates: list[dict] = []
        self.collection_deletes: list[dict] = []
        self.execs: list[dict] = []
        self.exec_results: list[dict] = []
        self.proxies: list[dict] = []
        self.proxy_body = "ok"
        self.secret_reads: list[tuple] = []
        self.fail_on: dict = {}
        self.extra_resources: list[dict] = []
        self.unreadable_secrets: set[str] = set()
        self.no_dry_run_groups: set[str] = set()
        self.no_openapi: set[str] = set()
        self.openapi_calls: list[str] = []
        self.discovery_calls = 0
        # When set, a real Job create is followed at once by the Job completing (the typed create_job_from_cronjob).
        self.auto_complete_jobs = False
        # (kind, name) of objects a finalizer holds: a real delete marks them Terminating instead of removing them.
        self.held: set = set()
        # When set, a real patch that writes a Flux object's reconcile request is handled at once by its "controller":
        # {(kind, name) or "*": {"ready": "True" | "False" | "Unknown", "message": ...} or None (not handled)}.
        self.flux_controller: dict | None = None
        # The two answers of an API server that depend on the value already stored. When set, a write that would
        # change the data of an object with `immutable: true` answers 422; an unforced apply to a (kind, name) in
        # `apply_conflicts` answers 409 when it would change a value (another manager owns the fields).
        self.immutable_enforced = False
        self.apply_conflicts: set = set()

    def _roll_out(self, dep: dict) -> None:
        spec = dep["spec"]
        replicas = spec.get("replicas", 1)
        if spec.get("paused"):
            # A paused Deployment rolls nothing; the controller only reports that it is paused.
            dep["status"]["observedGeneration"] = dep["metadata"]["generation"]
            dep["status"]["conditions"] = [{"type": "Progressing", "status": "Unknown", "reason": "DeploymentPaused"}]
            return
        dep["status"] = {
            "observedGeneration": dep["metadata"]["generation"],
            "replicas": replicas,
            "readyReplicas": replicas,
            "availableReplicas": replicas,
            "updatedReplicas": replicas,
            "conditions": [{"type": "Progressing", "status": "True", "reason": "NewReplicaSetAvailable"}],
        }
        template = {c["name"]: c for c in spec["template"]["spec"]["containers"]}
        app = spec["selector"]["matchLabels"].get("app")
        for pod in self.objects.get("Pod", []):
            if (pod["metadata"].get("labels") or {}).get("app") != app:
                continue
            for container in pod["spec"]["containers"]:
                if container["name"] in template:
                    container["resources"] = copy.deepcopy(template[container["name"]].get("resources") or {})
            for status in pod["status"].get("containerStatuses") or []:
                status["ready"] = True
                status["state"] = {"running": {}}

    def _roll_out_workload(self, obj: dict, kind: str) -> None:
        """A StatefulSet's or DaemonSet's controller catches up with its spec at once: every pod updated and ready."""
        status = obj.setdefault("status", {})
        status["observedGeneration"] = obj["metadata"].get("generation")
        if kind == "StatefulSet":
            n = (obj.get("spec") or {}).get("replicas", 1)
            revision = f"rev-{obj['metadata'].get('generation')}"
            status.update(replicas=n, readyReplicas=n, availableReplicas=n, updatedReplicas=n, currentRevision=revision, updateRevision=revision)
        else:
            n = status.get("desiredNumberScheduled", 0)
            status.update(updatedNumberScheduled=n, numberReady=n, numberAvailable=n, currentNumberScheduled=n)
        template = {c["name"]: c for c in obj["spec"]["template"]["spec"]["containers"]}
        for pod in self.objects.get("Pod", []):
            if (pod["metadata"].get("ownerReferences") or [{}])[0].get("name") != obj["metadata"]["name"]:
                continue
            for container in pod["spec"]["containers"]:
                if container["name"] in template:
                    container["resources"] = copy.deepcopy(template[container["name"]].get("resources") or {})

    def _json_patch(self, kind, name, namespace, body, content_type, dry_run):
        """A JSON patch (RFC 6902) as the API server applies it: a failed `test` step rejects the whole patch (422)."""
        from k8s_agent.tools.operations import apply_json_patch

        obj = self._find(kind, name, namespace)
        if obj is None:
            raise _not_found(kind, name)
        self.patches.append({"kind": kind, "name": name, "namespace": namespace, "body": body, "dry_run": dry_run, "content_type": content_type})
        for step in body:
            if step.get("op") == "test" and _pointer(obj, step.get("path")) != step.get("value"):
                raise api_error(422, f"the server rejected our request: test operation for path {step.get('path')!r} failed", "Invalid")
        merged = apply_json_patch(obj, body)
        if merged is None:
            raise api_error(422, "the server rejected our request due to an error in our request", "Invalid")
        if not dry_run:
            merged["metadata"]["generation"] = (obj["metadata"].get("generation") or 0) + 1
            obj.clear()
            obj.update(merged)
            if self.auto_rollout and kind == "Deployment":
                self._roll_out(obj)
        return copy.deepcopy(merged)

    def _find(self, kind, name, namespace):
        for obj in self.objects.get(kind, []):
            meta = obj.get("metadata") or {}
            if meta.get("name") == name and (namespace is None or meta.get("namespace") in (namespace, None)):
                return obj
        return None

    async def get(self, kind, name, namespace=None):
        obj = self._find(kind, name, namespace)
        if obj is None:
            raise _not_found(kind, name)
        return copy.deepcopy(obj)

    async def list(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=5000):
        if kind in self.forbidden:
            raise api_error(403, f"{kind} is forbidden", "Forbidden")
        if kind in self.not_served:
            raise _not_found(kind, "")
        out = []
        for obj in self.objects.get(kind, []):
            meta = obj.get("metadata") or {}
            if namespace and meta.get("namespace") != namespace:
                continue
            if not _matches_selector(meta.get("labels") or {}, label_selector):
                continue
            if not _matches_fields(obj, field_selector):
                continue
            out.append(copy.deepcopy(obj))
        return out[:max_items]

    async def list_page(self, kind, namespace=None, label_selector=None, token=None, field_selector=None):
        """Pages of `page_size` objects (all of them in one when it is not set)."""
        items = await self.list(kind, namespace, label_selector, field_selector, max_items=10**6)
        size, at = getattr(self, "page_size", None) or len(items) or 1, int(token or 0)
        return items[at : at + size], str(at + size) if at + size < len(items) else None

    async def list_page_clean(self, kind, namespace=None, label_selector=None, token=None, field_selector=None):
        from k8s_agent.tools import client

        name = _kind_name(kind)
        items, following = await self.list_page(name, namespace, label_selector, token, field_selector)
        return client.clean(name, items), following

    async def patch(self, kind, name, namespace, body, content_type, dry_run, subresource=None, field_manager="ari-k8s-agent"):
        """As the API server: `field_manager` (the agent's own unless a test writes as someone else) takes over
        each field this patch changes in `metadata.managedFields`; a field it leaves as it was keeps its owner."""
        if isinstance(body, list):
            return self._json_patch(kind, name, namespace, body, content_type, dry_run)
        target_kind = kind
        # A scale-subresource patch is recorded as kind "Scale".
        kind = "Scale" if subresource == "scale" else kind
        obj = self._find(target_kind, name, namespace)
        if obj is None:
            raise _not_found(kind, name)
        self.patches.append({"kind": kind, "name": name, "namespace": namespace, "body": body, "dry_run": dry_run, "content_type": content_type})
        uid = ((body or {}).get("metadata") or {}).get("uid")
        if uid and uid != (obj.get("metadata") or {}).get("uid"):
            # As the API server answers a patch whose metadata.uid is not the object's (seen on test).
            raise api_error(422, f'{kind} "{name}" is invalid: metadata.uid: Invalid value: "{uid}": field is immutable', "Invalid")
        merged = _deep_merge(obj, body, strategic="strategic" in content_type)
        if not dry_run:
            merged["metadata"]["generation"] = (obj["metadata"].get("generation") or 0) + 1
            _take_ownership(obj, merged, body, field_manager, subresource)
            obj.clear()
            obj.update(merged)
            if self.auto_rollout and target_kind == "Deployment":
                self._roll_out(obj)
            if self.auto_rollout and target_kind in ("StatefulSet", "DaemonSet"):
                self._roll_out_workload(obj, target_kind)
            if self.auto_resize and target_kind == "Pod" and subresource == "resize":
                self._resize(obj, body)
            if self.auto_expand and target_kind == "PersistentVolumeClaim":
                obj.setdefault("status", {})["capacity"] = {"storage": obj["spec"]["resources"]["requests"]["storage"]}
        if kind == "Scale":
            return {"metadata": {"name": name}, "spec": {"replicas": merged["spec"]["replicas"]}}
        return copy.deepcopy(merged)

    async def delete(self, kind, name, namespace, dry_run, grace_period_seconds=None, preconditions=None):
        obj = self._find(kind, name, namespace)
        if obj is None:
            raise _not_found(kind, name)
        if preconditions and preconditions.get("uid") != obj["metadata"].get("uid"):
            raise api_error(409, f"Precondition failed: UID in precondition: {preconditions.get('uid')}, UID in object meta: {obj['metadata'].get('uid')}", "Conflict")
        self.deletes.append({"kind": kind, "name": name, "namespace": namespace, "dry_run": dry_run, "preconditions": preconditions})
        result = copy.deepcopy(obj)
        result["metadata"]["deletionTimestamp"] = iso(0)
        if not dry_run:
            self.objects[kind].remove(obj)
            if self.auto_replace and kind == "Pod":
                self._replace_pod(obj)
        return result

    def _replace_pod(self, old: dict) -> None:
        """The Deployment's ReplicaSet creates a ready replacement at once, under a new name and uid."""
        new = copy.deepcopy(old)
        meta = new["metadata"]
        meta["name"] = f"{meta['name']}-r"
        meta["uid"] = f"uid-{meta['name']}-new"
        # One second later than "now" so it counts as created after the delete (second precision).
        meta["creationTimestamp"] = (datetime.now(timezone.utc) + timedelta(seconds=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        for st in new["status"].get("containerStatuses") or []:
            st.update({"ready": True, "restartCount": 0, "state": {"running": {}}})
            st.pop("lastState", None)
        self.objects["Pod"].append(new)

    def _resize(self, pod: dict, body: dict) -> None:
        for change in (body.get("spec") or {}).get("containers") or []:
            spec_c = next(c for c in pod["spec"]["containers"] if c["name"] == change["name"])
            policy = {p["resourceName"]: p["restartPolicy"] for p in spec_c.get("resizePolicy") or []}
            changed = {r for side in (change.get("resources") or {}).values() for r in side}
            for st in pod["status"].get("containerStatuses") or []:
                if st["name"] != change["name"]:
                    continue
                st["resources"] = copy.deepcopy(spec_c["resources"])
                if any(policy.get(r) == "RestartContainer" for r in changed):
                    st["restartCount"] = (st.get("restartCount") or 0) + 1
                st["ready"] = True
                st["state"] = {"running": {}}

    async def server_version(self):
        return {"major": "1", "minor": "36", "gitVersion": self.server_git_version}

    async def core_resources(self):
        if self.discovery_error:
            raise self.discovery_error
        return ["pods", "pods/log", "pods/eviction", "nodes"] + (["pods/resize"] if self.resize_supported else [])

    async def pod_log(self, namespace, pod, container=None, previous=True, tail_lines=None, max_bytes=None, since_seconds=None):
        self.log_calls.append({"pod": pod, "container": container, "previous": previous, "tail_lines": tail_lines})
        entry = self.logs.get(pod, "")
        if isinstance(entry, dict):  # {"previous": ..., "current": ...}
            return entry.get("previous" if previous else "current", "")
        return entry

    # ------------------------------------------------------------ generic, sanitized verbs
    #
    # The same store, addressed by `catalog.Kind` (from discovery) or kind name; every answer passes through the
    # real `client.clean`, so masking and scrubbing are tested end to end.

    def _fail(self, verb, kind, name):
        exc = self.fail_on.pop((verb, kind, name), None)
        if exc is not None:
            raise exc

    def _namespace_exists(self, kind, namespace):
        if namespace and "Namespace" in self.objects and not self._find("Namespace", namespace, None):
            raise api_error(404, f'namespaces "{namespace}" not found', "NotFound")

    async def api_resources(self):
        self.discovery_calls += 1
        return [dict(r) for r in API_RESOURCES + self.extra_resources]

    async def get_clean(self, kind, name, namespace=None, subresource=None, scrub=()):
        from k8s_agent.tools import client

        kind = _kind_name(kind)
        client.object_subresource(subresource)
        if kind in self.forbidden:
            raise api_error(403, f"{kind} is forbidden", "Forbidden")
        obj = self._find(kind, name, namespace)
        if obj is None:
            raise _not_found(kind, name)
        return client.clean(kind, copy.deepcopy(obj), scrub)

    async def list_clean(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=500, scrub=(), max_chars=None):
        from k8s_agent.tools import client

        name = _kind_name(kind)
        items = await self.list(name, namespace, label_selector, field_selector, max_items=10**6)
        out = client.Listing(items[:max_items])
        out.incomplete = len(items) > max_items
        return client.clean(name, out, scrub)

    async def watch(self, kind, namespace=None, name=None, label_selector=None, field_selector=None, resource_version=None, timeout_seconds=10, max_events=None):
        items = await self.list_clean(kind, namespace, label_selector, field_selector)
        events = [{"type": "ADDED", "object": o} for o in items if not name or o["metadata"]["name"] == name]
        return {"events": events[: max_events or 10_000], "truncated": False, "timeout_seconds": timeout_seconds or 10}

    async def create(self, kind, namespace, body, dry_run, subresource=None, name=None, field_manager=None, scrub=()):
        from k8s_agent.tools import client

        kind = _kind_name(kind)
        client.object_subresource(subresource)
        self.creates.append({"kind": kind, "namespace": namespace, "name": name, "subresource": subresource, "body": copy.deepcopy(body), "dry_run": dry_run})
        self._fail("create", kind, name or (body.get("metadata") or {}).get("name"))
        if subresource:
            parent = self._find(kind, name, namespace)
            if parent is None:
                raise _not_found(kind, name)
            if subresource == "eviction":
                wanted = ((body.get("deleteOptions") or {}).get("preconditions") or {}).get("uid")
                if wanted and wanted != parent["metadata"].get("uid"):
                    raise api_error(409, "Precondition failed: UID in precondition", "Conflict")
                if not dry_run:
                    self.objects[kind].remove(parent)
                return {"kind": "Status", "status": "Success"}
            if subresource == "token":
                return client.clean("TokenRequest", {"kind": "TokenRequest", "status": {"token": f"sa-token-{CANARY}", "expirationTimestamp": iso(-60)}}, scrub)
            return {"kind": "Status", "status": "Success"}
        self._namespace_exists(kind, namespace)
        obj = copy.deepcopy(body)
        meta = obj.setdefault("metadata", {})
        if not meta.get("name"):
            meta["name"] = f"{meta.get('generateName', '')}x7k2p"
        if self._find(kind, meta["name"], namespace):
            raise api_error(409, f'{kind} "{meta["name"]}" already exists', "AlreadyExists")
        meta["uid"] = f"uid-{kind.lower()}-{meta['name']}-new"
        if "spec" in obj:
            meta["generation"] = 1
        if kind == "Secret" and "stringData" in obj:
            import base64

            data = obj.setdefault("data", {})
            for key, value in obj.pop("stringData").items():
                data[key] = base64.b64encode(str(value).encode()).decode()
        if not dry_run:
            if self.auto_complete_jobs and kind == "Job":
                obj["status"] = {"startTime": iso(0), "completionTime": iso(0), "succeeded": 1, "conditions": [{"type": "Complete", "status": "True"}]}
            self.objects.setdefault(kind, []).append(copy.deepcopy(obj))
        return client.clean(kind, obj, scrub)

    async def update(self, kind, name, namespace, body, dry_run, subresource=None, field_manager=None, scrub=()):
        from k8s_agent.tools import client

        kind = _kind_name(kind)
        client.object_subresource(subresource)
        self.updates.append({"kind": kind, "namespace": namespace, "name": name, "subresource": subresource, "body": copy.deepcopy(body), "dry_run": dry_run})
        self._fail("update", kind, name)
        obj = self._find(kind, name, namespace)
        if obj is None:
            raise _not_found(kind, name)
        uid = (body.get("metadata") or {}).get("uid")
        if uid and uid != obj["metadata"].get("uid"):
            raise api_error(409, f"Precondition failed: UID in precondition: {uid}", "Conflict")
        new = copy.deepcopy(body)
        new["metadata"] = {**{k: v for k, v in obj["metadata"].items() if k in ("uid", "generation", "creationTimestamp")}, **new.get("metadata", {})}
        if "generation" in obj["metadata"] and new.get("spec") != obj.get("spec"):
            new["metadata"]["generation"] = obj["metadata"]["generation"] + 1
        if "status" in obj and subresource != "status":
            new["status"] = copy.deepcopy(obj["status"])
        if not dry_run:
            obj.clear()
            obj.update(copy.deepcopy(new))
            if self.auto_rollout and kind == "Deployment":
                self._roll_out(obj)
        return client.clean(kind, new, scrub)

    async def patch_clean(self, kind, name, namespace, body, content_type, dry_run, subresource=None, field_manager=None, force=None, scrub=()):
        from k8s_agent.tools import client

        kind = _kind_name(kind)
        client.object_subresource(subresource)
        self.patches.append({"kind": kind, "name": name, "namespace": namespace, "body": copy.deepcopy(body), "dry_run": dry_run,
                             "content_type": content_type, "subresource": subresource, "force": force, "field_manager": field_manager})
        self._fail("patch", kind, name)
        obj = self._find(kind, name, namespace)
        if obj is None:
            if "apply-patch" not in content_type:
                raise _not_found(kind, name)
            return await self.create(kind, namespace, body, dry_run, scrub=scrub)
        if "json-patch" in content_type:
            merged = copy.deepcopy(obj)
            for step in body:
                keys = [k.replace("~1", "/").replace("~0", "~") for k in step["path"].split("/")[1:]]
                parent = merged
                for key in keys[:-1]:
                    parent = parent[int(key)] if isinstance(parent, list) else parent.setdefault(key, {})
                last = keys[-1]
                if step["op"] == "test":
                    if (parent[int(last)] if isinstance(parent, list) else parent.get(last)) != step.get("value"):
                        raise api_error(409 if step["path"] == "/metadata/uid" else 422, f"the JSON patch test of {step['path']} failed", "Invalid")
                elif step["op"] == "remove":
                    parent.pop(int(last) if isinstance(parent, list) else last)
                elif isinstance(parent, list):
                    parent.insert(int(last), step["value"]) if step["op"] == "add" and last != "-" else (parent.append(step["value"]) if last == "-" else parent.__setitem__(int(last), step["value"]))
                else:
                    parent[last] = copy.deepcopy(step["value"])
        else:
            uid = (body.get("metadata") or {}).get("uid")
            if uid and uid != obj["metadata"].get("uid"):
                raise api_error(422, f'{kind} "{name}" is invalid: metadata.uid: Invalid value: "{uid}": field is immutable', "Invalid")
            merged = _deep_merge(obj, body, strategic="strategic" in content_type)
            _drop_nulls(merged)
        if kind == "Secret" and "stringData" in merged:
            import base64

            for key, value in merged.pop("stringData").items():
                merged.setdefault("data", {})[key] = base64.b64encode(str(value).encode()).decode()
        if "generation" in obj["metadata"] and merged.get("spec") != obj.get("spec"):
            merged["metadata"]["generation"] = obj["metadata"]["generation"] + 1
        changed = any(merged.get(k) != obj.get(k) for k in ("data", "binaryData"))
        if self.immutable_enforced and obj.get("immutable") is True and changed:
            raise api_error(422, f'{kind} "{name}" is invalid: data: Forbidden: field is immutable when `immutable` is set', "Invalid")
        if "apply-patch" in content_type and force is not True and (kind, name) in self.apply_conflicts and changed:
            raise api_error(409, 'Apply failed with 1 conflict: conflict with "helm" using v1: .data', "Conflict")
        if not dry_run:
            obj.clear()
            obj.update(copy.deepcopy(merged))
            if self.auto_rollout and kind == "Deployment":
                self._roll_out(obj)
            if self.flux_controller is not None and kind in FLUX_KIND_NAMES:
                self._handle_flux_request(kind, obj)
            if self.auto_rollout and kind == "StatefulSet":
                replicas = obj["spec"].get("replicas", 1)
                obj["status"].update(observedGeneration=obj["metadata"]["generation"], replicas=replicas, readyReplicas=replicas, updatedReplicas=replicas)
        if subresource == "scale":
            return {"kind": "Scale", "metadata": {"name": name, "namespace": namespace}, "spec": {"replicas": merged["spec"].get("replicas")}}
        return client.clean(kind, merged, scrub)

    def _handle_flux_request(self, kind: str, obj: dict) -> None:
        """What a Flux controller does with a reconcile request: records it handled, for the current generation,
        with the Ready condition configured for this object (`flux_controller`)."""
        token = (obj["metadata"].get("annotations") or {}).get("reconcile.fluxcd.io/requestedAt")
        outcome = self.flux_controller.get((kind, obj["metadata"]["name"]), self.flux_controller.get("*", {"ready": "True"}))
        if not token or outcome is None or obj.get("spec", {}).get("suspend"):
            return
        generation = obj["metadata"].get("generation") or 1
        status = obj.setdefault("status", {})
        status.update(lastHandledReconcileAt=token, observedGeneration=generation)
        status["conditions"] = [flux_condition("Ready", outcome["ready"], outcome.get("message", "Applied revision"), generation)]

    async def delete_clean(self, kind, name, namespace, dry_run, options=None, scrub=()):
        from k8s_agent.tools import client

        kind = _kind_name(kind)
        self._fail("delete", kind, name)
        obj = self._find(kind, name, namespace)
        if obj is None:
            raise _not_found(kind, name)
        preconditions = (options or {}).get("preconditions")
        if preconditions and preconditions.get("uid") and preconditions["uid"] != obj["metadata"].get("uid"):
            raise api_error(409, f"Precondition failed: UID in precondition: {preconditions['uid']}, UID in object meta: {obj['metadata'].get('uid')}", "Conflict")
        self.deletes.append({"kind": kind, "name": name, "namespace": namespace, "dry_run": dry_run, "preconditions": preconditions, "options": copy.deepcopy(options or {})})
        if not dry_run and (kind, name) in self.held:
            obj["metadata"]["deletionTimestamp"] = iso(0)
        elif not dry_run:
            self.objects[kind].remove(obj)
        return client.clean(kind, {**copy.deepcopy(obj), "metadata": {**obj["metadata"], "deletionTimestamp": iso(0)}}, scrub)

    async def delete_collection(self, kind, namespace, dry_run, label_selector=None, field_selector=None, options=None, scrub=()):
        from k8s_agent.tools import client

        kind = _kind_name(kind)
        self._fail("deletecollection", kind, None)
        matched = [
            o for o in self.objects.get(kind, [])
            if (not namespace or o["metadata"].get("namespace") == namespace)
            and _matches_selector(o["metadata"].get("labels") or {}, label_selector) and _matches_fields(o, field_selector)
        ]
        self.collection_deletes.append({"kind": kind, "namespace": namespace, "dry_run": dry_run, "label_selector": label_selector,
                                        "field_selector": field_selector, "options": copy.deepcopy(options or {})})
        if not dry_run:
            for o in matched:
                self.objects[kind].remove(o)
        return client.clean(kind, {"kind": f"{kind}List", "metadata": {}, "items": copy.deepcopy(matched)}, scrub)

    async def pod_logs(self, namespace, pod, container=None, previous=False, tail_lines=None, max_bytes=None, since_seconds=None, timestamps=False, scrub=(), head_lines=None):
        from k8s_agent.tools import client

        self.log_calls.append({"pod": pod, "container": container, "previous": previous, "tail_lines": tail_lines, "since_seconds": since_seconds, **({"head_lines": head_lines} if head_lines else {})})
        entry = self.logs.get(pod, "")
        if isinstance(entry, dict):
            entry = entry.get("previous" if previous else "current", "")
        return client.LogText(client.clean_text(entry, scrub, None))

    async def exec(self, namespace, pod, command, container=None, stdin=None, timeout_seconds=30, max_output_bytes=64000, scrub=()):
        from k8s_agent.tools import client

        self.execs.append({"mode": "exec", "namespace": namespace, "pod": pod, "command": list(command), "container": container, "stdin": stdin})
        self._fail("exec", "Pod", pod)
        if self._find("Pod", pod, namespace) is None:
            raise _not_found("Pod", pod)
        raw = self.exec_results.pop(0) if self.exec_results else {"stdout": "", "stderr": "", "exit_code": 0}
        return {"exit_code": raw.get("exit_code", 0), "truncated": False, "timed_out": bool(raw.get("timed_out")), "timeout_seconds": timeout_seconds or 30,
                "stdout": client.clean_text(raw.get("stdout", ""), scrub), "stderr": client.clean_text(raw.get("stderr", ""), scrub),
                **({"error": client.forward_error(raw["error"], scrub)} if raw.get("error") else {})}

    async def attach(self, namespace, pod, container=None, stdin=None, timeout_seconds=30, max_output_bytes=64000, scrub=()):
        out = await self.exec(namespace, pod, ["<attach>"], container, stdin, timeout_seconds, max_output_bytes, scrub)
        self.execs[-1]["mode"] = "attach"
        return out

    async def proxy(self, kind, name, namespace=None, path=None, method="GET", query=None, body=None, port=None, scheme=None, max_bytes=64000, scrub=()):
        from k8s_agent.tools import client

        self.proxies.append({"kind": _kind_name(kind), "name": name, "namespace": namespace, "path": path, "method": method, "query": query, "port": port, "body": body})
        return {"body": client.clean_text(self.proxy_body, scrub, log=False), "truncated": False}

    async def raw_get(self, path, query=None, max_bytes=64000):
        from k8s_agent.tools import client

        client.raw_path(path)
        if path.strip("/") == "version":
            return {"json": await self.server_version(), "truncated": False}
        return {"text": client.clean_text(f"# metrics\napiserver_requests 1\ntoken={CANARY}\n", log=False), "truncated": False}

    async def pod_secret_values(self, namespace, pod, namespace_secrets=None, spec=None, secrets=None):
        from k8s_agent.tools import client

        obj = self._find("Pod", pod, namespace)
        values, complete = [], True
        for name, keys in client.pod_secret_refs((obj or {}).get("spec") or {}).items():
            if name in self.unreadable_secrets:
                complete = False
                continue
            secret = self._find("Secret", name, namespace)
            values += client.secret_texts((secret or {}).get("data") or {}, keys)
        # The pod's own Secrets and the others of its namespace: all of them must be readable.
        readable = not any(s["metadata"].get("namespace") == namespace and s["metadata"]["name"] in self.unreadable_secrets for s in self.objects.get("Secret", []))
        others, all_read = namespace_secrets if namespace_secrets is not None else (await self.namespace_secret_values(namespace), readable)
        return list(dict.fromkeys(values + list(others))), complete and all_read

    async def node_pod_secret_values(self, node):
        values, complete = [], True
        for pod in self.objects.get("Pod", []):
            if (pod.get("spec") or {}).get("nodeName") == node:
                found, ok = await self.pod_secret_values(pod["metadata"].get("namespace"), pod["metadata"]["name"])
                values, complete = values + found, complete and ok
        return list(dict.fromkeys(values)), complete

    async def namespace_secrets(self, namespace):
        self.namespace_secret_reads = getattr(self, "namespace_secret_reads", 0) + 1
        readable = not any(s["metadata"].get("namespace") == namespace and s["metadata"]["name"] in self.unreadable_secrets for s in self.objects.get("Secret", []))
        return await self.namespace_secret_values(namespace), readable

    async def list_metadata(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=5000):
        from k8s_agent.tools import client

        items = await self.list(_kind_name(kind), namespace, label_selector, field_selector, max_items=10**6)
        out = client.Listing({"metadata": client.identity_metadata(o)} for o in items[:max_items])
        out.incomplete = len(items) > max_items
        return out

    async def count(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=5000):
        items = await self.list_clean(kind, namespace, label_selector, field_selector, max_items)
        return len(items), not items.incomplete

    async def namespace_secret_values(self, namespace):
        from k8s_agent.tools import client

        values = []
        for secret in self.objects.get("Secret", []):
            if secret["metadata"].get("namespace") == namespace and secret["metadata"]["name"] not in self.unreadable_secrets:
                values += client.namespace_secret_texts(secret)
        return values

    async def openapi_document(self, group_version):
        """An OpenAPI v3 document that declares dryRun on every write of the group's resources, unless the group is
        in `no_dry_run_groups` (an aggregated API that does not implement it) or `no_openapi` (unreadable)."""
        group = group_version.split("/")[1] if group_version.startswith("apis/") else ""
        if group in self.no_openapi:
            raise ValueError(f"the API server publishes no OpenAPI document for {group_version}")
        self.openapi_calls.append(group_version)
        params = [] if group in self.no_dry_run_groups else [{"name": "dryRun", "in": "query"}]
        paths = {}
        for r in API_RESOURCES + self.extra_resources:
            if r["group"] != group:
                continue
            base = f"/{group_version}" + ("/namespaces/{namespace}" if r["namespaced"] else "") + f"/{r['plural']}"
            paths[base] = {"post": {"parameters": params}, "delete": {"parameters": params}}
            paths[base + "/{name}"] = {"put": {"parameters": params}, "patch": {"parameters": params}, "delete": {"parameters": params}}
        return {"paths": paths}

    async def csr_request(self, name):
        import base64

        obj = self._find("CertificateSigningRequest", name, None)
        if obj is None:
            raise _not_found("CertificateSigningRequest", name)
        return base64.b64decode(obj["spec"]["request"]).decode("utf-8")

    async def secret_value(self, namespace, name, key):
        import base64

        self.secret_reads.append((namespace, name, key))
        obj = self._find("Secret", name, namespace)
        if obj is None:
            raise _not_found("Secret", name)
        if key not in (obj.get("data") or {}):
            raise KeyError(f"Secret {namespace}/{name} has no key {key!r}")
        return base64.b64decode(obj["data"][key]).decode()



def replicaset(deployment="checkout", revision=1, image="registry.example/checkout:1.1", template_hash="5c8d7f6b4", namespace="shop", replicas=0):
    name = f"{deployment}-{template_hash}"
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": f"uid-{name}",
            "labels": {"app": deployment, "pod-template-hash": template_hash},
            "annotations": {"deployment.kubernetes.io/revision": str(revision)},
            "ownerReferences": [{"apiVersion": "apps/v1", "kind": "Deployment", "name": deployment, "uid": f"uid-deploy-{namespace}-{deployment}", "controller": True}],
        },
        "spec": {
            "replicas": replicas,
            "template": {
                "metadata": {"labels": {"app": deployment, "pod-template-hash": template_hash}},
                "spec": {
                    "containers": [
                        {
                            "name": "app",
                            "image": image,
                            "env": [{"name": "DB_PASSWORD", "value": CANARY}],
                            "resources": {"requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"cpu": "1", "memory": "2Gi"}},
                        }
                    ]
                },
            },
        },
        "status": {"replicas": replicas, "readyReplicas": replicas},
    }


def statefulset(name="db", namespace="shop", replicas=2, strategy="RollingUpdate", generation=3, labels=None, claim_templates=None):
    sts = _statefulset(name, namespace, replicas, strategy, generation, labels)
    if claim_templates:
        sts["spec"]["volumeClaimTemplates"] = [
            {"metadata": {"name": t}, "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": size}}, "storageClassName": "gp3"}}
            for t, size in claim_templates.items()
        ]
    return sts


def _statefulset(name, namespace, replicas, strategy, generation, labels):
    return {
        "kind": "StatefulSet",
        "metadata": {"name": name, "namespace": namespace, "uid": f"uid-{name}", "generation": generation, "labels": labels or {}},
        "spec": {
            "replicas": replicas,
            "serviceName": name,
            "selector": {"matchLabels": {"app": name}},
            "updateStrategy": {"type": strategy},
            "template": {"metadata": {"labels": {"app": name}}, "spec": {"containers": [{"name": "db", "image": "registry.example/db:16", "env": [{"name": "PW", "value": CANARY}]}]}},
        },
        "status": {
            "observedGeneration": generation, "replicas": replicas, "readyReplicas": replicas, "availableReplicas": replicas,
            "updatedReplicas": replicas, "currentRevision": "rev-1", "updateRevision": "rev-1",
        },
    }


def daemonset(name="agent", namespace="shop", desired=2, strategy="RollingUpdate", generation=4):
    return {
        "kind": "DaemonSet",
        "metadata": {"name": name, "namespace": namespace, "uid": f"uid-{name}", "generation": generation, "labels": {}},
        "spec": {
            "selector": {"matchLabels": {"app": name}},
            "updateStrategy": {"type": strategy, "rollingUpdate": {"maxUnavailable": 1}},
            "template": {"metadata": {"labels": {"app": name}}, "spec": {"containers": [{"name": "agent", "image": "registry.example/agent:3"}]}},
        },
        "status": {
            "observedGeneration": generation, "desiredNumberScheduled": desired, "currentNumberScheduled": desired,
            "numberReady": desired, "updatedNumberScheduled": desired, "numberAvailable": desired,
        },
    }


def owned_pod(name, owner_kind, owner, node="node-a", namespace="shop"):
    """A pod a StatefulSet or DaemonSet owns directly."""
    p = pod(name, namespace=namespace, app=owner, node=node, owner_kind=owner_kind)
    p["metadata"]["ownerReferences"] = [{"kind": owner_kind, "name": owner}]
    p["metadata"]["labels"] = {"app": owner}
    return p


def pod_metrics(name, namespace="shop", cpu="300m", memory="600Mi", container="app"):
    """A metrics.k8s.io PodMetrics object: one container's current usage."""
    return {
        "metadata": {"name": name, "namespace": namespace},
        "containers": [{"name": container, "usage": {"cpu": cpu, "memory": memory}}],
    }


def api_error(status: int, message: str, reason: str = "Error"):
    from kubernetes.client.exceptions import ApiException

    exc = ApiException(status=status, reason=reason)
    exc.body = json.dumps({"kind": "Status", "message": message, "reason": reason, "code": status})
    return exc


def _not_found(kind, name):
    return api_error(404, f"{kind} {name} not found", "NotFound")


def cronjob(name="report", namespace="shop", suspend=False, active=None, concurrency="Allow", starting_deadline=None, labels=None):
    spec = {
        "schedule": "0 2 * * *",
        "suspend": suspend,
        "concurrencyPolicy": concurrency,
        "jobTemplate": {
            "metadata": {"labels": {"team": "data"}},
            "spec": {
                "backoffLimit": 1,
                "template": {
                    "metadata": {"labels": {"app": name}},
                    "spec": {
                        "restartPolicy": "Never",
                        "containers": [{"name": "run", "image": "registry.example/report:5", "env": [{"name": "TOKEN", "value": CANARY}]}],
                    },
                },
            },
        },
    }
    if starting_deadline is not None:
        spec["startingDeadlineSeconds"] = starting_deadline
    return {
        "kind": "CronJob",
        "metadata": {"name": name, "namespace": namespace, "uid": f"uid-{name}", "generation": 2, "labels": labels or {}},
        "spec": spec,
        "status": {"active": [{"kind": "Job", "name": j} for j in active or []], "lastScheduleTime": iso(600)},
    }


def job_pod(name, job, namespace="shop"):
    """A pod of a Job (a CronJob's run)."""
    p = pod(name, namespace=namespace, app="report", owner_kind="Job")
    p["metadata"]["ownerReferences"] = [{"kind": "Job", "name": job}]
    p["metadata"]["labels"] = {"job-name": job}
    return p


def pvc(name, namespace="shop", size="10Gi", requested=None, storage_class="gp3", phase="Bound", labels=None, annotations=None,
        owners=None, managers=None, conditions=None, resize_status=None, uid=None):
    meta = {"name": name, "namespace": namespace, "uid": uid or f"uid-pvc-{name}", "labels": labels or {}, "annotations": annotations or {}}
    if owners:
        meta["ownerReferences"] = [{"kind": k, "name": n} for k, n in owners]
    if managers:
        meta["managedFields"] = [{"manager": m, "operation": "Apply"} for m in managers]
    status = {"phase": phase, "capacity": {"storage": size}}
    if conditions:
        status["conditions"] = [{"type": c, "status": "True"} for c in conditions]
    if resize_status:
        status["allocatedResourceStatuses"] = {"storage": resize_status}
    return {
        "kind": "PersistentVolumeClaim",
        "metadata": meta,
        "spec": {"accessModes": ["ReadWriteOnce"], "storageClassName": storage_class, "resources": {"requests": {"storage": requested or size}}},
        "status": status,
    }


def storageclass(name="gp3", expansion=True, provisioner="ebs.csi.aws.com"):
    return {"kind": "StorageClass", "metadata": {"name": name, "annotations": {}}, "provisioner": provisioner, "allowVolumeExpansion": expansion}


def _kind_name(kind) -> str:
    return kind if isinstance(kind, str) else kind.name


def _drop_nulls(obj) -> None:
    """A merge patch's null removes the key."""
    if isinstance(obj, dict):
        for key in [k for k, v in obj.items() if v is None]:
            del obj[key]
        for value in obj.values():
            _drop_nulls(value)
    elif isinstance(obj, list):
        for value in obj:
            _drop_nulls(value)


_ALL_VERBS = ["create", "delete", "deletecollection", "get", "list", "patch", "update", "watch"]


def api_resource(group, version, plural, kind, namespaced=True, subresources=(), short_names=(), verbs=None, preferred=True):
    """One discovery entry, in the shape `Kube.api_resources` returns."""
    return {
        "group": group, "version": version, "preferred": preferred, "plural": plural, "kind": kind, "singular": kind.lower(),
        "short_names": list(short_names), "namespaced": namespaced, "verbs": list(verbs or _ALL_VERBS),
        "subresources": {s: ["get", "patch", "update"] if s in ("status", "scale", "resize", "approval") else ["create", "get"] for s in subresources},
    }


API_RESOURCES = [
    api_resource("", "v1", "pods", "Pod", subresources=("log", "exec", "attach", "proxy", "eviction", "binding", "status", "resize", "ephemeralcontainers"), short_names=("po",)),
    api_resource("", "v1", "services", "Service", subresources=("proxy", "status"), short_names=("svc",)),
    api_resource("", "v1", "nodes", "Node", namespaced=False, subresources=("proxy", "status"), short_names=("no",)),
    api_resource("", "v1", "namespaces", "Namespace", namespaced=False, subresources=("status", "finalize"), short_names=("ns",)),
    api_resource("", "v1", "configmaps", "ConfigMap", short_names=("cm",)),
    api_resource("", "v1", "secrets", "Secret"),
    api_resource("", "v1", "serviceaccounts", "ServiceAccount", subresources=("token",), short_names=("sa",)),
    api_resource("", "v1", "persistentvolumeclaims", "PersistentVolumeClaim", subresources=("status",), short_names=("pvc",)),
    api_resource("", "v1", "persistentvolumes", "PersistentVolume", namespaced=False, short_names=("pv",)),
    api_resource("", "v1", "events", "Event", short_names=("ev",)),
    api_resource("events.k8s.io", "v1", "events", "Event", short_names=("ev",)),
    api_resource("apps", "v1", "deployments", "Deployment", subresources=("scale", "status"), short_names=("deploy",)),
    api_resource("apps", "v1", "statefulsets", "StatefulSet", subresources=("scale", "status"), short_names=("sts",)),
    api_resource("apps", "v1", "daemonsets", "DaemonSet", subresources=("status",), short_names=("ds",)),
    api_resource("apps", "v1", "replicasets", "ReplicaSet", subresources=("scale", "status"), short_names=("rs",)),
    api_resource("batch", "v1", "cronjobs", "CronJob", subresources=("status",), short_names=("cj",)),
    api_resource("batch", "v1", "jobs", "Job", subresources=("status",)),
    api_resource("rbac.authorization.k8s.io", "v1", "roles", "Role"),
    api_resource("rbac.authorization.k8s.io", "v1", "rolebindings", "RoleBinding"),
    api_resource("rbac.authorization.k8s.io", "v1", "clusterroles", "ClusterRole", namespaced=False),
    api_resource("rbac.authorization.k8s.io", "v1", "clusterrolebindings", "ClusterRoleBinding", namespaced=False),
    api_resource("apiextensions.k8s.io", "v1", "customresourcedefinitions", "CustomResourceDefinition", namespaced=False, subresources=("status",), short_names=("crd", "crds")),
    api_resource("certificates.k8s.io", "v1", "certificatesigningrequests", "CertificateSigningRequest", namespaced=False, subresources=("approval", "status"), short_names=("csr",)),
    api_resource("autoscaling", "v2", "horizontalpodautoscalers", "HorizontalPodAutoscaler", subresources=("status",), short_names=("hpa",)),
    api_resource("autoscaling", "v1", "horizontalpodautoscalers", "HorizontalPodAutoscaler", subresources=("status",), short_names=("hpa",), preferred=False),
    api_resource("keda.sh", "v1alpha1", "scaledobjects", "ScaledObject", subresources=("status",), short_names=("so",)),
    api_resource("cert-manager.io", "v1", "certificates", "Certificate", subresources=("status",), short_names=("cert",)),
    api_resource("metrics.k8s.io", "v1beta1", "pods", "PodMetrics", verbs=["get", "list"]),
]


# ---------------------------------------------------------------- Flux objects at the versions a cluster serves


FLUX_KIND_NAMES = ("HelmRelease", "Kustomization", "GitRepository", "HelmRepository", "HelmChart", "OCIRepository", "Bucket")
FLUX_API_RESOURCES = [
    api_resource("helm.toolkit.fluxcd.io", "v2", "helmreleases", "HelmRelease", subresources=("status",), short_names=("hr",)),
    api_resource("kustomize.toolkit.fluxcd.io", "v1", "kustomizations", "Kustomization", subresources=("status",), short_names=("ks",)),
    api_resource("source.toolkit.fluxcd.io", "v1", "gitrepositories", "GitRepository", subresources=("status",), short_names=("gitrepo",)),
    api_resource("source.toolkit.fluxcd.io", "v1", "helmrepositories", "HelmRepository", subresources=("status",), short_names=("helmrepo",)),
    api_resource("source.toolkit.fluxcd.io", "v1", "helmcharts", "HelmChart", subresources=("status",), short_names=("hc",)),
    api_resource("source.toolkit.fluxcd.io", "v1", "ocirepositories", "OCIRepository", subresources=("status",), short_names=("ocirepo",)),
    api_resource("source.toolkit.fluxcd.io", "v1", "buckets", "Bucket", subresources=("status",)),
]


def flux_condition(type_, status, message="", observed_generation=1):
    return {"type": type_, "status": status, "reason": {"True": "ReconciliationSucceeded", "False": "ReconciliationFailed"}.get(status, "Progressing"),
            "message": message, "observedGeneration": observed_generation, "lastTransitionTime": iso(5)}


def flux_object(kind, name, namespace="flux-apps", spec=None, status=None, labels=None):
    """A Flux object with a uid, generation 1 and a status as its controller leaves it after a successful reconcile."""
    return {
        "metadata": {"name": name, "namespace": namespace, "uid": f"uid-{kind.lower()}-{name}", "generation": 1,
                     "labels": dict(labels or {}), "annotations": {}},
        "spec": dict(spec or {}),
        "status": {"observedGeneration": 1, "lastHandledReconcileAt": "2026-12-01T00:00:00Z",
                   "conditions": [flux_condition("Ready", "True", "Applied revision: main@sha1:1111")], **(status or {})},
    }
