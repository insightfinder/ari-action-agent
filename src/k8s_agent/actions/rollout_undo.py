"""`rollout_undo`: put a Deployment's pod template back to an earlier revision, the way `kubectl rollout undo` does:
the template of that revision's ReplicaSet replaces the Deployment's (JSON patch, `replace /spec/template`), and the
controller rolls the pods to it.

- Proposed only when the request itself asks for a rollback (`policy.asks_rollout_undo`). The revision is the
  previous one, the number the request states (quoted, like every other value), a number of revisions back, or the
  newest earlier one that runs the version the request names; which, the request's words say, not the model.
- The proposal carries identifiers only (revisions, the ReplicaSet's name and uid) and the images, never the
  template: a template holds env values, and a proposal is published as an artifact. The patch is built from the
  ReplicaSet inside the write tools (`build_operations`), for the dry run and the write alike, and starts with
  JSON patch `test` steps of the Deployment's uid and revision, so a Deployment made again, or a rollout that
  lands between approval and write, makes the API refuse the patch instead of rolling back from a revision nobody
  approved.
- The proposal holds a keyed fingerprint of that template (`template_digest`, `views.template_digest`); a template
  edited since the proposal is refused at approval and again when the patch is built, so what is written is the
  template that was approved. Without the fingerprint key (TEMPORAL_PAYLOAD_ENCRYPTION_KEY) nothing is proposed.
- Rolling back changes the code that runs: a `high` risk. Only the pod template goes back; ConfigMaps, Secrets and
  data stay as they are, which the proposal says. When the earlier revision's pods mount or read Secrets,
  `touches_secrets` is set.
- Image automation and Helm upgrades roll forward again; the drift notice says how soon, the verifier reports
  `reverted` when it happens while watched, and the persistence hint names the images to pin in Git.
"""

import re

from common.capabilities_base import StepRefused

from ..stepkit import refusal
from ..tools import amounts, policy, views
from .base import DeploymentAction, Operation, artifact_int, extracted_int, run_scrubbed, template_literals

REVISION = "deployment.kubernetes.io/revision"
# JSON pointer for the revision annotation ("/" in a key is written "~1").
_REVISION_PATH = "/metadata/annotations/deployment.kubernetes.io~1revision"


def revision_of(obj: dict) -> int | None:
    value = obj.get("revision") if "revision" in obj else (obj.get("annotations") or {}).get(REVISION)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# "roll back to 1.4.2", "to version v1.4": an image version, not a revision number.
_VERSION_ASKED = re.compile(r"(?i)(?<!upgraded )(?<!updated )(?<!changed )(?<!bumped )(?<!moved )\bto\s+(?:the\s+)?(?:(?:image|version|release|tag)\s+)*(v?\d+(?:\.\d+)+[\w-]*(?:\.[\w-]+)*)(?![\w:/])")


def _images(template: dict | None) -> dict:
    return {c["name"]: c.get("image") for c in (template or {}).get("containers") or []}


def _resources(template: dict | None) -> dict:
    return {c["name"]: c.get("resources") or {} for c in (template or {}).get("containers") or []}


