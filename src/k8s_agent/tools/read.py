"""Read-only cluster access. Every function returns whitelisted views
(`views.py`), never raw objects, so nothing a capability passes on can
carry a field this agent did not choose to read.

Reads retry a couple of times on transient failures (5xx, 429, transport
errors); writes never do (see `write.py`).
"""

import asyncio
import os
import re
import json
from datetime import datetime, timedelta, timezone

from kubernetes.client.exceptions import ApiException
from urllib3.exceptions import HTTPError as Urllib3Error

from . import capacity, carry, catalog, features, governance, ownership, persistence, views
from .client import CHART_SOURCES, FLUX_SOURCES, HELMRELEASE_KINDS, Listing, PodText, api_status, get_client, pod_secret_refs, safe_error
from .client import POD_TEXT_WITHHELD, scrub_text

_READ_ATTEMPTS = int(os.getenv("K8S_READ_ATTEMPTS", "3"))
# The crash evidence of a health report: a container's last lines. The whole log is a `logs` read.
_LOG_TAIL_LINES = 2000
_LOG_TAIL_CHARS = 64_000


async def _retry(fn):
    delay = 0.5
    for attempt in range(1, _READ_ATTEMPTS + 1):
        try:
            return await fn()
        except Exception as exc:  # noqa: BLE001 — classified below
            status = api_status(exc)
            transient = isinstance(exc, (Urllib3Error, ConnectionError, TimeoutError)) or status in (429, 500, 502, 503, 504)
            if not transient or attempt == _READ_ATTEMPTS:
                if isinstance(exc, ApiException):
                    # The client's error carries the API server's body as it is (it can echo object content); only
                    # its scrubbed text goes on, still an ApiException with its status, which callers branch on.
                    clean = ApiException(status=exc.status, reason=exc.reason)
                    clean.body = json.dumps({"message": safe_error(exc)})
                    raise clean from None
                raise
            await asyncio.sleep(delay)
            delay *= 2


async def relisted(listing):
    """What `listing()` (a whole listing) returns. One whose continue token expired on the way (HTTP 410: it took longer than
    the API server keeps the version it was listing) is read again from its start, once."""
    try:
        return await listing()
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) != 410:
            raise
    return await listing()


async def paged(page, start) -> bool:
    """Reads a list page by page, up to MAX_LISTED objects: `page(token)` reads one, and what `start()` returned, called anew
    for each reading of the list (`relisted`), takes its objects. Whether there are more than were read."""
    async def listing() -> bool:
        take, token, read = start(), None, 0
        while True:
            at = token
            items, token = await _retry(lambda: page(at))
            read += len(items)
            await take(items)
            if not token or read >= MAX_LISTED:
                return bool(token)

    return await relisted(listing)


def _selector(labels: dict | str | None) -> str | None:
    if isinstance(labels, str):
        return labels or None
    return ",".join(f"{k}={v}" for k, v in labels.items()) if labels else None


# The most objects one listing reads. Not a page size: every page is read up to here. It keeps a very large cluster from
# filling the worker's memory (512Mi in the chart); past it the listing says that it is not complete.
MAX_LISTED = 20_000


async def _list_dicts(kind: str, *, namespace=None, labels=None, fields=None) -> list[dict]:
    field_selector = ",".join(f"{k}={v}" for k, v in fields.items()) if fields else None
    return await _retry(lambda: relisted(lambda: get_client().list(kind, namespace, _selector(labels), field_selector)))


async def _list_reduced(kind: str, view, *, namespace=None, labels=None, fields=None) -> Listing:
    """Every object of a kind as `view` reduces it (None leaves one out), page by page, so that a long list is never held
    as it was sent. What a pod itself produced is scrubbed first (`_own_text_scrubbed`)."""
    field_selector = ",".join(f"{k}={v}" for k, v in fields.items()) if fields else None
    kube = get_client()
    text = PodText(kube) if kind in ("Pod", "Event") else None  # one for the whole answer
    out = Listing()

    def start():
        out.clear()

        async def take(raws) -> None:
            out.extend(v for r in (await text.objects(kind, raws) if text else raws) if (v := view(r)) is not None)

        return take

    out.incomplete = await paged(lambda token: kube.list_page(kind, namespace, _selector(labels), token, field_selector), start)
    return out


