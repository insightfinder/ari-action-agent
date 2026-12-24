"""`debug`: a debugging container (`kubectl debug`), in one of three forms the request chooses:

- `ephemeral`: an ephemeral container added to a running pod (`pods/ephemeralcontainers`), optionally sharing the
  process namespace of one of its containers (`--target`). It cannot be removed: it stays until the pod is deleted.
  With a target it can read that container's processes, memory and environment, Secrets included.
- `node`: a pod on the node with the host's PID, IPC and network namespaces and the host's root filesystem mounted
  at /host (kubectl's default node profile). It reaches everything on the node: `critical`.
- `copy`: a copy of a pod under a new name (`--copy-to`), without its node and labels (so no Service or controller
  picks it up) and without its probes (so none restarts a container being looked at), with a debugging container added when the request gives an image. It runs with the original's
  ServiceAccount, Secrets and volumes. The copy is made from the pod as the agent reads it, so a pod whose spec holds a
  value the read does not show (a credential in an env value or a command) cannot be copied and is refused.

The image and command come from the request as written. The check after the write waits for the container or pod to
run and names the reason when it cannot start.
"""

import copy as copying
import re
import secrets

from ..tools import policy
from . import planned
from .planned import PlannedAction, Refuse, stated

MODES = ("ephemeral", "node", "copy")
_PROBES = ("livenessProbe", "readinessProbe", "startupProbe")
_DEBUG_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+debug\b|(?:^|[.;,!?]\s*|\b(?:please|can\s+you|could\s+you|to|and|then|let\s+me)\s+)debug\s+(?:the\s+)?(?:pod|node)\b"
        r"|\b(?:add|attach|start|run|inject)\s+(?:an?\s+)?(?:ephemeral|debug(?:ging)?)\s+container\b|\b(?:create|make)\s+(?:a\s+)?(?:debug\s+)?copy\s+of\s+(?:the\s+)?pod\b)"
    ),
    re.compile(r"(?P<verb>调试(?:容器|节点|pod)|(?:添加|注入)(?:一个)?(?:临时|调试)容器)"),
)


def _suffix() -> str:
    return secrets.token_hex(3)[:5]


