"""CronJob actions: `suspend_cronjob` and `resume_cronjob` set `spec.suspend` (a merge patch bound to the CronJob's
uid); `create_job_from_cronjob` runs it now, creating a Job from its `jobTemplate` the way `kubectl create job
--from=cronjob/<name>` does.

Each is proposed only when the request itself asks for it (`policy.asks_suspend_cronjob`, `asks_resume_cronjob`,
`asks_create_job_from_cronjob`), and only for a CronJob `find_workload` resolved.

- Suspend stops future scheduled runs; Jobs already running carry on. A suspended backup or cleanup stops silently,
  and nothing resumes it: a `high` risk. Resume lets the schedule fire again, and without `startingDeadlineSeconds`
  the CronJob controller starts a run at once for the most recent schedule missed while suspended (Kubernetes
  documents this); the proposal says so. Both change a field a chart or manifest usually sets, so a Helm upgrade
  or a reconcile puts the manifest's value back: the drift notice says how soon and the persistence hint names the
  field to change in Git.
- `create_job_from_cronjob`: the Job's name (`<cronjob>-manual-<5 characters>`) is fixed when the proposal is made and is part of
  what is approved, so a retried apply finds the Job and only verifies. The body is built from the live CronJob
  inside the write tools (`build_operations`), never carried in the proposal (a template holds env values), with
  an owner reference to the approved CronJob (its uid) and the `cronjob.kubernetes.io/instantiate: manual`
  annotation, as kubectl writes them. The template is read when the write runs, so the proposal holds a keyed
  fingerprint of it and an apply after the template changed is refused as drift. A run that started cannot be undone:
  `reversible` is false. The CronJob
  controller does not count a manual Job among its active runs (checked on test, 2026-11-25), so
  `concurrencyPolicy` does not hold a scheduled run back beside it: with a run already active it is a `high` risk.
  Verified by the Job itself (`rollout.wait_job`): complete, failed, or started and still running.
"""

import copy
import secrets
import string

from common.capabilities_base import StepRefused

from ..stepkit import refusal
from ..tools import governance, policy, views
from .base import ActionSpec, Operation, run_scrubbed, template_literals, with_uid

INSTANTIATE = "cronjob.kubernetes.io/instantiate"
_SUFFIX_ALPHABET = string.ascii_lowercase + string.digits


def manual_job_name(cronjob: str) -> str:
    """`<cronjob>-manual-<5>`, within the 63 characters a Job's name may have (its pods carry it as a label value)."""
    suffix = "".join(secrets.choice(_SUFFIX_ALPHABET) for _ in range(5))
    return f"{cronjob[: 63 - len(governance.MANUAL_JOB_INFIX) - 5]}{governance.MANUAL_JOB_INFIX}{suffix}"


class _CronJobAction(ActionSpec):
    workload_kinds = ("CronJob",)
    target_kinds = ("CronJob",)

    async def load_state(self, ctx, target):
        return {"cronjob": await ctx.tool("get_cronjob_state")(target["namespace"], target["name"])}

    def target(self, action):
        return {"kind": "CronJob", "namespace": action.get("namespace"), "name": action.get("cronjob")}

    def changed_object(self, action, state):
        cj = state["cronjob"]
        return {"labels": cj.get("labels") or {}, "annotations": cj.get("annotations") or {}}

    def base_tier(self, facts):
        return facts.get("tier") or "medium"


