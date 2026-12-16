"""Reads the request-level typed actions plan and verify with (`actions/request_level.py`): the objects a request
names, with what deleting or creating them reaches, and a bounded wait until deleted objects are gone.

Everything comes through the client's sanitized verbs (`client.clean`), and only summaries leave here: names,
uids, counts, finalizers, conditions, and the few fields each kind's risk is judged on (a volume's reclaim policy,
a role's rules, a certificate request's subject). Never a Secret's value or an object's spec as a whole.
"""

import asyncio
import time

from ..stepkit import cluster_message
from . import discovery, operations
from .client import api_status, get_client, safe_error
from .redact import bounded

# Per kind, how many objects are counted before "more" is said instead of a number.
MAX_COUNTED = 1000
# How many objects a selector may match for a request-level action to name them all.
MAX_MATCHED = operations.MAX_COLLECTION
POLL_SECONDS = 5
_CONCURRENT_LISTS = 8
# Groups whose list answers are not stored objects (metrics), or that serve a kind stored elsewhere (events).
_NOT_CONTENT_GROUPS = ("metrics.k8s.io", "events.k8s.io")
ADMISSION_KINDS = (
    "ValidatingWebhookConfiguration", "MutatingWebhookConfiguration", "ValidatingAdmissionPolicy",
    "ValidatingAdmissionPolicyBinding", "MutatingAdmissionPolicy", "MutatingAdmissionPolicyBinding",
)


def _kind_view(kind) -> dict:
    return {"name": kind.name, "apiVersion": kind.api_version, "group": kind.group, "version": kind.version, "plural": kind.plural,
            "namespaced": kind.namespaced, "verbs": list(kind.verbs)}


def _conditions(obj: dict) -> list[dict]:
    return [
        {k: (bounded(str(c[k]), 300) if k == "message" else c.get(k)) for k in ("type", "status", "reason", "message") if c.get(k) is not None}
        for c in ((obj.get("status") or {}).get("conditions") or [])[:12]
        if isinstance(c, dict)
    ]


def _summary(obj: dict) -> dict:
    meta = obj.get("metadata") or {}
    controller = next((o for o in meta.get("ownerReferences") or [] if isinstance(o, dict) and o.get("controller")), None)
    return {
        "name": meta.get("name"),
        "namespace": meta.get("namespace"),
        "uid": meta.get("uid"),
        "exists": True,
        "deleting": bool(meta.get("deletionTimestamp")),
        "finalizers": list(meta.get("finalizers") or []),
        "labels": meta.get("labels") or {},
        "annotations": meta.get("annotations") or {},
        "controller": {"kind": controller.get("kind"), "name": controller.get("name")} if controller else None,
        "conditions": _conditions(obj),
    }


async def _count(kube, kind, namespace=None, field_selector=None) -> dict:
    """How many objects match, without reading their content (`Kube.count`): exact, or MAX_COUNTED and `more`."""
    count, exact = await kube.count(kind, namespace, None, field_selector, max_items=MAX_COUNTED)
    return {"count": count, "more": not exact}


async def namespace_contents(kube, namespace: str) -> dict:
    """Every namespaced kind the API server lists that has objects in `namespace`, by kind and count: what deleting
    the namespace deletes with it. Kinds that could not be listed are named apart."""
    index = await discovery.index(kube)
    kinds = [
        r for r in index.resources
        if r["preferred"] and r["namespaced"] and "list" in r["verbs"] and r["group"] not in _NOT_CONTENT_GROUPS
    ]
    gate = asyncio.Semaphore(_CONCURRENT_LISTS)

    async def one(r):
        kind = index.kind(r["kind"], f"{r['group']}/{r['version']}" if r["group"] else r["version"])
        async with gate:
            try:
                return r, await _count(kube, kind, namespace), None
            except Exception as exc:  # noqa: BLE001 — reported as a kind that could not be counted
                return r, None, api_status(exc) or type(exc).__name__

    found, unreadable = [], []
    for r, counted, error in await asyncio.gather(*(one(r) for r in kinds)):
        api_version = f"{r['group']}/{r['version']}" if r["group"] else r["version"]
        if error is not None:
            unreadable.append({"kind": r["kind"], "apiVersion": api_version, "error": error})
        elif counted["count"]:
            found.append({"kind": r["kind"], "apiVersion": api_version, **counted})
    found.sort(key=lambda c: (-c["count"], c["kind"]))
    return {"contents": found, "unreadable": unreadable}