class Debug(PlannedAction):
    name = "debug"
    verbs = ("patch", "create")
    request_family = "debug"
    prompt_line = "start a debugging container: an ephemeral container in a pod, a debugging pod on a node, or a copy of a pod (kubectl debug)."
    extract_fields = planned.OBJECT_FIELDS + (
        '"mode": "ephemeral" | "node" | "copy", "image": "<image exactly as written>", '
        '"container": "<the container to share processes with (--target), as written, or null>", '
        '"command": ["<each word of the command as written>"] or null, '
        '"copy_name": "<the copy\'s name only when the request names one, or null>", '
    )

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_DEBUG_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        mode = params.get("mode")
        if mode not in MODES:
            raise Refuse("The request does not say whether to add an ephemeral container to a pod, debug a node, or debug a copy of a pod.")
        image = params.get("image")
        if mode != "copy" or image:
            if not isinstance(image, str) or not policy.states_image(prompt, image):
                raise Refuse(f"The request does not state the debugging image {image!r} as written.")
        command = params.get("command") or None
        if command is not None:
            if not isinstance(command, list) or not all(isinstance(w, str) and w for w in command) or not all(stated(prompt, w) for w in command):
                raise Refuse("The request does not write the debugging command as given.")
        if mode == "node":
            return await self._node(ctx, target, params, image, command)
        pod, where = await planned.named_object(ctx, target, params, default_kind="Pod")
        if where["kind"] != "Pod":
            raise Refuse(f"A debugging container goes into a pod, not a {where['kind']}.")
        if mode == "ephemeral":
            return self._ephemeral(prompt, pod, where, params, image, command)
        return await self._copy(ctx, pod, where, params, image, command)

    def _ephemeral(self, prompt, pod, where, params, image, command) -> dict:
        what = planned.ref("Pod", where["namespace"], where["name"])
        if (pod.get("status") or {}).get("phase") != "Running":
            raise Refuse(f"{what} is not running ({(pod.get('status') or {}).get('phase')}): an ephemeral container starts only in a running pod.")
        names = [c.get("name") for c in (pod.get("spec") or {}).get("containers") or []]
        container = params.get("container") or self._target_written(prompt, names)
        if container and (container not in names or not stated(prompt, container)):
            raise Refuse(f"{what} has no container {container!r} the request names (it has: {', '.join(names)}).")
        name = f"debugger-{_suffix()}"
        ephemeral = {"name": name, "image": image, "stdin": True, "tty": True, "terminationMessagePolicy": "File"}
        if command:
            ephemeral["command"] = command
        if container:
            ephemeral["targetContainerName"] = container
        risks = [{"level": "high", "message": f"The ephemeral container cannot be removed: it stays in {what} until the pod is deleted."}]
        shared = bool((pod.get("spec") or {}).get("shareProcessNamespace"))
        if container:
            risks.append({"level": "high", "message": f"It shares the process namespace of container {container}: it can read its processes, memory and environment, Secrets included."})
        elif shared:
            risks.append({"level": "high", "message": f"The containers of {what} share one process namespace, so the new container can read their processes, memory and environment, Secrets included."})
        op = planned.operation(where, "patch", {"spec": {"ephemeralContainers": [ephemeral]}}, "strategic", subresource="ephemeralcontainers")
        return {
            "operations": [op],
            "action_name": f"debug {what} with ephemeral container {name} ({image})" + (f" targeting {container}" if container else ""),
            "before": {"ephemeral_containers": [c.get("name") for c in (pod.get("spec") or {}).get("ephemeralContainers") or []]},
            "after": {"ephemeral_container": name, "image": image, "target": container, "command": command},
            "risks": risks,
            "risk_tier": "high",
            "reversible": False,
            "touches_secrets": bool(container) or shared,
            "target": {"kind": "Pod", "namespace": where["namespace"], "name": where["name"]},
            "check": {"namespace": where["namespace"], "pod": where["name"], "ephemeral": name},
        }

    @staticmethod
    def _target_written(prompt: str, names: list[str]) -> str | None:
        """The pod's container the request says to share processes with ("--target=app", "targeting container app"), which the
        model did not read."""
        words = r"(?:--target[=\s]\s*|\btarget(?:ing|s)?\s+(?:the\s+)?(?:container\s+)?|\bprocess(?:es|\s+namespace)\s+(?:of|with)\s+(?:the\s+)?(?:container\s+)?)"
        found = [n for n in names if re.search(rf"(?i){words}[\"'`]?{re.escape(n)}(?![\w./-])", prompt or "")]
        return found[0] if len(found) == 1 else None

    async def _node(self, ctx, target, params, image, command) -> dict:
        _node, where = await planned.named_object(ctx, target, {**params, "namespace": None}, default_kind="Node")
        if where["kind"] != "Node":
            raise Refuse(f"Node debugging is for a node, not a {where['kind']}.")
        namespace = await planned.request_namespace(ctx, params.get("namespace"), names=[where["name"]], without=[" ".join(command or [])]) or "default"
        name = f"node-debugger-{where['name']}"[:56].rstrip("-.") + f"-{_suffix()}"
        container = {"name": "debugger", "image": image, "stdin": True, "tty": True, "volumeMounts": [{"name": "host-root", "mountPath": "/host"}]}
        if command:
            container["command"] = command
        body = {
            "apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace, "labels": {"app.kubernetes.io/name": "node-debugger"}},
            "spec": {"nodeName": where["name"], "hostPID": True, "hostIPC": True, "hostNetwork": True, "restartPolicy": "Never",
                     "tolerations": [{"operator": "Exists"}], "containers": [container],
                     "volumes": [{"name": "host-root", "hostPath": {"path": "/"}}]},
        }
        return {
            "operations": [{"verb": "create", "apiVersion": "v1", "kind": "Pod", "namespace": namespace, "name": name, "body": body}],
            "action_name": f"debug node {where['name']} with pod {namespace}/{name} ({image})",
            "before": {"pod": None},
            "after": {"pod": name, "node": where["name"], "image": image, "command": command, "host_root": "/host"},
            "risks": [{"level": "critical", "message": f"The debugging pod runs in node {where['name']}'s PID, IPC and network namespaces with the host's root filesystem at /host: it can read and change everything on the node, the kubelet's credentials included. Delete it when done."}],
            "risk_tier": "critical",
            "touches_secrets": True,
            # The pod runs on the node's own namespaces and files; deleting it does not undo what it did there.
            "reversible": False,
            "target": {"kind": "Node", "namespace": None, "name": where["name"]},
            "check": {"namespace": namespace, "pod": name},
        }

    async def _copy(self, ctx, pod, where, params, image, command) -> dict:
        prompt = ctx.prompt
        what = planned.ref("Pod", where["namespace"], where["name"])
        name = params.get("copy_name") or f"{where['name']}-debug"
        if params.get("copy_name") and not stated(prompt, name):
            raise Refuse(f"The request does not name the copy {name!r} as written.")
        if not planned.dns_subdomain(name) or len(name) > 63:
            raise Refuse(f"{name!r} cannot be a pod name; name the copy in the request.")
        if await planned.read(ctx, "Pod", where["namespace"], name) is not None:
            raise Refuse(f"A pod named {name} already exists in namespace {where['namespace']}.")
        spec = copying.deepcopy(pod.get("spec") or {})
        for field in ("nodeName", "ephemeralContainers"):
            spec.pop(field, None)
        # As `kubectl debug --copy-to` does: a failing probe would restart the container while it is being looked at.
        probed = [c.get("name") for c in [*(spec.get("containers") or []), *(spec.get("initContainers") or [])] if [c.pop(probe) for probe in _PROBES if probe in c]]
        if image:
            debugger = {"name": "debugger", "image": image, "stdin": True, "tty": True}
            if command:
                debugger["command"] = command
            spec["containers"] = [*(spec.get("containers") or []), debugger]
            spec["shareProcessNamespace"] = True
        body = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": where["namespace"]}, "spec": spec}
        risks = [{"level": "high", "message": f"The copy runs with {what}'s ServiceAccount, Secrets and volumes, and its own copy of the containers (with their side effects: a consumer of a queue consumes, a job runs)."}]
        return {
            "operations": [{"verb": "create", "apiVersion": "v1", "kind": "Pod", "namespace": where["namespace"], "name": name, "body": body}],
            "action_name": f"debug a copy of {what} as pod {name}" + (f" with {image}" if image else ""),
            "before": {"pod": None},
            "after": {"pod": name, "copy_of": where["name"], "image": image, "command": command, "labels": None},
            "risks": risks,
            "risk_tier": "high",
            # The copy runs the pod's containers and the debugging command; deleting it does not undo what they did.
            "reversible": False,
            "target": {"kind": "Pod", "namespace": where["namespace"], "name": where["name"]},
            "check": {"namespace": where["namespace"], "pod": name},
            "notes": ["The copy has no labels and no node, so no Service sends it traffic and no controller adopts it. Delete it when done.",
                      *([f"The liveness, readiness and startup probes of container(s) {', '.join(probed)} are left out of the copy, so none restarts it while you look."] if probed else [])],
        }

    async def check(self, ctx, sealed: dict, verification: dict, deadline: float) -> dict | None:
        wanted = sealed.get("check") or {}
        return await planned.check_pod(ctx, wanted["namespace"], wanted["pod"], deadline, wanted.get("ephemeral"))