class _SetSuspend(_CronJobAction):
    suspend: bool = True

    def plan(self, ctx, state, change, env):
        cj = state["cronjob"]
        ref = f"CronJob {cj['namespace']}/{cj['name']}"
        if bool(cj.get("suspend")) == self.suspend:
            return None, refusal(f"{ref} is {'already' if self.suspend else 'not'} suspended; nothing to change.")
        status = cj.get("status") or {}
        active = status.get("active_jobs") or []
        risks: list[dict] = []
        notes = [f"Schedule {cj.get('schedule')!r}" + (f" ({cj['time_zone']})" if cj.get("time_zone") else "") + "."]
        if self.suspend:
            risks.append(
                {
                    "level": "high",
                    "message": "Every scheduled run is skipped until the CronJob is resumed, and nothing resumes it "
                    "automatically: a backup, report or cleanup it runs stops silently.",
                }
            )
            if active:
                notes.append(f"Runs already active carry on; a suspend does not stop them: {', '.join(active)}.")
            action_name = f"Suspend {ref}"
        else:
            deadline = cj.get("starting_deadline_seconds")
            if deadline is None:
                risks.append(
                    {
                        "level": "medium",
                        "message": "The CronJob has no startingDeadlineSeconds: if a scheduled time passed while it was "
                        "suspended, resuming starts one run at once for the most recent one.",
                    }
                )
            else:
                notes.append(
                    f"startingDeadlineSeconds is {deadline}: a run missed while suspended starts at once only if its "
                    f"time was less than {deadline}s ago."
                )
            action_name = f"Resume {ref}"
        action = {"action": self.name, "namespace": cj["namespace"], "deployment": None, "cronjob": cj["name"], "suspend": self.suspend}
        facts = {
            "before": {"suspend": bool(cj.get("suspend"))},
            "after": {"suspend": self.suspend},
            "scale_down": False,
            "high_replicas": False,
            "new_pods": 0,
            "restart": False,
            "risks": risks,
            "notes": notes,
            "changed_object": {"kind": "CronJob", "name": cj["name"], "labels": cj.get("labels") or {}, "annotations": cj.get("annotations") or {}},
            "rendered_changes": [{"object": ref, "field": "suspend", "from": bool(cj.get("suspend")), "to": self.suspend}],
            "action_name": action_name,
        }
        return (action, facts), None

    def operations(self, action):
        return [
            Operation(
                verb="patch",
                kind="CronJob",
                resource="CronJob",
                name=action["cronjob"],
                namespace=action.get("namespace"),
                body=with_uid({"spec": {"suspend": bool(action["suspend"])}}, action.get("uid")),
                patch_type="merge",
            )
        ]

    def summarize(self, op, raw, action):
        return {**super().summarize(op, raw, action), "suspend": bool((raw.get("spec") or {}).get("suspend"))}

    def patch_action(self, proposal):
        return {
            **{k: proposal.get(k) for k in ("action", "namespace", "deployment", "cronjob")},
            "suspend": bool(proposal.get("suspend")),
            "uid": (proposal.get("snapshot") or {}).get("uid"),
        }

    def snapshot(self, state):
        cj = state["cronjob"]
        return {"uid": cj.get("uid"), "suspend": bool(cj.get("suspend"))}

    def drift(self, proposal, state):
        cj, snapshot = state["cronjob"], proposal["snapshot"]
        changes = []
        if snapshot.get("uid") and cj.get("uid") != snapshot.get("uid"):
            changes.append(f"CronJob {cj['name']} was deleted and created again")
        if bool(cj.get("suspend")) != bool(snapshot.get("suspend")):
            changes.append(f"it is {'suspended' if cj.get('suspend') else 'not suspended'} now")
        return changes

    def at_target(self, action, state):
        return bool(state["cronjob"].get("suspend")) == bool(action["suspend"])

    def written_fields(self, action, proposal):
        return {"kind": "CronJob", "namespace": action.get("namespace"), "name": action["cronjob"], "paths": [["f:spec", "f:suspend"]]}

    def verify_target(self, action):
        return {"kind": "suspend", "suspend": bool(action["suspend"])}

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        return await ctx.tool("wait_cronjob_suspend")(action["namespace"], action["cronjob"], bool(action["suspend"]), max_wait)


class SuspendCronJob(_SetSuspend):
    name = "suspend_cronjob"
    suspend = True
    prompt_line = "suspend the CronJob: no scheduled run starts until it is resumed. Only when the request asks for it."
    not_asked = (
        "The request does not itself ask to suspend the CronJob, so nothing was proposed. To have it proposed, ask "
        "for it directly, e.g. \"suspend cronjob {name} in namespace {namespace}\"."
    )

    def accepts(self, prompt):
        return policy.asks_suspend_cronjob(prompt)

    def base_tier(self, facts):
        return "high"