async def _get_dict(kind: str, name, namespace=None) -> dict:
    return await _retry(lambda: get_client().get(kind, name, namespace))


async def _own_text_scrubbed(kind: str, raws):
    """Pods and Events as they were read, with what a pod itself produced (termination and waiting messages, the
    messages of events about it) scrubbed of its Secrets' values, or withheld (`client.PodText`). Before any view is
    made of them: a view keeps those messages."""
    if kind not in ("Pod", "Event"):
        return raws
    scrubbed = await PodText(get_client()).objects(kind, list(raws))
    if isinstance(raws, Listing):
        out = Listing(scrubbed)
        out.incomplete = raws.incomplete
        return out
    return scrubbed


# ---------------------------------------------------------------- workloads


async def _list_names(kind: str, namespace=None) -> list[dict]:
    """`{namespace, name}` of every object of a kind, read as metadata only (`Kube.list_metadata`)."""
    raws = await _retry(lambda: relisted(lambda: get_client().list_metadata(kind, namespace)))
    return [{"namespace": r["metadata"].get("namespace"), "name": r["metadata"].get("name")} for r in raws]


async def list_deployments(namespace: str | None = None) -> list[dict]:
    return await _list_names("Deployment", namespace)


async def get_deployment(namespace: str, name: str) -> dict:
    try:
        return views.deployment_view(await _get_dict("Deployment", name, namespace))
    except Exception as exc:
        raise RuntimeError(f"could not read Deployment {namespace}/{name}: {safe_error(exc)}") from None


async def list_workloads(namespace: str | None = None) -> list[dict]:
    """`{kind, namespace, name}` of every Deployment, StatefulSet, DaemonSet and CronJob. Deployments must be
    readable; a list the ServiceAccount may not read (a chart older than 0.3.14) is left out."""
    async def others(kind: str) -> list[dict]:
        try:
            return [{"kind": kind, **w} for w in await _list_names(kind, namespace)]
        except Exception as exc:  # noqa: BLE001
            if api_status(exc) in (403, 404):
                return []
            raise

    # Four independent listings of names only, read at once.
    deployments, *rest = await asyncio.gather(list_deployments(namespace), *(others(k) for k in ("StatefulSet", "DaemonSet", "CronJob")))
    out = [{"kind": "Deployment", **d} for d in deployments]
    for listed in rest:
        out.extend(listed)
    return out


async def get_workload(kind: str, namespace: str, name: str) -> dict:
    """One Deployment, StatefulSet, DaemonSet or CronJob as its view."""
    if kind not in governance.RESOLVABLE_KINDS:
        raise ValueError(f"not a workload kind: {kind!r}")
    if kind == "Deployment":
        return await get_deployment(namespace, name)
    try:
        return catalog.get(kind).view(await _get_dict(kind, name, namespace))
    except Exception as exc:
        raise RuntimeError(f"could not read {kind} {namespace}/{name}: {safe_error(exc)}") from None


async def list_deployment_views(namespace: str | None = None, kind: str = "Deployment") -> list[dict]:
    """Every Deployment as its view, or every StatefulSet or DaemonSet (`kind`)."""
    if kind not in ("Deployment", "StatefulSet", "DaemonSet"):
        raise ValueError(f"not a Deployment, StatefulSet or DaemonSet: {kind!r}")
    return await _list_reduced(kind, catalog.get(kind).view, namespace=namespace)


def _same_extent(raws, items: list) -> Listing:
    """`items` (built from `raws`) marked incomplete when `raws` was."""
    out = Listing(items)
    out.incomplete = bool(getattr(raws, "incomplete", False))
    return out


async def list_pods(namespace: str | None = None, selector: dict | str | None = None, active_only: bool = False) -> list[dict]:
    def view(raw):
        pod = views.pod_view(raw)
        return None if active_only and pod.get("phase") in ("Succeeded", "Failed") else pod

    return await _list_reduced("Pod", view, namespace=namespace, labels=selector or None)


