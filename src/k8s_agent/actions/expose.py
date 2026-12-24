"""`expose`: create a Service for a workload, a pod or another Service (`kubectl expose`).

The Service selects what the workload's selector selects (its `matchLabels`; a selector with expressions cannot be a
Service's), a pod's labels, or another Service's selector. Its ports are the ones the request states, else every
port the pod template's containers declare. It takes the workload's name unless the request names it, and the type
the request names (ClusterIP otherwise): a LoadBalancer is reachable from outside the cluster and may create a cloud
load balancer (`high`), a NodePort opens the port on every node (`high`). The check after the write reads the
Service's EndpointSlices for a ready endpoint.
"""

import re

from ..tools import policy
from . import planned
from .base import extracted_int
from .planned import PlannedAction, Refuse, meta, nested, pod_spec_path, stated, stated_word

KINDS = ("Deployment", "StatefulSet", "DaemonSet", "ReplicaSet", "Pod", "Service")
TYPES = ("ClusterIP", "NodePort", "LoadBalancer")
# The labels a port and a target port are written beside ("--port=80 --target-port=8080").
_PORT_WORDS = ("port", "service port")
_TARGET_PORT_WORDS = ("target-port", "targetport", "target port", "targetPort", "container port", "container-port")
_EXPOSE_WORDS = (
    re.compile(
        r"(?i)(?P<verb>\bkubectl\s+expose\b|\bexpose\b|\b(?:create|add|make)\s+(?:an?\s+|the\s+)?(?:new\s+)?service\s+(?:for|in\s+front\s+of|that\s+exposes)\b"
        # "create a ClusterIP service on port 80 for deployment web", "add a service named web-svc in front of the web deployment"
        rf"|\b(?:create|add|make)\s+(?:an?\s+|the\s+)?(?:new\s+)?(?:(?:cluster\s*ip|node\s*port|load\s*balancer|internal|external)\s+)?service\b(?!\s+accounts?\b)"
        rf"(?={policy._IN}{{0,160}}\b(?:for|in\s+front\s+of|that\s+exposes|exposing|to\s+expose)\s+(?:the\s+)?(?:[\w.-]+\s+)?(?:deployment|deploy|statefulset|sts|daemonset|ds|replicaset|rs|pods?)\b)"
        # "make deployment web reachable inside the cluster as the service web-svc"
        r"|\bmake\b(?=[^\n]{0,80}\breachable\b[^\n]{0,60}\b(?:as|through|via)\s+(?:an?\s+|the\s+)?service\b))"
    ),
    re.compile(r"(?P<verb>暴露|(?:创建|添加)(?:一个)?(?:服务|service))"),
)


def _ports_of(containers: list[dict]) -> list[dict]:
    out = []
    for c in containers:
        for p in c.get("ports") or []:
            if isinstance(p.get("containerPort"), int):
                out.append({"port": p["containerPort"], "targetPort": p["containerPort"], "protocol": p.get("protocol") or "TCP",
                            **({"name": p["name"]} if p.get("name") else {})})
    return out


# Port numbers a request writes: "port 80", "ports 80, 443 and 8443", "80:8080", "targeting 8080", "to container port 8080".
# A number that counts what follows it ("and 3 replicas", ", 24 hours from now") is none.
_COUNTS = r"(?!\s+(?!(?:and|or|to|on|for|with|in|from|as|so|of|at|under|via|by|the|is|are|should|target\w*|forward\w*|map\w*|only|please|then|using|named|called|that|which|because|when)\b)[A-Za-z])"
_PORTS_WRITTEN = re.compile(
    r"(?i)(?:\bports?\s*(?:[=:]|\bis\b|\bto\b|\bnumbers?\b)?\s*|\btarget(?:ing|s)?\s+|\bforward(?:ing|s|ed)?\s+to\s+|->\s*|(?<![\w.:-])(?=\d+:\d))"
    r"(\d{1,5}(?:/(?:tcp|udp|sctp))?(?:\s*(?:,\s*and|,|and|&|:|->|to)\s*\d{1,5}(?:/(?:tcp|udp|sctp))?(?![\w.-])" + _COUNTS + r")*)(?![\w.-]*\w)"
)


