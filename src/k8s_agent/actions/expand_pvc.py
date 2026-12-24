"""`expand_pvc`: grow ONE PersistentVolumeClaim to a size the request names. Never shrinks, never deletes.

What makes the change impossible or undefined is refused; what only makes it risky is a risk on the proposal:

- Refused: the PVC does not exist, is being deleted, is not Bound or is already resizing; its StorageClass does not
  allow expansion; the size is not written in the request (a size to reach, or an amount to add to the capacity now,
  which the proposal shows as a sum and writes as the size it comes to) or is not larger than the capacity
  (a volume cannot be made smaller).
- A risk (`high`): the PVC is rendered and re-applied by Helm, Flux, Argo CD or kubectl apply (labels,
  annotations, field managers): its next upgrade or reconcile sets the smaller size from Git, which the API server
  rejects (`field can not be less than status.capacity`, seen on test), and the release stops deploying until Git
  catches up. The same for a PVC that no StatefulSet claim template created (whether something re-applies it is
  unknown), one with another owner, one of a StatefulSet an operator manages (it may reconcile the size too), a
  name that fits several StatefulSets' claim templates, and a size beyond max(2 x capacity, capacity + 50Gi) (a
  slipped digit). A PVC a StatefulSet's claim template created and nothing re-applies keeps a grown size (a Helm
  upgrade of its StatefulSet succeeded afterwards, on test).

Risk tier `high`: the disk cannot be made smaller again and costs more from then on. Verified from the PVC's
own status (`rollout.wait_pvc_expanded`): its capacity reaches the approved size.
"""

import math
import re

from ..stepkit import refusal
from ..tools import policy, quantities
from .base import ActionSpec, Operation

_GI = 2**30
GROWTH_FACTOR = 2
GROWTH_ALLOWANCE = 50 * _GI
# PVC conditions and resize states that mean a resize is already under way (or stuck).
_RESIZING_CONDITIONS = ("Resizing", "FileSystemResizePending", "ControllerResizeError", "NodeResizeError")


def _bytes(value) -> int | None:
    try:
        return quantities.memory_bytes(value) if value else None
    except (ValueError, ArithmeticError):
        return None


def _gib(num_bytes: int) -> str:
    gib = num_bytes / _GI
    return f"{gib:g}Gi" if gib == int(gib) else quantities.format_memory(num_bytes)


def _quantity(num_bytes: int) -> str:
    """Bytes as the shortest exact Kubernetes quantity (30Gi, 1536Mi, or plain bytes)."""
    for unit, factor in (("Ti", 2**40), ("Gi", _GI), ("Mi", 2**20), ("Ki", 2**10)):
        if num_bytes % factor == 0:
            return f"{num_bytes // factor}{unit}"
    return str(num_bytes)


def claim_template_matches(pvc: dict, statefulsets: list[dict]) -> list[tuple[dict, str, int]]:
    """Every `(statefulset, template, ordinal)` for which the PVC's name is `<template>-<statefulset>-<ordinal>`.
    Names can be read more than one way (template `data` of `a-b`, template `data-a` of `b`)."""
    found = []
    for sts in statefulsets:
        for template in sts.get("volume_claim_templates") or []:
            m = re.fullmatch(rf"{re.escape(template.get('name') or '')}-{re.escape(sts.get('name') or '')}-(\d+)", pvc.get("name") or "")
            if template.get("name") and m:
                found.append((sts, template["name"], int(m.group(1))))
    return found


def applier(pvc: dict) -> str | None:
    """What renders and re-applies this PVC (Helm, Flux, Argo CD), or None."""
    labels, annotations = pvc.get("applier_labels") or {}, pvc.get("applier_annotations") or {}
    if labels.get("helm.toolkit.fluxcd.io/name"):
        return f"Flux HelmRelease {labels.get('helm.toolkit.fluxcd.io/namespace') or pvc.get('namespace')}/{labels['helm.toolkit.fluxcd.io/name']}"
    if annotations.get("meta.helm.sh/release-name"):
        return f"Helm release {annotations['meta.helm.sh/release-name']}"
    if labels.get("kustomize.toolkit.fluxcd.io/name"):
        return f"Flux Kustomization {labels['kustomize.toolkit.fluxcd.io/name']}"
    if labels.get("argocd.argoproj.io/instance") or any(k.startswith("argocd.argoproj.io/") for k in annotations):
        return "Argo CD"
    if "kubectl.kubernetes.io/last-applied-configuration" in annotations:
        return "kubectl apply (a manifest applied as is; a StatefulSet's own PVCs never carry this)"
    if labels or annotations:
        return "a tool that marks it as managed (" + ", ".join(sorted({**labels, **annotations})) + ")"
    if pvc.get("applier_managers"):
        return "a tool that applies it (field managers " + ", ".join(pvc["applier_managers"]) + ")"
    return None