class ReadForbidden(RuntimeError):
    """The ServiceAccount may not read this kind (HTTP 403): reported as a gap, never as an empty result."""


class KindNotServed(RuntimeError):
    """The API server does not serve this kind (HTTP 404 on the list, e.g. KEDA or Flux not installed)."""


async def list_views(kind: str, namespace: str | None = None, label_selector: str | None = None) -> list[dict]:
    """Every object of a catalog kind, as its whitelisted view. A 403/404 becomes a typed error the caller
    reports as a gap, so a list the agent could not read is never shown as an empty one."""
    k = catalog.get(kind)
    try:
        out = await _list_reduced(kind, k.view, namespace=namespace if k.namespaced else None, labels=label_selector)
    except Exception as exc:  # noqa: BLE001
        status = api_status(exc)
        if status == 403:
            raise ReadForbidden(f"not allowed to list {kind} ({safe_error(exc)})") from None
        if status == 404:
            raise KindNotServed(f"this cluster does not serve {kind}") from None
        raise RuntimeError(f"could not list {kind}: {safe_error(exc)}") from None
    listed = Listing(out[:MAX_LISTED])
    listed.incomplete = out.incomplete or len(out) > MAX_LISTED
    return listed


async def namespace_names() -> list[str] | None:
    """Every namespace's name, or None when the ServiceAccount may not list namespaces. Read as metadata only."""
    try:
        return sorted(n["name"] for n in await _list_names("Namespace"))
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 403:
            return None
        raise RuntimeError(f"could not list Namespace: {safe_error(exc)}") from None


async def get_pod(namespace: str, name: str) -> dict | None:
    """The pod's view, or None when it no longer exists (replaced, evicted, scaled away)."""
    try:
        return views.pod_view((await _own_text_scrubbed("Pod", [await _get_dict("Pod", name, namespace)]))[0])
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read Pod {namespace}/{name}: {safe_error(exc)}") from None


async def get_replicaset_controller(namespace: str, name: str) -> dict | None:
    """`{kind, name}` of the controller that owns ReplicaSet `name` (its `controller: true` owner reference), or
    None when it has none or no longer exists. A pod's Deployment is read from here, not guessed from names: an
    Argo Rollout's ReplicaSets carry the same `<name>-<pod-template-hash>` names and labels."""
    try:
        raw = await _get_dict("ReplicaSet", name, namespace)
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read ReplicaSet {namespace}/{name}: {safe_error(exc)}") from None
    refs = (raw.get("metadata") or {}).get("ownerReferences") or []
    ref = next((r for r in refs if r.get("controller")), None)
    return {"kind": ref.get("kind"), "name": ref.get("name")} if ref else None


async def get_resize_support(node: str | None = None, kubelet_version: str | None = None, refresh: bool = False) -> dict:
    """Whether a pod on `node` can be resized in place (see `features.resize_support`): the API server serves
    `pods/resize` (live discovery) and the InPlacePodVerticalScaling gate is on both on the API server and on that
    node's kubelet, each read from the component's own metric and from the version only when the metric cannot be
    read. Anything unreadable counts as unsupported, with the reason. `refresh` (the approval-time check) ignores
    the cached gate readings."""
    return await features.resize_support(get_client(), node, kubelet_version, refresh, retry=_retry)


async def get_cluster_features(gate: str | None = None, refresh: bool = False, max_nodes: int | None = None) -> dict:
    """The cluster's feature map (see `features.capability_map`): the relevant features, or the one `gate` asked
    for, as the API server and (a sample of at most `max_nodes`) the kubelets report them. Read-only; nothing in it
    is a secret."""
    nodes_error = None
    try:
        nodes = await list_nodes()
    except Exception as exc:  # noqa: BLE001 — the API server's gates are still worth answering
        nodes, nodes_error = [], safe_error(exc)
    result = await features.capability_map(get_client(), nodes, gate, refresh, max_nodes)
    if nodes_error:
        result["sources"]["kubelet_metrics"]["nodes_unreadable"] = {"*": f"the node list could not be read: {nodes_error}"}
        result["summary"] = features.summary(result)
    return result