def _csr_subject(pem: str) -> dict:
    from cryptography import x509
    from cryptography.x509.oid import NameOID

    request = x509.load_pem_x509_csr(pem.encode("utf-8"))
    subject = request.subject
    out = {
        "common_name": [a.value for a in subject.get_attributes_for_oid(NameOID.COMMON_NAME)],
        "organizations": [a.value for a in subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)],
    }
    try:
        names = request.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        out["dns_names"] = names.get_values_for_type(x509.DNSName)
        out["ip_addresses"] = [str(ip) for ip in names.get_values_for_type(x509.IPAddress)]
        out["emails"] = names.get_values_for_type(x509.RFC822Name)
        out["uris"] = names.get_values_for_type(x509.UniformResourceIdentifier)
    except x509.ExtensionNotFound:
        pass
    return out


async def _facts(kube, kind_name: str, obj: dict, group: str | None = None) -> dict:
    """What deleting (or approving) this object reaches, for the kinds whose risk depends on more than the kind.
    `group`: the kind's API group as discovery serves it (an object from a list carries no apiVersion)."""
    meta, spec, status = obj.get("metadata") or {}, obj.get("spec") or {}, obj.get("status") or {}
    name, namespace = meta.get("name"), meta.get("namespace")
    if kind_name == "Namespace":
        return {"phase": status.get("phase"), **await namespace_contents(kube, name)}
    if kind_name == "PersistentVolumeClaim":
        facts = {"phase": status.get("phase"), "volume": spec.get("volumeName"), "storage_class": spec.get("storageClassName"),
                 "capacity": (status.get("capacity") or {}).get("storage")}
        if spec.get("volumeName"):
            try:
                pv = await kube.get_clean(await discovery.resolve(kube, "PersistentVolume", "v1"), spec["volumeName"])
                facts["reclaim_policy"] = (pv.get("spec") or {}).get("persistentVolumeReclaimPolicy")
            except Exception as exc:  # noqa: BLE001
                facts["reclaim_policy_error"] = safe_error(exc)
        pods = await kube.list_clean(await discovery.resolve(kube, "Pod", "v1"), namespace, max_items=MAX_COUNTED)
        facts["used_by"] = sorted(
            (p.get("metadata") or {}).get("name") for p in pods
            if any(((v.get("persistentVolumeClaim") or {}).get("claimName") == name) for v in (p.get("spec") or {}).get("volumes") or [])
        )
        # Only the first MAX_COUNTED pods were read: more may mount it.
        facts["used_by_more"] = bool(getattr(pods, "incomplete", False))
        return facts
    if kind_name == "PersistentVolume":
        claim = spec.get("claimRef") or {}
        return {"phase": status.get("phase"), "reclaim_policy": spec.get("persistentVolumeReclaimPolicy"), "storage_class": spec.get("storageClassName"),
                "capacity": (spec.get("capacity") or {}).get("storage"),
                "claim": f"{claim.get('namespace')}/{claim.get('name')}" if claim.get("name") else None}
    if kind_name == "CustomResourceDefinition":
        names = spec.get("names") or {}
        served = [v.get("name") for v in spec.get("versions") or [] if v.get("served")]
        storage = next((v.get("name") for v in spec.get("versions") or [] if v.get("storage")), None)
        # Listed at a version the API server serves: the storage version may no longer be served.
        version = storage if storage in served else (served[0] if served else None)
        facts = {"group": spec.get("group"), "kind": names.get("kind"), "plural": names.get("plural"), "scope": spec.get("scope"), "versions": served}
        if version and spec.get("group") and names.get("plural"):
            from . import catalog

            custom = catalog.custom(spec["group"], version, names["plural"], names.get("kind") or names["plural"], spec.get("scope") == "Namespaced")
            try:
                items = await kube.list_clean(custom, None, max_items=MAX_COUNTED)
                facts.update(resources=len(items), more=bool(getattr(items, "incomplete", False)),
                             namespaces=len({(i.get("metadata") or {}).get("namespace") for i in items if (i.get("metadata") or {}).get("namespace")}))
            except Exception as exc:  # noqa: BLE001
                facts["resources_error"] = safe_error(exc)
        return facts
    if kind_name == "Node":
        pods = await _count(kube, await discovery.resolve(kube, "Pod", "v1"), None, field_selector=f"spec.nodeName={name}")
        return {"pods": pods["count"], "more": pods["more"], "unschedulable": bool(spec.get("unschedulable"))}
    if kind_name in ("Role", "ClusterRole"):
        bindings, more = [], False
        for binding_kind in (("RoleBinding", "ClusterRoleBinding") if kind_name == "ClusterRole" else ("RoleBinding",)):
            kind = await discovery.resolve(kube, binding_kind, "rbac.authorization.k8s.io/v1")
            items = await kube.list_clean(kind, namespace if kind_name == "Role" else None, max_items=MAX_COUNTED)
            more = more or bool(getattr(items, "incomplete", False))
            bindings += [f"{binding_kind} {(i.get('metadata') or {}).get('namespace') + '/' if (i.get('metadata') or {}).get('namespace') else ''}{(i.get('metadata') or {}).get('name')}"
                         for i in items if (i.get("roleRef") or {}).get("kind") == kind_name and (i.get("roleRef") or {}).get("name") == name]
        return {"rules": obj.get("rules") or [], "aggregation": bool(obj.get("aggregationRule")), "bound_by": bindings, "bound_by_more": more}
    if kind_name in ("RoleBinding", "ClusterRoleBinding"):
        return {"role_ref": obj.get("roleRef") or {}, "subjects": obj.get("subjects") or []}
    if kind_name in ADMISSION_KINDS:
        hooks = obj.get("webhooks") or []
        return {"webhooks": [{"name": h.get("name"), "failure_policy": h.get("failurePolicy")} for h in hooks[:20]],
                "policy": spec.get("policyName"), "failure_policy": spec.get("failurePolicy")}
    if kind_name == "APIService":
        service = spec.get("service") or {}
        return {"group": spec.get("group"), "version": spec.get("version"),
                "service": f"{service.get('namespace')}/{service.get('name')}" if service.get("name") else "local (served by the API server itself)"}
    if kind_name == "StorageClass":
        claims = await kube.list_clean(await discovery.resolve(kube, "PersistentVolumeClaim", "v1"), None, max_items=MAX_COUNTED)
        default = (meta.get("annotations") or {}).get("storageclass.kubernetes.io/is-default-class") == "true"
        return {"provisioner": obj.get("provisioner"), "reclaim_policy": obj.get("reclaimPolicy"), "default": default,
                "claims": sum(1 for c in claims if (c.get("spec") or {}).get("storageClassName") == name), "claims_more": bool(getattr(claims, "incomplete", False))}
    if kind_name == "PriorityClass":
        pods = await kube.list_clean(await discovery.resolve(kube, "Pod", "v1"), None, max_items=MAX_COUNTED)
        return {"value": obj.get("value"), "global_default": bool(obj.get("globalDefault")),
                "pods": sum(1 for p in pods if (p.get("spec") or {}).get("priorityClassName") == name), "pods_more": bool(getattr(pods, "incomplete", False))}
    flux_group = group if group is not None else str(obj.get("apiVersion") or "").split("/")[0]
    if kind_name in ("Kustomization", "HelmRelease") and flux_group.endswith("toolkit.fluxcd.io"):
        from .flux import _inventory

        # What its controller does when it is deleted: a Kustomization garbage-collects its inventory as its
        # deletionPolicy says (MirrorPrune, the default, follows prune); a HelmRelease's release is uninstalled.
        return {"prune": bool(spec.get("prune")), "deletion_policy": spec.get("deletionPolicy") or "MirrorPrune",
                "suspend": bool(spec.get("suspend")), "target_namespace": spec.get("targetNamespace"), "inventory": _inventory(obj)}
    if kind_name == "StatefulSet" and flux_group in ("", "apps"):
        keep = spec.get("persistentVolumeClaimRetentionPolicy") or {}
        claims = [((t.get("metadata") or {}).get("name")) for t in spec.get("volumeClaimTemplates") or [] if isinstance(t, dict)]
        # whenDeleted: Delete makes the StatefulSet the owner of its claims, so they are garbage-collected with it.
        return {"claims_deleted": [c for c in claims if c] if keep.get("whenDeleted") == "Delete" else []}
    if kind_name == "CertificateSigningRequest":
        facts = {"signer": spec.get("signerName"), "username": spec.get("username"), "groups": spec.get("groups") or [],
                 "usages": spec.get("usages") or [], "expiration_seconds": spec.get("expirationSeconds"),
                 "issued": bool(status.get("certificate"))}
        try:
            facts["subject"] = _csr_subject(await kube.csr_request(name))
        except Exception as exc:  # noqa: BLE001 — said, and judged as a subject nobody could read
            facts["subject_error"] = f"the requested subject could not be read: {type(exc).__name__}"
        return facts
    return {}