def rejected(pvc: dict) -> bool:
    """Whether the last resize of this PVC ended as infeasible: the storage or the node cannot do it, and it stays so
    until another size is asked for. Kubernetes then takes a smaller size than that one, above the volume's own."""
    return str(pvc.get("resize_status") or "").endswith("Infeasible")


def resizing(pvc: dict) -> str | None:
    """Why a resize of this PVC is already under way, or None."""
    capacity, requested, allocated = _bytes(pvc.get("capacity")), _bytes(pvc.get("requested")), _bytes(pvc.get("allocated"))
    if pvc.get("resize_status"):
        return f"resize state {pvc['resize_status']}"
    busy = [c for c in pvc.get("conditions") or [] if c in _RESIZING_CONDITIONS]
    if busy:
        return "condition " + ", ".join(busy)
    if capacity is not None and requested is not None and requested > capacity:
        return f"{pvc.get('requested')} is asked for but the volume has {pvc.get('capacity')}"
    if capacity is not None and allocated is not None and allocated > capacity:
        return f"{pvc.get('allocated')} is allocated but the volume has {pvc.get('capacity')}"
    return None


def risks_of_owner(state: dict, size: str | None = None) -> list[dict]:
    """The `high` risks of growing this PVC that come from who owns it and who re-applies it; empty when nothing
    re-applies its size and its StatefulSet's claim template made it."""
    pvc = state.get("pvc") or {}
    ref = f"PVC {pvc.get('namespace')}/{pvc.get('name')}"
    risks: list[dict] = []
    tool = applier(pvc)
    if tool:
        risks.append({"level": "high", "message": (
            f"{ref} is rendered and re-applied by {tool}. Grown here, its next upgrade or reconcile would try to set "
            "the smaller size from Git, which the API server rejects (field can not be less than status.capacity), "
            "and that release would stop deploying until Git is changed"
            + (f" to {size}" if size else "")
            + ". Its size is set in Git (the chart values or the manifest): change it there too."
        )})
    owner = state.get("owner")
    if state.get("ambiguous_owners"):
        risks.append({"level": "high", "message": (
            f"{ref}'s name fits the claim templates of several StatefulSets (" + ", ".join(state["ambiguous_owners"])
            + "), so which one it belongs to is not clear, and neither is whether something re-applies its size."
        )})
    elif owner is None:
        risks.append({"level": "high", "message": (
            f"{ref} was not created by a StatefulSet's volumeClaimTemplates, so it is not known whether something "
            "re-applies (or reverts) its size."
        )})
    if owner is not None:
        sts = owner["statefulset"]
        allowed_owners = {("StatefulSet", sts), ("Pod", f"{sts}-{owner['ordinal']}")}
        others = [o for o in pvc.get("owners") or [] if (o.get("kind"), o.get("name")) not in allowed_owners]
        if others:
            risks.append({"level": "high", "message": (
                f"{ref} is also owned by " + ", ".join(f"{o.get('kind')} {o.get('name')}" for o in others)
                + ", which may reconcile its size too."
            )})
        if owner.get("sts_owner"):
            risks.append({"level": "high", "message": (
                f"{ref} belongs to StatefulSet {sts}, which {owner['sts_owner']} manages; an operator may reconcile "
                "its PVCs' size too and revert or reject this change."
            )})
    return risks