class ResumeCronJob(_SetSuspend):
    name = "resume_cronjob"
    suspend = False
    prompt_line = "resume a suspended CronJob so its schedule runs again. Only when the request asks for it."
    not_asked = (
        "The request does not itself ask to resume the CronJob, so nothing was proposed. To have it proposed, ask "
        "for it directly, e.g. \"resume cronjob {name} in namespace {namespace}\"."
    )

    def accepts(self, prompt):
        return policy.asks_resume_cronjob(prompt)


class CreateJobFromCronJob(_CronJobAction):
    name = "create_job_from_cronjob"
    verbs = ("create",)
    # A run that has started cannot be taken back.
    reversible = False
    prompt_line = (
        "run the CronJob now, outside its schedule: a Job from its job template (like kubectl create job "
        "--from=cronjob/<name>). Only when the request asks to run or trigger it now."
    )
    not_asked = (
        "The request does not itself ask to run the CronJob now, so nothing was proposed. To have it proposed, ask "
        "for it directly, e.g. \"run cronjob {name} in namespace {namespace} now\"."
    )

    def accepts(self, prompt):
        return policy.asks_create_job_from_cronjob(prompt)

    def plan(self, ctx, state, change, env):
        cj = state["cronjob"]
        ref = f"CronJob {cj['namespace']}/{cj['name']}"
        status = cj.get("status") or {}
        active = status.get("active_jobs") or []
        job = manual_job_name(cj["name"])
        risks: list[dict] = []
        notes = [
            f"Creates Job {cj['namespace']}/{job} from the CronJob's job template, owned by the CronJob (its history "
            "limits prune it like a scheduled run). The schedule is not changed."
        ]
        tier = "medium"
        if active:
            tier = "high"
            risks.append(
                {
                    "level": "high",
                    "message": f"A run is active now ({', '.join(active)}): this one runs beside it. The CronJob controller "
                    "does not count a manual Job, so concurrencyPolicy "
                    f"({cj.get('concurrency_policy')}) does not stop the two overlapping.",
                }
            )
        elif cj.get("concurrency_policy") in ("Forbid", "Replace"):
            notes.append(
                f"concurrencyPolicy is {cj.get('concurrency_policy')}, but the controller does not count a manual Job, so "
                "a scheduled run that falls due meanwhile starts beside it."
            )
        if cj.get("suspend"):
            risks.append({"level": "medium", "message": f"{ref} is suspended; this runs it anyway, once. The schedule stays suspended."})
        if cj.get("reads_secrets"):
            notes.append("The job's pods mount or read Secrets, as the scheduled runs do.")
        action = {
            "action": "create_job_from_cronjob",
            "namespace": cj["namespace"],
            "deployment": None,
            "cronjob": cj["name"],
            "cronjob_uid": cj.get("uid"),
            "job": job,
        }
        facts = {
            "before": {"active_jobs": active, "last_schedule_time": status.get("last_schedule_time")},
            "after": {"job": job},
            "scale_down": False,
            "high_replicas": False,
            "new_pods": 0,
            "restart": False,
            "tier": tier,
            "risks": risks,
            "notes": notes,
            "touches_secrets": bool(cj.get("reads_secrets")),
            "targets": [{"apiVersion": "batch/v1", "kind": "Job", "namespace": cj["namespace"], "name": job}],
            "categories": ["create:Job"],
            "changed_object": {"kind": "CronJob", "name": cj["name"], "labels": cj.get("labels") or {}, "annotations": cj.get("annotations") or {}},
            "rendered_changes": [],
            "nothing_to_persist": "Nothing to persist: a manual run changes no setting.",
            "action_name": f"Run {ref} now (Job {job})",
        }
        return (action, facts), None

    def operations(self, action):
        raise ValueError("a manual run's Job is built from the live CronJob at write time (build_operations)")

    async def build_operations(self, kube, action):
        raw = await kube.get("CronJob", action["cronjob"], action["namespace"])
        meta = raw.get("metadata") or {}
        if action.get("cronjob_uid") and meta.get("uid") != action["cronjob_uid"]:
            raise ValueError(f"CronJob {action['cronjob']} was deleted and created again since the proposal")
        live = (raw.get("spec") or {}).get("jobTemplate") or {}
        # The template read for the drift check can have changed since: the Job is made only from the one approved.
        if action.get("template_digest") and views.job_template_digest(live) != action["template_digest"]:
            raise StepRefused(f"the job template of CronJob {action['cronjob']} changed since the proposal, so no Job was made from it. Nothing was changed.")
        template = copy.deepcopy(live)
        template_meta = template.get("metadata") or {}
        body = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": action["job"],
                "namespace": action["namespace"],
                "labels": dict(template_meta.get("labels") or {}),
                "annotations": {**(template_meta.get("annotations") or {}), INSTANTIATE: "manual"},
                # As kubectl create job --from=cronjob writes it: the CronJob controls it, no blockOwnerDeletion.
                "ownerReferences": [
                    {"apiVersion": "batch/v1", "kind": "CronJob", "name": action["cronjob"], "uid": meta.get("uid"), "controller": True}
                ],
            },
            "spec": template.get("spec") or {},
        }
        return [Operation(verb="create", kind="Job", resource="Job", name=action["job"], namespace=action["namespace"], body=body)]

    async def execute(self, action, kube, dry_run, run_operation):
        """The Job carries the CronJob's template, env values included: an API error about it is passed on with
        those values scrubbed out (`run_scrubbed`)."""
        ops = await self.build_operations(kube, action)
        pod_spec = ((ops[0].body.get("spec") or {}).get("template") or {}).get("spec")
        return await run_scrubbed(self, action, kube, dry_run, run_operation, ops, template_literals(pod_spec))

    def summarize(self, op, raw, action):
        # Names only: the answer is the whole Job, template included.
        meta = raw.get("metadata") or {}
        return {"resource": "Job", "name": meta.get("name") or action.get("job"), "created": True}

    def patch_action(self, proposal):
        return {
            **{k: proposal.get(k) for k in ("action", "namespace", "deployment", "cronjob", "cronjob_uid", "job")},
            "template_digest": (proposal.get("snapshot") or {}).get("template_digest"),
        }

    async def load_apply_state(self, ctx, target, proposal):
        """At approval also the Job the proposal named: an earlier attempt of this step may have made it."""
        state = await self.load_state(ctx, target)
        state["job"] = await ctx.tool("get_job")(target["namespace"], proposal["job"]) if proposal.get("job") else None
        return state

    def snapshot(self, state):
        cj = state["cronjob"]
        return {"uid": cj.get("uid"), "generation": cj.get("generation"), "template_digest": cj.get("template_digest")}

    def drift(self, proposal, state):
        cj, snapshot = state["cronjob"], proposal["snapshot"]
        changes = []
        if snapshot.get("uid") and cj.get("uid") != snapshot.get("uid"):
            changes.append(f"CronJob {cj['name']} was deleted and created again")
        else:
            # The Job is built from the CronJob as it is when it runs: a template that changed since the proposal
            # was not rated or approved.
            if snapshot.get("template_digest"):
                if cj.get("template_digest") != snapshot["template_digest"]:
                    changes.append(f"the job template of CronJob {cj['name']} changed since the proposal")
            elif snapshot.get("generation") is not None and cj.get("generation") != snapshot["generation"]:
                changes.append(f"CronJob {cj['name']} changed since the proposal (generation {snapshot['generation']} -> {cj.get('generation')})")
        if state.get("job") is not None:
            # Only an earlier attempt of this step can have made a Job of this name (it was drawn at random when
            # the proposal was made); the first attempt treats it as someone else's.
            changes.append(f"Job {proposal.get('job')} already exists")
        return changes

    def at_target(self, action, state):
        job = state.get("job")
        return bool(job) and ((job.get("controller") or {}).get("uid") == action.get("cronjob_uid"))

    def verify_target(self, action):
        return {"kind": "job", "job": action["job"]}

    async def verify(self, ctx, action, proposal, before, applied_at, max_wait):
        return await ctx.tool("wait_job")(action["namespace"], action["job"], None, max_wait)

    def lifetime_notice(self, ownership, chain):
        return "Nothing to keep in Git: a manual run changes no setting. The Job stays until the CronJob's history limits or its ttlSecondsAfterFinished remove it."

    def lifetime_risk(self, ownership):
        return "info"