async def inspect_objects(request: dict) -> dict:
    """The objects a request names, summarised. `request`: `kind` (a kind, plural or short name, optionally
    `<plural>.<group>`), `apiVersion`, `namespace`, and one of `names` (a list), `labelSelector` or `all`; `facts`
    (default true) adds what each object reaches (`_facts`). Answers `{"kind", "objects", "missing", "incomplete"}`,
    or `{"error"}` when the kind is not served."""
    kube = get_client()
    try:
        kind = await operations.resolve_kind(kube, str(request.get("kind") or ""), request.get("apiVersion") or None)
    except ValueError as exc:
        return {"error": str(exc)}
    namespace = request.get("namespace") if kind.namespaced else None
    out = {"kind": _kind_view(kind), "objects": [], "missing": [], "incomplete": False}
    if kind.namespaced and not namespace:
        return {**out, "error": f"{kind.name} is namespaced and no namespace was given"}
    found = []
    if request.get("names"):
        for name in request["names"]:
            try:
                found.append(await kube.get_clean(kind, name, namespace))
            except Exception as exc:  # noqa: BLE001
                if api_status(exc) != 404:
                    raise RuntimeError(f"reading {kind.name} {name} failed: {safe_error(exc)}") from None
                out["missing"].append(name)
    elif request.get("labelSelector") or request.get("all"):
        items = await kube.list_clean(kind, namespace, request.get("labelSelector") or None, None, max_items=MAX_MATCHED)
        found, out["incomplete"] = list(items), bool(getattr(items, "incomplete", False))
    for obj in found:
        summary = _summary(obj)
        if request.get("facts", True):
            summary["facts"] = await _facts(kube, kind.name, obj, kind.group)
        out["objects"].append(summary)
    return out