class ExpandPvc(ActionSpec):
    name = "expand_pvc"
    # Never offered to the model for a workload: a PVC is resolved by its own name (`find_workload`).
    workload_kinds = ()
    target_kinds = ("PersistentVolumeClaim",)
    prompt_line = "grow a PVC to a larger size."
    not_asked = (
        "The request does not itself ask for a disk to be resized, so nothing was proposed. Ask for it directly, "
        "e.g. \"expand pvc {name} in namespace {namespace} to 20Gi\"."
    )
    rbac_rule = 'patch on "persistentvolumeclaims" (core API group; the oncallari chart grants it from 0.3.19)'
    # A volume is never made smaller.
    reversible = False

    async def load_state(self, ctx, target):
        pvc = await ctx.tool("get_pvc")(target["namespace"], target["name"])
        if pvc is None:
            return {"pvc": None}
        matches = claim_template_matches(pvc, await ctx.tool("list_statefulsets")(target["namespace"]))
        found = matches[0] if len(matches) == 1 else None
        owner = None
        if found:
            sts, template, ordinal = found
            sts_owner = sts.get("owner") or {}
            owner = {"statefulset": sts["name"], "template": template, "ordinal": ordinal, "replicas": sts.get("replicas"),
                     "sts_owner": f"{sts_owner['kind']} {sts_owner.get('name')}" if sts_owner.get("kind") else None,
                     "template_storage": next((t.get("storage") for t in sts.get("volume_claim_templates") or [] if t.get("name") == template), None)}
        return {
            "pvc": pvc,
            "owner": owner,
            "ambiguous_owners": [m[0]["name"] for m in matches] if len(matches) > 1 else [],
            "storage_class": await ctx.tool("get_storageclass")(pvc.get("storage_class")),
        }

    def target(self, action):
        return {"kind": "PersistentVolumeClaim", "namespace": action.get("namespace"), "name": action.get("pvc")}

    # ------------------------------------------------------------ plan

    def plan(self, ctx, state, change, env):
        pvc = state.get("pvc")
        if pvc is None:
            return None, refusal("The PVC does not exist; nothing was proposed.")
        ref = f"PVC {pvc['namespace']}/{pvc['name']}"
        if pvc.get("deleting"):
            return None, refusal(f"{ref} is being deleted; nothing was proposed.")
        if pvc.get("phase") != "Bound":
            return None, refusal(f"{ref} is {pvc.get('phase') or 'not bound'}, not Bound: there is no volume to grow yet.")
        sc = state.get("storage_class")
        if sc is None or not sc.get("allow_volume_expansion"):
            return None, refusal(
                f"StorageClass {pvc.get('storage_class') or '(none)'} of {ref} "
                + ("does not exist" if sc is None else "does not allow volume expansion")
                + ", so the volume cannot be grown in place. Nothing was proposed."
            )
        busy = None if rejected(pvc) else resizing(pvc)
        if busy:
            return None, refusal(f"A resize of {ref} is already under way ({busy}); ask again once it has finished.")
        # The PVC's own name is not where a size is read from ("pg-50g").
        words = re.sub(rf"(?i)(?<![\w-]){re.escape(str(pvc.get('name') or ''))}(?![\w-])", " ", ctx.prompt or "") if pvc.get("name") else ctx.prompt
        asked, problem = policy.requested_storage(words, _bytes(pvc.get("capacity")))
        if problem or asked is None:
            return None, refusal(f"{problem} Nothing was proposed for {ref} (now {pvc.get('capacity')}).")
        factor, capacity = asked["factor"], _bytes(pvc.get("capacity"))
        amount = None if factor else _bytes(asked["value"])
        if (amount is None and not factor) or capacity is None:
            return None, refusal(f"The size {asked['quote']!r} or the capacity of {ref} could not be read; nothing was proposed.")
        # An amount to add, or a factor, becomes the size to reach here, from the capacity now; the proposal shows the
        # sum and the write sets that size, so an approval never adds twice.
        computed = None
        if factor:
            target = math.ceil(capacity * factor / quantities.MI) * quantities.MI
            computed = f"{pvc.get('capacity')} x {float(factor):g}"
        elif asked["relative"]:
            target = max(0, capacity + (amount if asked["up"] else -amount))
            computed = f"{pvc.get('capacity')} {'+' if asked['up'] else '-'} {asked['value']}"
        else:
            target = amount
        size = _quantity(target) if computed else asked["value"]
        if target < capacity:
            return None, refusal(
                f"{ref} has {pvc.get('capacity')}; {size} is smaller, and a volume cannot be made smaller. Nothing was proposed."
            )
        if target == capacity:
            return None, refusal(f"{ref} already has {pvc.get('capacity')}; nothing to change.")
        pending = _bytes(pvc.get("requested"))
        if rejected(pvc) and pending is not None and target >= pending:
            return None, refusal(
                f"The last resize of {ref}, to {pvc.get('requested')}, was rejected as infeasible (resize state {pvc['resize_status']}) and does not "
                f"finish on its own: the storage or the node cannot give that size. Ask for a size above {pvc.get('capacity')} and below "
                f"{pvc.get('requested')}, or have the storage side fixed first (the PVC's events say what it answered). Nothing was proposed."
            )
        owner = state.get("owner")
        action = {
            "action": "expand_pvc",
            "namespace": pvc["namespace"],
            "pvc": pvc["name"],
            "pvc_uid": pvc.get("uid"),
            "storage": size,
            "workload_kind": "StatefulSet" if owner else None,
            "workload": owner["statefulset"] if owner else None,
            # The size asked for before, which the storage rejected: this one takes its place.
            **({"replaces_request": pvc.get("requested")} if rejected(pvc) else {}),
        }
        risks = [
            {
                "level": "high",
                "message": (
                    f"Permanent: {ref} cannot be made smaller again, and the larger volume costs more from now on "
                    f"({pvc.get('capacity')} -> {size})."
                ),
            }
        ]
        risks.extend(risks_of_owner(state, size))
        cap = max(capacity * GROWTH_FACTOR, capacity + GROWTH_ALLOWANCE)
        if target > cap:
            risks.append(
                {
                    "level": "high",
                    "message": (
                        f"{size} is more than a usual step for {ref}: twice its size or 50Gi more, whichever is larger, "
                        f"is {_gib(cap)} (now {pvc.get('capacity')}). Check the number for a slipped digit; the disk "
                        "cannot be made smaller again."
                    ),
                }
            )
        # The in-tree name still provisions EBS (migrated to the CSI driver); stg and prod keep a gp2 class with it.
        if (sc.get("provisioner") or "") in ("ebs.csi.aws.com", "kubernetes.io/aws-ebs"):
            risks.append(
                {
                    "level": "info",
                    "message": (
                        "AWS EBS: the new size is usable within seconds, but the volume can be changed again only once "
                        "this change has finished optimizing (minutes to many hours; longer for large volumes), and at "
                        "most four times in 24 hours. A resize asked for before then waits and is retried."
                    ),
                }
            )
        notes = [
            "Online expansion: pods keep running; the filesystem grows while mounted (or when the volume is next mounted).",
        ]
        if computed:
            notes.insert(0, f"The request says \"{asked['quote']}\": worked out from the capacity now, {computed} = {size}.")
        if rejected(pvc):
            notes.append(f"The last resize, to {pvc.get('requested')}, was rejected as infeasible ({pvc['resize_status']}); this smaller size replaces it.")
        if owner and owner.get("template_storage"):
            notes.append(
                f"StatefulSet {owner['statefulset']}'s claim template still asks for {owner['template_storage']}: a "
                "replica added later gets that size. The template cannot be changed on a running StatefulSet."
            )
        facts = {
            "before": {"storage": pvc.get("capacity")},
            "after": {"storage": size},
            "requested": {
                "storage": asked["quote"],
                **({"computed": f"{computed} = {size}"} if computed else {}),
            },
            "scale_down": False,
            "high_replicas": False,
            "new_pods": 0,
            "risks": risks,
            "notes": notes,
            "changed_object": {
                "kind": "PersistentVolumeClaim",
                "name": pvc["name"],
                "labels": pvc.get("labels") or {},
                "annotations": pvc.get("applier_annotations") or {},
            },
            **self._persistence(pvc, owner, size),
            "action_name": f"Grow {ref} from {pvc.get('capacity')} to {size}",
        }
        return (action, facts), None

    @staticmethod
    def _persistence(pvc: dict, owner: dict | None, size: str) -> dict:
        """The hint's input: a PVC something re-applies from Git lists its size as the field to change there; one
        nothing re-applies has nothing to persist."""
        if applier(pvc):
            return {"rendered_changes": [{
                "object": f"PersistentVolumeClaim {pvc['namespace']}/{pvc['name']}",
                "field": "spec.resources.requests.storage",
                "from": pvc.get("capacity"),
                "to": size,
            }]}
        if owner:
            reason = "Nothing to persist: nothing re-applies the size of a PVC that a StatefulSet's claim template created."
        else:
            reason = (
                "Nothing to persist that can be named: nothing in the cluster marks this PVC as rendered from Git. If "
                "a manifest outside the cluster sets its size, change it there too."
            )
        return {"rendered_changes": [], "nothing_to_persist": reason}

    # ------------------------------------------------------------ write

    def operations(self, action):
        return [
            Operation(
                verb="patch",
                kind="PersistentVolumeClaim",
                resource="PersistentVolumeClaim",
                name=action["pvc"],
                namespace=action.get("namespace"),
                # The uid ties the write to the approved PVC: one deleted and made again under the same name
                # answers 422 ("metadata.uid: field is immutable", checked on test) instead of being grown.
                body={"metadata": {"uid": action["pvc_uid"]}, "spec": {"resources": {"requests": {"storage": action["storage"]}}}},
                patch_type="merge",
            )
        ]

    def summarize(self, op, raw, action):
        spec = raw.get("spec") or {}
        return {
            "resource": op.resource,
            "name": (raw.get("metadata") or {}).get("name") or action.get("pvc"),
            "storage": ((spec.get("resources") or {}).get("requests") or {}).get("storage"),
        }

    def patch_action(self, proposal):
        fields = ("action", "namespace", "pvc", "pvc_uid", "storage", "workload_kind", "workload")
        return {**{k: proposal.get(k) for k in fields}, **({"replaces_request": proposal["replaces_request"]} if proposal.get("replaces_request") else {})}

    # ------------------------------------------------------------ approval-time checks

    def snapshot(self, state):
        pvc = state.get("pvc") or {}
        return {"pvc_uid": pvc.get("uid"), "requested": pvc.get("requested"), "capacity": pvc.get("capacity")}

    def drift(self, proposal, state):
        pvc = state.get("pvc")
        name = proposal.get("pvc")
        if pvc is None:
            return [f"PVC {name} no longer exists"]
        snapshot = proposal.get("snapshot") or {}
        if pvc.get("uid") != snapshot.get("pvc_uid"):
            return [f"PVC {name} was replaced (new uid)"]
        changes = []
        if pvc.get("deleting"):
            changes.append(f"PVC {name} is being deleted")
        if pvc.get("phase") != "Bound":
            changes.append(f"PVC {name} is {pvc.get('phase') or 'not bound'} now, not Bound")
        sc = state.get("storage_class")
        if sc is None or not sc.get("allow_volume_expansion"):
            changes.append(
                f"StorageClass {pvc.get('storage_class') or '(none)'} "
                + ("no longer exists" if sc is None else "no longer allows volume expansion")
            )
        if _bytes(pvc.get("requested")) != _bytes(snapshot.get("requested")):
            changes.append(f"its requested size changed from {snapshot.get('requested')} to {pvc.get('requested')}")
        return changes

    def at_target(self, action, state):
        pvc = state.get("pvc") or {}
        asked, target = _bytes(pvc.get("requested")), _bytes(action.get("storage"))
        if pvc.get("uid") != action.get("pvc_uid") or asked is None or target is None:
            return False
        # A rejected resize asked for more than this one does: only the approved size itself is this change.
        return asked == target if action.get("replaces_request") else asked >= target

    def written_fields(self, action, proposal):
        return {
            "kind": "PersistentVolumeClaim",
            "namespace": action.get("namespace"),
            "name": action["pvc"],
            "paths": [["f:spec", "f:resources", "f:requests", "f:storage"]],
        }

    def verify_target(self, action):
        return {"kind": "pvc_expanded", "pvc": action["pvc"], "storage": action["storage"]}

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        return await ctx.tool("wait_pvc_expanded")(action["namespace"], action["pvc"], action["pvc_uid"], action["storage"], max_wait)

    def base_tier(self, facts):
        return "high"

    def changed_object(self, action, state):
        pvc = state.get("pvc") or {}
        return {"labels": pvc.get("labels") or {}, "annotations": pvc.get("applier_annotations") or {}}

    def lifetime_notice(self, ownership, chain):
        if (ownership or {}).get("class") not in (None, "unowned"):
            return (
                "This PVC is rendered from Git: the new size lasts in the cluster (a volume is never made smaller), but "
                "its next Helm upgrade or Flux reconcile tries to set the smaller size from Git, which the API server "
                "rejects, until Git is changed to the new size."
            )
        return (
            "The new size stays in the cluster, and a volume is never made smaller. If a chart or manifest renders this "
            "PVC (see the risks), its size must be changed there too."
        )

    def lifetime_risk(self, ownership):
        return None