class RolloutUndo(DeploymentAction):
    name = "rollout_undo"
    prompt_line = (
        "roll the Deployment back to an earlier revision (like kubectl rollout undo): the previous revision, or "
        "the revision number the request states. Only when the request asks for a rollback."
    )
    not_asked = (
        "The request does not itself ask for a rollback, so none was proposed. To have one proposed, ask for it "
        "directly, e.g. \"roll back deployment {name} in namespace {namespace} to the previous revision\"."
    )

    # A rollback records no field owner or token of its own: a retry that found the Deployment at the earlier
    # revision could not tell this agent's rollback from someone else's, so a failure before the write is not retried.
    retry_before_write = False

    def accepts(self, prompt):
        return policy.asks_rollout_undo(prompt)

    async def load_state(self, ctx, target):
        dep = await ctx.tool("get_deployment")(target["namespace"], target["name"])
        sets = await ctx.tool("list_replicasets")(target["namespace"], target["name"], dep.get("label_selector") or dep.get("selector") or None)
        return {"deployment": dep, "workload": dep, "replicasets": sets}

    # ------------------------------------------------------------ plan

    def plan(self, ctx, state, change, env):
        dep = state["deployment"]
        ref = f"Deployment {dep['namespace']}/{dep['name']}"
        if dep.get("paused"):
            return None, refusal(f"{ref} is paused (spec.paused), so its controller would not roll out a rollback.")
        by_revision = {revision_of(rs): rs for rs in state.get("replicasets") or [] if revision_of(rs) is not None}
        current_revision = revision_of(dep)
        if current_revision is None or current_revision not in by_revision:
            return None, refusal(f"The current revision of {ref} could not be determined from its ReplicaSets; nothing was proposed.")
        available = sorted(r for r in by_revision if r != current_revision)

        older = [r for r in available if r < current_revision]
        named, back, version = amounts.revision_named(ctx.prompt), amounts.revisions_back(ctx.prompt), _VERSION_ASKED.search(ctx.prompt or "")
        wanted, quote = extracted_int(change.get("revision")), change.get("revision_quote")
        if back is not None or named is not None or not amounts.HAS_NUMBER.search(str(quote or "")):
            # The request's own words decide: a number the model gives for "the previous version", or for "2 revisions
            # back", is its own sum.
            wanted, quote = named, f"revision {named}"
        read_as = None
        if back is not None and named is None:
            if len(older) < back:
                return None, refusal(
                    f"{ref} keeps {len(older)} revision(s) older than the current one ({current_revision}), so it cannot go back {back}; "
                    f"revisions available: {', '.join(map(str, available)) or 'none'}.",
                    revisions=available,
                )
            to_revision = older[-back]
            read_as = f"The request asks to go back {back} revision(s): of the revisions kept before {current_revision} ({', '.join(map(str, older))}), that is {to_revision}."
        elif version and wanted is None and version.group(1) not in {policy.split_image(i or "")[1] for i in _images(dep.get("template")).values()}:
            running = [r for r in older if version.group(1) in {policy.split_image(i or "")[1] for i in _images(by_revision[r].get("template")).values()}]
            if not running:
                kept = "; ".join(f"{r}: {', '.join(str(i) for i in _images(by_revision[r].get('template')).values())}" for r in older)
                return None, refusal(f"No earlier revision of {ref} that is still kept runs version {version.group(1)}. Earlier revisions: {kept or 'none'}.", revisions=available)
            to_revision = running[-1]
            read_as = f"The request asks for version {version.group(1)}: revision {to_revision} is the newest earlier one that runs it."
        elif wanted is not None:
            if back is not None and (len(older) < back or older[-back] != wanted):
                return None, refusal(f"The request asks for revision {wanted} and for {back} revision(s) back, which is not the same one; name only the revision.", revisions=available)
            if named is None and not policy.quote_in_prompt(quote, ctx.prompt, wanted):
                return None, refusal("The request does not state the revision to roll back to explicitly enough to act on.")
            if wanted == current_revision:
                return None, refusal(f"{ref} already runs revision {wanted}; nothing to roll back.")
            if wanted not in by_revision:
                return None, refusal(
                    f"Revision {wanted} of {ref} is no longer kept (revisionHistoryLimit); revisions available: "
                    + (", ".join(map(str, available)) or "none"),
                    revisions=available,
                )
            to_revision = wanted
        else:
            if not older:
                return None, refusal(f"{ref} has no earlier revision to roll back to (current revision {current_revision}).")
            to_revision = older[-1]

        current, target = by_revision[current_revision], by_revision[to_revision]
        if not target.get("template_digest"):
            # Without its key the agent cannot tell at approval whether the template it would write changed.
            return None, refusal(
                "This agent cannot propose a rollback here: the key it fingerprints the earlier revision's template with "
                "(TEMPORAL_PAYLOAD_ENCRYPTION_KEY) is not set. Nothing was proposed."
            )
        now_images, then_images = _images(dep.get("template")), _images(target.get("template"))
        now_res, then_res = _resources(dep.get("template")), _resources(target.get("template"))
        rendered = []
        for container in sorted(set(now_images) | set(then_images)):
            obj = f"Deployment {dep['namespace']}/{dep['name']} container {container}"
            if now_images.get(container) != then_images.get(container):
                rendered.append({"object": obj, "field": "image", "from": now_images.get(container), "to": then_images.get(container)})
            for side in ("requests", "limits"):
                for resource in ("cpu", "memory"):
                    a = (now_res.get(container, {}).get(side) or {}).get(resource)
                    b = (then_res.get(container, {}).get(side) or {}).get(resource)
                    if a != b:
                        rendered.append({"object": obj, "field": f"resources.{side}.{resource}", "from": a, "to": b})
        image_text = ", ".join(f"{c} {then_images.get(c)}" for c in sorted(then_images) if then_images.get(c) != now_images.get(c))
        risks = [
            {
                "level": "high",
                "message": f"The code every pod runs goes back to revision {to_revision}"
                + (f" ({image_text})" if image_text else "")
                + ": whatever changed since then is undone in the running service.",
            }
        ]
        notes = [
            *([read_as] if read_as else []),
            (
                "Only the pod template goes back: ConfigMaps, Secrets, the replica count and everything else outside "
                f"the template keep their current values, and revision {to_revision} must still work with them and "
                "with the current data."
            )
        ]
        if not rendered:
            notes.append(
                "The two revisions differ only in fields this agent does not read (env, args, volumes and similar), "
                "so the difference cannot be shown here."
            )
            rendered = [
                {
                    "object": f"Deployment {dep['namespace']}/{dep['name']}",
                    "field": "spec.template",
                    "from": f"revision {current_revision}",
                    "to": f"revision {to_revision}",
                }
            ]
        action = {
            "action": "rollout_undo",
            "namespace": dep["namespace"],
            "deployment": dep["name"],
            "from_revision": current_revision,
            "to_revision": to_revision,
            "replicaset": target["name"],
            "replicaset_uid": target.get("uid"),
            # A keyed fingerprint of the template the write copies (the template itself never leaves the cluster).
            "template_digest": target["template_digest"],
            "images": then_images,
        }
        facts = {
            "before": {"revision": current_revision, "replicaset": current["name"], "images": now_images},
            "after": {"revision": to_revision, "replicaset": target["name"], "images": then_images},
            "scale_down": False,
            "high_replicas": False,
            "new_pods": 0,
            "rolls_pods": True,
            "roll_message": f"A rollback replaces every pod of this Deployment ({dep['replicas']}) with revision {to_revision}'s template.",
            "risks": risks,
            "notes": notes,
            "touches_secrets": bool(target.get("reads_secrets")),
            "changed_object": {"kind": "Deployment", "name": dep["name"], "labels": dep["labels"], "annotations": dep["annotations"]},
            "rendered_changes": rendered,
            "action_name": (
                f"Roll back {ref} from revision {current_revision} to {to_revision}" + (f" ({image_text})" if image_text else "")
            ),
        }
        return (action, facts), None

    # ------------------------------------------------------------ write

    def operations(self, action):
        raise ValueError("a rollback's patch is built from the ReplicaSet at write time (build_operations)")

    async def build_operations(self, kube, action):
        raw = await kube.get("ReplicaSet", action["replicaset"], action["namespace"])
        meta = raw.get("metadata") or {}
        if action.get("replicaset_uid") and meta.get("uid") != action["replicaset_uid"]:
            raise ValueError(f"ReplicaSet {action['replicaset']} was replaced since the proposal")
        live = (raw.get("spec") or {}).get("template") or {}
        if not live:
            raise ValueError(f"ReplicaSet {action['replicaset']} has no pod template")
        if views.template_digest(live) != action.get("template_digest"):
            raise StepRefused(
                f"the pod template of ReplicaSet {action['replicaset']} (revision {artifact_int(action.get('to_revision'))}) changed "
                "since the proposal, so it was not rolled back to. Nothing was changed."
            )
        # The hash label is the ReplicaSet's own; the Deployment controller adds it back, as kubectl does.
        template = views.rollback_template(live)
        return [
            Operation(
                verb="patch",
                kind="Deployment",
                resource="Deployment",
                name=action["deployment"],
                namespace=action.get("namespace"),
                body=[
                    *([{"op": "test", "path": "/metadata/uid", "value": action["uid"]}] if action.get("uid") else []),
                    {"op": "test", "path": _REVISION_PATH, "value": str(artifact_int(action["from_revision"]))},
                    {"op": "replace", "path": "/spec/template", "value": template},
                ],
                patch_type="json",
            )
        ]

    async def execute(self, action, kube, dry_run, run_operation):
        """The patch carries the earlier revision's whole template, env values included: an API error about it is
        passed on with those values scrubbed out (`run_scrubbed`)."""
        ops = await self.build_operations(kube, action)
        template = next((step["value"] for step in ops[0].body if step.get("path") == "/spec/template"), {})
        return await run_scrubbed(self, action, kube, dry_run, run_operation, ops, template_literals(template.get("spec")))

    def summarize(self, op, raw, action):
        containers = (((raw.get("spec") or {}).get("template") or {}).get("spec") or {}).get("containers") or []
        return {**super().summarize(op, raw, action), "images": {c.get("name"): c.get("image") for c in containers}}

    def patch_action(self, proposal):
        return {
            **{k: proposal.get(k) for k in ("action", "namespace", "deployment", "replicaset", "replicaset_uid", "template_digest")},
            "from_revision": artifact_int(proposal["from_revision"]),
            "to_revision": artifact_int(proposal["to_revision"]),
            "images": dict(proposal.get("images") or {}),
            "uid": (proposal.get("snapshot") or {}).get("deployment_uid"),
        }

    # ------------------------------------------------------------ approval-time checks

    def snapshot(self, state):
        dep = state["deployment"]
        return {"deployment_uid": dep.get("uid"), "revision": revision_of(dep)}

    def drift(self, proposal, state):
        dep, snapshot = state["deployment"], proposal["snapshot"]
        changes = []
        if snapshot.get("deployment_uid") and dep.get("uid") != snapshot.get("deployment_uid"):
            changes.append(f"Deployment {dep['name']} was deleted and created again")
        then, now = artifact_int(snapshot.get("revision")), revision_of(dep)
        if now != then:
            changes.append(f"it rolled out again since the proposal (revision {then} -> {now})")
        target = next((rs for rs in state.get("replicasets") or [] if rs.get("name") == proposal.get("replicaset")), None)
        if target is None or (proposal.get("replicaset_uid") and target.get("uid") != proposal.get("replicaset_uid")):
            changes.append(f"revision {artifact_int(proposal.get('to_revision'))}'s ReplicaSet {proposal.get('replicaset')} is gone")
        elif target.get("template_digest") != proposal.get("template_digest"):
            changes.append(f"the pod template of revision {artifact_int(proposal.get('to_revision'))}'s ReplicaSet {proposal.get('replicaset')} changed")
        if dep.get("paused"):
            changes.append("it is paused now")
        return changes

    def at_target(self, action, state):
        """Rolled back: the approved ReplicaSet is the Deployment's current revision (the controller gives it
        the next revision number when the template goes back to it)."""
        target = next((rs for rs in state.get("replicasets") or [] if rs.get("name") == action.get("replicaset")), None)
        return bool(target) and target.get("uid") == action.get("replicaset_uid") and revision_of(target) == revision_of(state["deployment"])

    def verify_target(self, action):
        return {"kind": "images", "images": action.get("images") or {}}

    def base_tier(self, facts):
        return "high"