async def list_objects(request: dict) -> dict:
    """Every object of one kind a typed action's plan or check reads (the pods a selector would match, the
    autoscalers of a namespace), whole and sanitized: `kind`, `apiVersion`, `namespace`, `labelSelector`,
    `fieldSelector`. Paged by the client up to `MAX_MATCHED`; `incomplete` when more match, so a caller never takes
    part of a list for all of it. `{"items", "incomplete"}`, or `{"error"}` for a kind not served or an API answer of
    403 or 404. Not a read the model asks for: `kube_read` serves those, bounded for its prompt."""
    kube = get_client()
    try:
        kind = await operations.resolve_kind(kube, str(request.get("kind") or ""), request.get("apiVersion") or None)
    except ValueError as exc:
        return {"error": str(exc)}
    namespace = request.get("namespace") if kind.namespaced else None
    try:
        items = await kube.list_clean(kind, namespace, request.get("labelSelector") or None, request.get("fieldSelector") or None, max_items=MAX_MATCHED)
    except Exception as exc:  # noqa: BLE001 — a 4xx is the API's answer about this list
        status = api_status(exc)
        if status is not None and 400 <= status < 500:
            return {"error": f"HTTP {status}: {safe_error(exc)}"}
        raise
    return {"items": list(items), "incomplete": bool(getattr(items, "incomplete", False))}