async def list_events(namespace: str | None = None, involved_name: str | None = None, since_minutes: int = 60) -> list[dict]:
    """Warning events, newest first. Events expire (an hour by default), so
    an empty list means "nothing recent was recorded", not "healthy"; `incomplete` when there are more than one listing reads."""
    fields = {"type": "Warning"}
    if involved_name:
        fields["involvedObject.name"] = involved_name
    events = await _list_reduced("Event", views.event_view, namespace=namespace, fields=fields)
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)

    def _when(e):
        try:
            return datetime.fromisoformat(str(e.get("last_seen")).replace("Z", "+00:00"))
        except ValueError:
            return datetime.min.replace(tzinfo=timezone.utc)

    recent = [e for e in events if _when(e) >= cutoff]
    return _same_extent(events, sorted(recent, key=_when, reverse=True))


# The kubelet's message when a probe restarts a container (checked on test, kubelet v1.36, 2026-11-27):
# "Container app failed startup probe, will be restarted". The same `Killing` reason (a Normal event) also
# marks an ordinary stop ("Stopping container app"), so only this wording counts.
_PROBE_KILL = re.compile(r"^Container (?P<container>\S+) failed (?P<probe>startup|liveness) probe, will be restarted")


async def list_probe_kills(namespace: str | None = None, since_minutes: int = 60) -> list[dict]:
    """Containers the kubelet restarted because a startup or liveness probe failed, from `Killing` events:
    `[{namespace, pod, container, probe, count, last_seen}]`, newest first. Events expire (an hour by default),
    so an empty list means none was recorded recently, not that none happened."""
    events = await _list_reduced("Event", views.event_view, namespace=namespace, fields={"reason": "Killing"})
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)
    out = []
    for event in events:
        match = _PROBE_KILL.match(str(event.get("message") or ""))
        involved = event.get("involved") or {}
        if not match or involved.get("kind") != "Pod":
            continue
        try:
            seen = datetime.fromisoformat(str(event.get("last_seen")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if seen < cutoff:
            continue
        out.append(
            {
                "namespace": involved.get("namespace"),
                "pod": involved.get("name"),
                "container": match.group("container"),
                "probe": match.group("probe"),
                "count": event.get("count") or 1,
                "last_seen": event.get("last_seen"),
            }
        )
    return _same_extent(events, sorted(out, key=lambda k: str(k["last_seen"]), reverse=True))


async def list_scheduling_events(namespace: str | None = None, since_minutes: int = 30, include_kube_system: bool = True) -> list[dict]:
    """Normal *and* Warning events relevant to scheduling (TriggeredScaleUp is
    a Normal event), plus Cluster Autoscaler's events in kube-system (unless
    `include_kube_system` is false: a caller reading several namespaces reads it once)."""
    wanted = {"TriggeredScaleUp", "NotTriggerScaleUp", "FailedScheduling", "FailedToScaleUpGroup", "FailedScaleUp", "ScaleUpFailed"}
    collected = []
    for ns in {namespace, "kube-system" if include_kube_system else None}:
        if ns is None:
            continue
        try:
            raws = await _list_dicts("Event", namespace=ns)
            raws = await _own_text_scrubbed("Event", [r for r in raws if r.get("reason") in wanted])
        except Exception:  # noqa: BLE001 — scheduling context is best-effort
            continue
        collected.extend(views.event_view(r) for r in raws)
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=since_minutes)
    out = []
    for e in collected:
        try:
            when = datetime.fromisoformat(str(e.get("last_seen")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when >= cutoff:
            out.append(e)
    return out


_LOG_UNAVAILABLE = "unable to retrieve container logs"


async def get_pod_log(namespace: str, pod: str, container: str | None = None, previous: bool = True, tail_lines: int | None = None) -> str | None:
    """The redacted, bounded tail of a container's log — by default the
    *previous* (crashed) container's, which is where a crash loop's cause is. `tail_lines`: how many lines (`_LOG_TAIL_LINES` when not given).

    Seen on the test cluster (2026-10-13): when the previous container's log
    file is already gone, the kubelet answers HTTP 200 with the text "unable
    to retrieve container logs for containerd://..." instead of an error,
    while the current container — terminated between restarts — still holds
    the crash output. That text is never returned as a log; the current
    container's log is tried instead.
    """

    async def fetch(prev: bool) -> str | None:
        try:
            text = await _retry(
                lambda: get_client().pod_log(namespace, pod, container, prev, tail_lines or _LOG_TAIL_LINES)
            )
        except Exception:  # noqa: BLE001 — a log tail is optional evidence
            return None
        if not text or text.strip().startswith(_LOG_UNAVAILABLE):
            return None
        return text

    # A container can print the Secrets it mounts. Their values are read first: the log is scrubbed of them
    # literally, and not read at all when they cannot all be read.
    literals, complete = await PodText(get_client()).values(namespace, pod)
    if not complete:
        return POD_TEXT_WITHHELD
    text = await fetch(previous)
    if text is None and previous:
        text = await fetch(False)
    if not text:
        return None
    text = await asyncio.to_thread(scrub_text, text, literals)
    return carry.shorten(text, _LOG_TAIL_CHARS, "a health report shows the end of a log")


async def get_pod_metrics(namespace: str | None = None) -> dict:
    """`{"usage": {"namespace/pod": {container: {cpu, memory}}}}` or a gap marker."""
    try:
        # The metrics API does not page: it answers with every pod, so none is left out here.
        raws = await _retry(lambda: get_client().list("PodMetrics", namespace, None, None, max_items=10**9))
    except Exception as exc:  # noqa: BLE001
        return {"gap": f"metrics.k8s.io unavailable: {safe_error(exc)}"}
    usage: dict = {}
    for raw in raws:
        meta = raw.get("metadata") or {}
        key = f"{meta.get('namespace')}/{meta.get('name')}"
        usage[key] = {
            c.get("name"): {k: str(v) for k, v in (c.get("usage") or {}).items() if k in ("cpu", "memory")}
            for c in raw.get("containers") or []
        }
    return {"usage": usage}


# ---------------------------------------------------------------- autoscalers


async def list_scaledobjects(namespace: str) -> list[dict]:
    try:
        return [views.scaledobject_view(r) for r in await _list_dicts("ScaledObject", namespace=namespace)]
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:  # KEDA not installed
            return []
        raise RuntimeError(f"could not list ScaledObjects in {namespace}: {safe_error(exc)}") from None


async def list_hpas(namespace: str) -> list[dict]:
    try:
        return [views.hpa_view(r) for r in await _list_dicts("HorizontalPodAutoscaler", namespace=namespace)]
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"could not list HPAs in {namespace}: {safe_error(exc)}") from None


async def find_autoscaler(namespace: str, deployment: str) -> dict | None:
    scaledobjects, hpas = await asyncio.gather(list_scaledobjects(namespace), list_hpas(namespace))
    return governance.find_autoscaler(deployment, scaledobjects, hpas)


# ---------------------------------------------------------------- capacity context


async def list_nodes() -> list[dict]:
    return [views.node_view(r) for r in await _list_dicts("Node")]


async def get_node(name: str) -> dict | None:
    """One node as its view, or None when there is no such node (Cluster Autoscaler removes nodes)."""
    try:
        return views.node_view(await _get_dict("Node", name))
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read node {name}: {safe_error(exc)}") from None


async def list_pods_on_node(node: str) -> list[dict]:
    """Every pod bound to `node` (field selector `spec.nodeName`), as views."""
    return [views.pod_view(r) for r in await _own_text_scrubbed("Pod", await _list_dicts("Pod", fields={"spec.nodeName": node}))]


async def get_ca_status() -> dict:
    try:
        raw = await _get_dict("ConfigMap", "cluster-autoscaler-status", "kube-system")
    except Exception as exc:  # noqa: BLE001
        return {"available": False, "reason": f"could not read cluster-autoscaler-status: {safe_error(exc)}"}
    return capacity.parse_ca_status((raw.get("data") or {}).get("status"))


async def list_pdbs(namespace: str) -> list[dict]:
    try:
        return [views.pdb_view(r) for r in await _list_dicts("PodDisruptionBudget", namespace=namespace)]
    except Exception:  # noqa: BLE001 — pre-flight context only
        return []


async def get_pvcs(namespace: str, names: list[str]) -> list[dict]:
    out = []
    for name in names:
        try:
            out.append(views.pvc_view(await _get_dict("PersistentVolumeClaim", name, namespace)))
        except Exception:  # noqa: BLE001
            out.append({"name": name, "access_modes": [], "unreadable": True})
    return out


async def list_pvcs(namespace: str | None = None) -> list[dict]:
    """`{namespace, name}` of every PVC (in `namespace`, or all). A list the ServiceAccount may not read is empty."""
    try:
        return await _list_names("PersistentVolumeClaim", namespace)
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) in (403, 404):
            return []
        raise


async def get_pvc(namespace: str, name: str) -> dict | None:
    """The PVC as `expand_pvc` judges it, or None when it does not exist."""
    try:
        return views.pvc_change_view(await _get_dict("PersistentVolumeClaim", name, namespace))
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read PersistentVolumeClaim {namespace}/{name}: {safe_error(exc)}") from None


async def get_field_owners(kind: str, namespace: str | None, name: str, paths: list[list[str]]) -> dict | None:
    """The field managers that own each of `paths` on this object (`ownership.owners`), in the same order, and
    the object's uid; None when the object does not exist. Only manager names leave here, never the fields."""
    try:
        raw = await _get_dict(kind, name, namespace)
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read {kind} {namespace}/{name}: {safe_error(exc)}") from None
    meta = raw.get("metadata") or {}
    managed = meta.get("managedFields") or []
    return {"uid": meta.get("uid"), "owners": [ownership.owners(managed, list(path)) for path in paths]}


async def get_storageclass(name: str | None) -> dict | None:
    """The StorageClass's view, or None when it is not named or does not exist."""
    if not name:
        return None
    try:
        return views.storageclass_view(await _get_dict("StorageClass", name))
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read StorageClass {name}: {safe_error(exc)}") from None


async def list_statefulsets(namespace: str) -> list[dict]:
    """Every StatefulSet in `namespace` as its view (volume claim templates included)."""
    return [catalog.get("StatefulSet").view(r) for r in await _list_dicts("StatefulSet", namespace=namespace)]


# ---------------------------------------------------------------- ownership chain


async def _get_first(classes, name, namespace) -> dict | None:
    last_exc = None
    for kind in classes:
        try:
            return await _get_dict(kind, name, namespace)
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if api_status(exc) == 404:
                continue
            raise
    if last_exc is not None and api_status(last_exc) == 404:
        return None
    return None


async def _add_chart_source(chart_source: dict) -> None:
    """Fill in the chart source's URL. Optional: a failure here is noted on
    the chart source and never breaks the chain."""
    classes = CHART_SOURCES.get(chart_source.get("kind"))
    if not classes or not chart_source.get("name"):
        return
    try:
        raw = await _get_first(classes, chart_source["name"], chart_source.get("namespace"))
    except Exception as exc:  # noqa: BLE001
        chart_source["read_error"] = safe_error(exc)
        return
    if raw is None:
        chart_source["read_error"] = "not found"
        return
    chart_source.update(persistence.chart_source_details(raw))


async def get_flux_chain(labels: dict, annotations: dict | None = None) -> dict:
    """Follow the changed object's ownership labels to the Flux source it is
    reconciled from. Every link is read from the cluster; on any failure the
    chain stops and says where (`broken_at`)."""
    ownership = governance.classify_ownership(labels, annotations)
    chain: dict = {"ownership": ownership, "helmrelease": None, "kustomization": None, "source": None, "broken_at": None}
    if ownership["class"] == "unowned":
        return chain

    kustomization_ref = None
    hr_ref = ownership.get("flux_helmrelease")
    if ownership["class"] == "helm" and not hr_ref:
        chain["broken_at"] = "Helm release is not managed by a Flux HelmRelease (no helm.toolkit.fluxcd.io labels)"
        return chain
    if hr_ref:
        try:
            raw = await _get_first(HELMRELEASE_KINDS, hr_ref["name"], hr_ref.get("namespace"))
        except Exception as exc:  # noqa: BLE001
            chain["broken_at"] = f"HelmRelease {hr_ref.get('namespace')}/{hr_ref['name']}: {safe_error(exc)}"
            return chain
        if raw is None:
            chain["broken_at"] = f"HelmRelease {hr_ref.get('namespace')}/{hr_ref['name']} not found"
            return chain
        history = [{"last_deployed": h.get("lastDeployed")} for h in (raw.get("status") or {}).get("history") or []]
        chain["helmrelease"] = persistence.helmrelease_summary(raw, governance.upgrade_activity(history))
        await _add_chart_source(chain["helmrelease"]["chart_source"])
        kustomization_ref = chain["helmrelease"]["kustomization_ref"]
        if not kustomization_ref.get("name"):
            chain["broken_at"] = "HelmRelease has no kustomize.toolkit.fluxcd.io labels (not applied by a Kustomization)"
            return chain
    else:
        kustomization_ref = ownership.get("flux_kustomization")

    try:
        raw = await _get_first(["Kustomization"], kustomization_ref["name"], kustomization_ref.get("namespace"))
    except Exception as exc:  # noqa: BLE001
        chain["broken_at"] = f"Kustomization {kustomization_ref.get('namespace')}/{kustomization_ref['name']}: {safe_error(exc)}"
        return chain
    if raw is None:
        chain["broken_at"] = f"Kustomization {kustomization_ref.get('namespace')}/{kustomization_ref['name']} not found"
        return chain
    chain["kustomization"] = persistence.kustomization_summary(raw)

    source_ref = chain["kustomization"]["source_ref"]
    classes = FLUX_SOURCES.get(source_ref.get("kind"))
    if not classes:
        chain["broken_at"] = f"unsupported Flux source kind {source_ref.get('kind')!r}"
        return chain
    try:
        raw = await _get_first(classes, source_ref["name"], source_ref.get("namespace"))
    except Exception as exc:  # noqa: BLE001
        chain["broken_at"] = f"{source_ref.get('kind')} {source_ref.get('namespace')}/{source_ref.get('name')}: {safe_error(exc)}"
        return chain
    if raw is None:
        chain["broken_at"] = f"{source_ref.get('kind')} {source_ref.get('namespace')}/{source_ref.get('name')} not found"
        return chain
    chain["source"] = persistence.source_summary(raw, source_ref.get("kind"))
    return chain


# ---------------------------------------------------------------- reads of the node, StatefulSet, rollback and CronJob actions
#
# Views with the few fields those actions decide on that the shared views do not carry (a node's uid, a pod's
# emptyDir volumes, a StatefulSet's controlling owner). Still whitelisted: nothing here copies env, args, volume
# definitions or any Secret.


def _controller_ref(raw: dict) -> dict | None:
    refs = (raw.get("metadata") or {}).get("ownerReferences") or []
    ref = next((r for r in refs if r.get("controller")), None)
    return {"kind": ref.get("kind"), "name": ref.get("name"), "uid": ref.get("uid")} if ref else None


async def get_node_state(name: str) -> dict | None:
    """One node as its view plus its uid (a node replaced under the same name is another node), or None when there
    is no such node."""
    try:
        raw = await _get_dict("Node", name)
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read node {name}: {safe_error(exc)}") from None
    return {**views.node_view(raw), "uid": (raw.get("metadata") or {}).get("uid")}


def node_pod_view(raw: dict) -> dict:
    """A pod view plus what a drain decides on: `mirror` (a static pod's mirror, which an eviction cannot move) and
    `empty_dir` (the names of its emptyDir volumes, whose data leaves with it)."""
    meta, spec = raw.get("metadata") or {}, raw.get("spec") or {}
    return {
        **views.pod_view(raw),
        "mirror": "kubernetes.io/config.mirror" in (meta.get("annotations") or {}),
        "empty_dir": [v.get("name") for v in spec.get("volumes") or [] if isinstance(v, dict) and "emptyDir" in v],
    }


async def list_node_pods(node: str) -> list[dict]:
    """Every pod bound to `node`, as `node_pod_view`s."""
    raws = await _own_text_scrubbed("Pod", await _list_dicts("Pod", fields={"spec.nodeName": node}))
    return _same_extent(raws, [node_pod_view(raw) for raw in raws])


async def get_statefulset(namespace: str, name: str) -> dict:
    """A StatefulSet's view plus what a scale decides on: its controlling owner (an operator's custom resource sets
    spec.replicas itself), its first ordinal and its PVC retention policy."""
    try:
        raw = await _get_dict("StatefulSet", name, namespace)
    except Exception as exc:
        raise RuntimeError(f"could not read StatefulSet {namespace}/{name}: {safe_error(exc)}") from None
    spec = raw.get("spec") or {}
    retention = spec.get("persistentVolumeClaimRetentionPolicy") or {}
    controller = _controller_ref(raw)
    return {
        **catalog.get("StatefulSet").view(raw),
        "controller": {"kind": controller["kind"], "name": controller["name"]} if controller else None,
        "ordinals_start": (spec.get("ordinals") or {}).get("start", 0),
        "pvc_retention": {"when_deleted": retention.get("whenDeleted", "Retain"), "when_scaled": retention.get("whenScaled", "Retain")},
    }


async def list_replicasets(namespace: str, deployment: str, selector: dict | str | None = None) -> list[dict]:
    """The ReplicaSets Deployment `deployment` controls (its revision history), as views. Controlled by its
    `controller: true` owner reference, not by a name match."""
    raws = await _list_dicts("ReplicaSet", namespace=namespace, labels=selector or None)
    out = []
    for raw in raws:
        ref = _controller_ref(raw)
        if ref and ref["kind"] == "Deployment" and ref["name"] == deployment:
            template_spec = ((raw.get("spec") or {}).get("template") or {}).get("spec") or {}
            # Whether that revision's pods mount or read a Secret (rolling back to it brings that back); names only here.
            out.append({**views.replicaset_view(raw), "reads_secrets": bool(pod_secret_refs(template_spec) or template_spec.get("imagePullSecrets"))})
    return out


async def find_workload_autoscaler(namespace: str, name: str, kind: str = "Deployment") -> dict | None:
    """The HPA or KEDA ScaledObject that scales the `kind` (Deployment or StatefulSet) named `name`, or None."""
    scaledobjects, hpas = await asyncio.gather(list_scaledobjects(namespace), list_hpas(namespace))
    return governance.find_autoscaler(name, scaledobjects, hpas, kind)


async def get_job(namespace: str, name: str) -> dict | None:
    """A Job's view plus the uid of its controlling owner (which CronJob made it), or None when it does not exist."""
    try:
        raw = await _get_dict("Job", name, namespace)
    except Exception as exc:  # noqa: BLE001
        if api_status(exc) == 404:
            return None
        raise RuntimeError(f"could not read Job {namespace}/{name}: {safe_error(exc)}") from None
    controller = _controller_ref(raw)
    return {**catalog.get("Job").view(raw), "controller": controller}


async def get_cronjob_state(namespace: str, name: str) -> dict:
    """A CronJob's view plus whether the pods of its runs mount or read a Secret (a run started now gets them)."""
    try:
        raw = await _get_dict("CronJob", name, namespace)
    except Exception as exc:
        raise RuntimeError(f"could not read CronJob {namespace}/{name}: {safe_error(exc)}") from None
    pod_spec = ((((raw.get("spec") or {}).get("jobTemplate") or {}).get("spec") or {}).get("template") or {}).get("spec") or {}
    template = (raw.get("spec") or {}).get("jobTemplate") or {}
    return {
        **catalog.get("CronJob").view(raw),
        "reads_secrets": bool(pod_secret_refs(pod_spec) or pod_spec.get("imagePullSecrets")),
        # With no digest key there is no fingerprint, and the generation stands in.
        "template_digest": views.job_template_digest(template),
    }