def unread_ports(prompt: str, read) -> list[int]:
    """The port numbers the request writes that are not among those `read`; one it speaks of ("clients of the old port 9090",
    "it was on port 81 before") is not asked for."""
    return sorted({int(n) for m in _PORTS_WRITTEN.finditer(planned.asked_text(prompt)) for n in re.findall(r"\d+", m.group(1))} - set(read))


class Expose(PlannedAction):
    name = "expose"
    verbs = ("create",)
    request_family = "expose"
    workload_kinds = ("Deployment", "StatefulSet", "DaemonSet")
    prompt_line = "create a Service for a workload or pod (kubectl expose: port, target port, type, name)."
    extract_fields = planned.OBJECT_FIELDS + (
        '"ports": [{"port": <int>, "target_port": <int or a port name as written, or null>, "protocol": "TCP" | "UDP" | "SCTP" | null}], '
        '"service_name": "<the new Service\'s name only when the request names one, or null>", '
        '"service_type": "ClusterIP" | "NodePort" | "LoadBalancer" | null, '
    )
    not_asked = "The request does not ask to expose {kind} {name}."
    # What a Service can state and this action has no field for: the generic path writes it.
    beyond = re.compile(
        r"(?i)\bnode[\s-]?port\s*(?:[=:]|\bis\b|\bof\b|\bto\b)?\s*\d|\bheadless\b|\bsession\s*affinity\b|\bsticky\b|\b(?:external|internal)\s*traffic\s*policy\b"
        r"|\bsource\s*ranges?\b|\bexternal\s*ips?\b|\b(?:load\s*balancer|cluster)\s*ip\s+(?:address\s+)?\d|\bannotat(?:ed|ions?)\b|\bselect(?:s|or|ing)\b"
    )

    def accepts(self, prompt: str) -> bool:
        return policy._asks(_EXPOSE_WORDS, prompt, reported=True)

    async def plan_request(self, ctx, target: dict, params: dict) -> dict:
        prompt = ctx.prompt
        obj, where = await planned.named_object(ctx, target, params)
        kind, namespace, name = where["kind"], where["namespace"], where["name"]
        what = planned.ref(kind, namespace, name)
        if kind not in KINDS:
            raise Refuse(f"A {kind} cannot be exposed (a {', '.join(KINDS)} can).")
        if kind == "Pod":
            selector = dict(meta(obj).get("labels") or {})
            containers = (obj.get("spec") or {}).get("containers") or []
        elif kind == "Service":
            selector = dict((obj.get("spec") or {}).get("selector") or {})
            containers = []
        else:
            sel = (obj.get("spec") or {}).get("selector") or {}
            if sel.get("matchExpressions"):
                raise Refuse(f"The selector of {what} uses expressions, which a Service's selector cannot.")
            selector = dict(sel.get("matchLabels") or {})
            containers = nested(obj, pod_spec_path(kind)).get("containers") or []
        if not selector:
            raise Refuse(f"{what} has no labels or selector a Service could select its pods by.")

        asked = params.get("ports") or []
        ports = []
        if not isinstance(asked, list):
            raise Refuse("The ports were not understood.")
        for item in asked:
            if not isinstance(item, dict):
                raise Refuse("A port was not understood: each is a port with an optional target port and protocol.")
            port = extracted_int(item.get("port"))
            if port is None or not 0 < port < 65536 or not (stated(prompt, str(port)) or re.search(rf"(?i)(?<![\w./:-]){port}/(?:tcp|udp|sctp)(?![\w-])", prompt)):
                raise Refuse(f"The request does not state the port {item.get('port')} as written.")
            if policy.labelled(prompt, _TARGET_PORT_WORDS, port) and not policy.labelled(prompt, _PORT_WORDS, port):
                raise Refuse(f"The request gives {port} as the target port, not the Service's port.")
            entry = {"port": port, "protocol": item.get("protocol") or "TCP"}
            if entry["protocol"] not in ("TCP", "UDP", "SCTP"):
                raise Refuse(f"{entry['protocol']!r} is not a protocol (TCP, UDP or SCTP).")
            target_port = item.get("target_port")
            if target_port is not None:
                number = extracted_int(target_port)
                if not stated(prompt, str(target_port)):
                    raise Refuse(f"The request does not state the target port {target_port} as written.")
                if policy.labelled(prompt, _PORT_WORDS, target_port) and not policy.labelled(prompt, _TARGET_PORT_WORDS, target_port):
                    raise Refuse(f"The request gives {target_port} as the Service's port, not the target port.")
                entry["targetPort"] = number if number is not None else str(target_port)
            ports.append(entry)
        unread = [p for p in ("UDP", "SCTP") if stated_word(prompt, p) and p not in [e["protocol"] for e in ports]]
        if unread and ports:
            raise Refuse(f"The request writes the protocol {', '.join(unread)}, which none of the ports read from it has. State each port with its protocol (53/UDP).")
        lost = unread_ports(prompt, [e["port"] for e in ports] + [e.get("targetPort") for e in ports])
        if lost:
            # A target port or a second port the model did not read: the generic path writes all of them.
            raise planned.NotCovered(f"port {', '.join(map(str, lost))}, which was not read")
        if not ports and kind == "Service":
            ports = [{k: v for k, v in p.items() if k in ("name", "port", "targetPort", "protocol")} for p in (obj.get("spec") or {}).get("ports") or []]
        if not ports:
            ports = _ports_of(containers)
        if not ports:
            raise Refuse(f"The request states no port and the containers of {what} declare none.")
        if len(ports) > 1:
            for i, p in enumerate(ports):
                p.setdefault("name", f"port-{i + 1}")

        service = params.get("service_name") or name
        if params.get("service_name") and not stated(prompt, service):
            raise Refuse(f"The request does not name the Service {service!r} as written.")
        if not planned.dns_label(service) or not service[0].isalpha():
            raise Refuse(f"{service!r} cannot be a Service name (a DNS label that starts with a letter); name the Service in the request.")
        service_type = params.get("service_type") or "ClusterIP"
        if service_type not in TYPES:
            raise Refuse(f"{service_type!r} is not a Service type ({', '.join(TYPES)}).")
        # ClusterIP is what an unstated type is anyway ("reachable inside the cluster"); a type that reaches outside the
        # cluster must be written.
        if service_type != "ClusterIP" and not planned.writes_kind(prompt, service_type):
            raise Refuse(f"The request does not ask for a {service_type} Service as written.")
        written = [t for t in ("NodePort", "LoadBalancer") if planned.writes_kind(prompt, t)]
        if service_type == "ClusterIP" and written and not planned.writes_kind(prompt, "ClusterIP"):
            raise Refuse(f"The request writes the Service type {', '.join(written)}, which was not read from it. State the type, e.g. \"expose ... as a {written[0]} service\".")
        if await planned.read(ctx, "Service", namespace, service) is not None:
            raise Refuse(f"A Service named {service} already exists in namespace {namespace}.")

        pods = [p for p in await planned.listing(ctx, "Pod", namespace) if planned.selects(selector, meta(p).get("labels") or {})]
        risks = []
        if service_type == "LoadBalancer":
            risks.append({"level": "high", "message": "A LoadBalancer Service is reachable from outside the cluster, and on a cloud provider it creates (and bills for) a load balancer."})
        elif service_type == "NodePort":
            risks.append({"level": "high", "message": "A NodePort Service opens its port on every node of the cluster."})
        if not pods:
            risks.append({"level": "medium", "message": f"No pod in namespace {namespace} matches the selector now: the Service has no endpoints until one does."})
        body = {"apiVersion": "v1", "kind": "Service", "metadata": {"name": service, "namespace": namespace},
                "spec": {"type": service_type, "selector": selector, "ports": ports}}
        shown_ports = ", ".join(f"{p['port']}->{p.get('targetPort', p['port'])}/{p['protocol']}" for p in ports)
        return {
            "operations": [{"verb": "create", "apiVersion": "v1", "kind": "Service", "namespace": namespace, "name": service, "body": body}],
            "action_name": f"expose {what} as {service_type} Service {service} ({shown_ports})",
            "before": {"service": None},
            "after": {"service": service, "type": service_type, "selector": selector, "ports": ports, "pods": sorted(meta(p).get("name") for p in pods)},
            "risks": risks,
            "risk_tier": "low",
            "target": {"kind": kind, "namespace": namespace, "name": name},
            "check": {"namespace": namespace, "service": service, "pods": len(pods)},
        }

    async def check(self, ctx, sealed: dict, verification: dict, deadline: float) -> dict | None:
        wanted = sealed.get("check") or {}
        return await planned.check_endpoints(ctx, wanted["namespace"], wanted["service"], wanted.get("pods") or 0, deadline)