async def wait_deleted(ops: list, max_wait: float, snapshot: dict | None = None) -> dict:
    """Until every target of the approved delete operations is gone (its approved uid no longer there), or
    `max_wait` seconds. What is left is reported with what holds it: finalizers and, for a namespace, the
    conditions that say which contents or finalizers keep it Terminating. A delete-collection is judged by the objects
    it was approved for (`snapshot`, the proposal's sealed one): new objects its selector matches now (the pods a
    controller makes in place of the deleted ones) are not left over."""
    kube = get_client()
    started = time.monotonic()
    deadline = started + max(0.0, float(max_wait))
    approved = {int(t.get("index", -1)): t for t in (snapshot or {}).get("targets") or []}
    while True:
        left = []
        for i, op in enumerate(ops):
            state, obj = await operations.observe(kube, op)
            uid = ((op.get("options") or {}).get("preconditions") or {}).get("uid")
            if op["verb"] == "deletecollection":
                was = approved.get(i) or {}
                if "matched" not in was:
                    if state.get("count"):
                        left.append({"target": operations.label(op), "state": f"{state['count']} object(s) still match"})
                    continue
                kept = {m.get("uid") for m in was.get("matched") or []}
                still = [m for m in state.get("matched") or [] if m.get("uid") in kept]
                if still:
                    left.append({"target": operations.label(op), "state": f"{len(still)} of the approved object(s) still there: "
                                 + ", ".join(str(m.get("name")) for m in still[:10])})
                elif (was.get("count") or 0) > len(kept) and state.get("count"):
                    # More were approved than are kept by uid: whether what matches now is left over cannot be told.
                    left.append({"target": operations.label(op), "state": "unconfirmed",
                                 "detail": f"{state['count']} object(s) match the selector now; only the first {len(kept)} of the {was.get('count')} approved can be told apart from new ones"})
                continue
            if not state.get("exists") or (uid and state.get("uid") != uid):
                continue
            entry = {"target": operations.label(op).split(" ", 1)[1], "state": "terminating" if state.get("deleting") else "present"}
            meta = (obj or {}).get("metadata") or {}
            if meta.get("finalizers"):
                entry["finalizers"] = list(meta["finalizers"])
            if ((obj or {}).get("spec") or {}).get("finalizers"):
                entry["namespace_finalizers"] = list(obj["spec"]["finalizers"])
            conditions = [c for c in _conditions(obj or {}) if c.get("status") == "True" or op["kind"] != "Namespace"]
            if conditions:
                # A condition's message is the cluster's own text: fenced as untrusted.
                entry["conditions"] = [{**c, **({"message": cluster_message(c["message"])} if c.get("message") else {})} for c in conditions]
            left.append(entry)
        waited = round(time.monotonic() - started)
        if not left:
            return {"status": "succeeded", "waited_seconds": waited}
        if all(e["state"] == "unconfirmed" for e in left):
            return {"status": "applied_unverified", "waited_seconds": waited, "left": left, "detail": "; ".join(e["detail"] for e in left) + "."}
        present = [e for e in left if e["state"] == "present"]
        if present:
            # Right after an accepted delete an object is gone or carries a deletionTimestamp: one that has neither
            # was not deleted (its delete failed or was not sent).
            return {"status": "partially_applied" if len(present) < len(ops) else "applied_unverified", "waited_seconds": waited, "left": left,
                    "detail": "Not deleted: " + ", ".join(e["target"] for e in present) + "."}
        if time.monotonic() >= deadline:
            held = "; ".join(
                f"{e['target']} is {e['state']}"
                + (f", held by finalizer(s) {', '.join(e['finalizers'])}" if e.get("finalizers") else "")
                + (f", namespace finalizer(s) {', '.join(e['namespace_finalizers'])}" if e.get("namespace_finalizers") else "")
                for e in left
            )
            return {"status": "in_progress", "waited_seconds": waited, "left": left,
                    "detail": f"Deleted, but not gone after {waited}s: {held}. A finalizer is removed by the controller that "
                              "added it once its cleanup is done; until then the object stays."}
        await asyncio.sleep(min(POLL_SECONDS, max(0.0, deadline - time.monotonic())))
