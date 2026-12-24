"""`run`: create one pod (`kubectl run`).

The name, namespace, image, command, arguments, environment, labels, port and restart policy come from the request,
each as written; the environment takes the same forms as `set_env` (a literal, a Secret or ConfigMap key reference,
or a Secret's value copied in when it runs). What else a request states for the pod (limits, a ServiceAccount, a volume,
a node) is not dropped: it goes the generic way, as does one of these fields the model did not read. The pod is labelled `run=<name>` as kubectl labels it. A pod of that
name that exists already is a refusal. Nothing recreates a bare pod, which is said as a risk. The check after the
write waits for the pod to run (or complete) and names the reason when it cannot start.
"""

import re

from ..tools import policy
from . import planned
from .base import extracted_int
from .generators import _RESTART_POLICY, POD_FIELDS, _beyond, states_beyond
from .planned import NotCovered, PlannedAction, Refuse, stated, stated_word
from .set_template import parse_env

RESTART_POLICIES = ("Always", "OnFailure", "Never")
_RUN_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+run\b|\b(?:run|start|launch|create|spin\s+up)\s+(?:a\s+|an\s+|one\s+)?(?:new\s+|single\s+|temporary\s+|throwaway\s+|test\s+|debug\s+)?pod\b)"
        r"(?=[^\n]*(?:--image\b|\bimage\b))"
    ),
    re.compile(r"(?P<verb>(?:运行|启动|创建)(?:一个)?(?:临时的?)?(?:pod|容器组))(?=[^\n]*(?:镜像|image))"),
)


_UNHELD = _beyond(POD_FIELDS)
# The words of each field that is read, for one the request states and the model left out.
_READ_FIELDS = {
    "labels": _beyond(r"labels?|labell?ed"),
    "env": _beyond(r"env|environment\s+var(?:iable)?s?"),
    "port": _beyond(r"ports?\s*[=:]?\s*\d+"),
    "restart": _RESTART_POLICY,
}


class Run(PlannedAction):
    name = "run"
    verbs = ("create",)
    request_family = "run"
    prompt_line = "create a single pod from an image (kubectl run: name, image, command, args, env, labels, port, restart policy)."
    extract_fields = (
        '"namespace": "<namespace as written, or null>", "name": "<the pod\'s name as written>", "image": "<image exactly as written>", '
        '"command": ["<each word of the command as written>"] or null, "args": ["<each argument as written>"] or null, '
        '"env": [{"name": "<variable>", "value": "<literal as written, or null>", "secret": "<Secret name, or null>", '
        '"configmap": "<ConfigMap name, or null>", "key": "<key, or null>", "copy": <true only to copy the Secret value itself>}] or null, '
        '"labels": [{"key": "<label key>", "value": "<value>"}] or null, "port": <int or null>, '
        '"restart": "Always" | "OnFailure" | "Never" | null, '
    )

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_RUN_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        name, image = params.get("name"), params.get("image")
        if not planned.dns_label(name) or not stated(prompt, name):
            raise Refuse(f"The request does not name the pod {name!r} as written (a lower-case DNS label).")
        if not isinstance(image, str) or not policy.states_image(prompt, image):
            raise Refuse(f"The request does not state the image {image!r} as written.")
        commands = [" ".join(w for w in params.get(f) or [] if isinstance(w, str)) for f in ("command", "args") if isinstance(params.get(f), list)]
        if planned.every_namespace(prompt, commands):
            raise NotCovered("a pod in every namespace")
        namespace = await planned.request_namespace(ctx, params.get("namespace"), target.get("namespace"), names=[name], without=commands)
        if not namespace:
            raise Refuse(f"The request does not say which namespace pod {name} goes in.")
        beyond = states_beyond(prompt, _UNHELD, params) or next((w for f, words in _READ_FIELDS.items() if not params.get(f) and (w := states_beyond(prompt, words, params))), None)
        if beyond:
            raise NotCovered(beyond)
        container = {"name": name, "image": image}
        for field in ("command", "args"):
            words = params.get(field)
            if words:
                if not isinstance(words, list) or not all(isinstance(w, str) and w for w in words):
                    raise Refuse(f"The {field} was not understood.")
                missing = [w for w in words if not stated(prompt, w)]
                if missing:
                    raise Refuse(f"The request does not write the {field} {' '.join(words)} as given ({', '.join(missing)} is not in it).")
                container[field] = list(words)
        env, pairs = params.get("env") or [], params.get("labels") or []
        if not isinstance(env, list) or not isinstance(pairs, list):
            raise Refuse("The environment or the labels were not understood.")
        entries, secrets_read = parse_env(prompt, env, namespace)
        if any(e.get("$patch") for e in entries):
            raise Refuse("A new pod has no environment variable to remove.")
        if entries:
            container["env"] = entries
        port = extracted_int(params.get("port"))
        if params.get("port") is not None:
            if port is None or not 0 < port < 65536 or not stated(prompt, str(port)):
                raise Refuse(f"The request does not state the port {params.get('port')} as written.")
            container["ports"] = [{"containerPort": port}]
        labels = {"run": name}
        for pair in pairs:
            if not isinstance(pair, dict):
                raise Refuse("A label was not understood.")
            key, value = pair.get("key"), pair.get("value")
            if not planned.qualified_key(key) or not planned.label_value(str(value)) or not stated(prompt, f"{key}={value}"):
                raise Refuse(f"The request does not state the label {key}={value} as written.")
            labels[key] = str(value)
        restart = params.get("restart") or "Always"
        if restart not in RESTART_POLICIES or (params.get("restart") and not stated_word(prompt, restart)):
            raise Refuse(f"The request does not ask for the restart policy {restart} as written ({', '.join(RESTART_POLICIES)}).")
        if await planned.read(ctx, "Pod", namespace, name) is not None:
            raise Refuse(f"A pod named {name} already exists in namespace {namespace}.")
        risks = [{"level": "medium", "message": f"Pod {namespace}/{name} has no controller: nothing recreates it if it stops, is evicted or its node goes away."}]
        notes = []
        if (":" not in image.rsplit("/", 1)[-1] and "@" not in image) or image.endswith(":latest"):
            notes.append(f"Image {image} has no fixed tag: which build runs depends on when it is pulled.")
        for entry in entries:
            if isinstance(entry.get("value"), dict):
                risks.append({"level": "high", "message": f"{entry['name']} gets the Secret's value itself, written into the pod spec where anyone who can read the pod sees it."})
        body = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace, "labels": labels},
                "spec": {"containers": [container], "restartPolicy": restart}}
        return {
            "operations": [{"verb": "create", "apiVersion": "v1", "kind": "Pod", "namespace": namespace, "name": name, "body": body}],
            "action_name": f"run pod {namespace}/{name} from {image}",
            "before": {"pod": None},
            "after": {"pod": name, "image": image, "command": container.get("command"), "args": container.get("args"),
                      "env": [e["name"] for e in entries], "labels": labels, "restart": restart},
            "risks": risks,
            "notes": notes,
            "risk_tier": "medium",
            "touches_secrets": secrets_read,
            # The pod runs the command it was given; deleting it does not undo what it did.
            "reversible": False,
            "target": {"kind": "Pod", "namespace": namespace, "name": name},
            "check": {"namespace": namespace, "pod": name},
        }

    async def check(self, ctx, sealed: dict, verification: dict, deadline: float) -> dict | None:
        wanted = sealed.get("check") or {}
        return await planned.check_pod(ctx, wanted["namespace"], wanted["pod"], deadline)
