"""A fake cluster for the kubectl coverage additions: `k8s_fixtures.FakeClient` plus what the new reads and
connect verbs need (self reviews, any non-resource GET, a port-forward, OpenAPI schemas, more discovery entries),
every answer through the real `client.clean` / `client.clean_text` as the base fake does.

Kept apart from k8s_fixtures so that the base fake, which other suites pin, stays as it is.
"""

import copy

import k8s_fixtures as fx

# Shape-neutral, as in test_k8s_operations: only literal replacement or structure can keep it out of an answer.
SECRET_VALUE = "Zq7vLm2xWk"


def resources() -> list:
    """Discovery as a current API server serves it, for the kinds the coverage tests address."""
    out = []
    for r in fx.API_RESOURCES:
        r = copy.deepcopy(r)
        if r["plural"] == "pods" and not r["group"]:
            r["subresources"]["portforward"] = ["create", "get"]
            r["subresources"]["ephemeralcontainers"] = ["get", "patch", "update"]
        if r["plural"] == "namespaces" and not r["group"]:
            r["subresources"]["finalize"] = ["update"]
        if r["plural"] == "serviceaccounts" and not r["group"]:
            r["subresources"]["token"] = ["create"]
        out.append(r)
    create_only = ["create"]
    out += [
        fx.api_resource("metrics.k8s.io", "v1beta1", "nodes", "NodeMetrics", namespaced=False, verbs=["get", "list"]),
        fx.api_resource("apps", "v1", "controllerrevisions", "ControllerRevision"),
        fx.api_resource("authorization.k8s.io", "v1", "selfsubjectaccessreviews", "SelfSubjectAccessReview", namespaced=False, verbs=create_only),
        fx.api_resource("authorization.k8s.io", "v1", "selfsubjectrulesreviews", "SelfSubjectRulesReview", namespaced=False, verbs=create_only),
        fx.api_resource("authorization.k8s.io", "v1", "subjectaccessreviews", "SubjectAccessReview", namespaced=False, verbs=create_only),
        fx.api_resource("authorization.k8s.io", "v1", "localsubjectaccessreviews", "LocalSubjectAccessReview", verbs=create_only),
        fx.api_resource("authentication.k8s.io", "v1", "tokenreviews", "TokenReview", namespaced=False, verbs=create_only),
        fx.api_resource("authentication.k8s.io", "v1", "selfsubjectreviews", "SelfSubjectReview", namespaced=False, verbs=create_only),
        fx.api_resource("policy", "v1", "poddisruptionbudgets", "PodDisruptionBudget", subresources=("status",), short_names=("pdb",)),
        fx.api_resource("scheduling.k8s.io", "v1", "priorityclasses", "PriorityClass", namespaced=False, short_names=("pc",)),
        fx.api_resource("networking.k8s.io", "v1", "ingresses", "Ingress", subresources=("status",), short_names=("ing",)),
        fx.api_resource("networking.k8s.io", "v1", "networkpolicies", "NetworkPolicy", short_names=("netpol",)),
        fx.api_resource("", "v1", "resourcequotas", "ResourceQuota", subresources=("status",), short_names=("quota",)),
        fx.api_resource("", "v1", "limitranges", "LimitRange", short_names=("limits",)),
        fx.api_resource("", "v1", "endpoints", "Endpoints", short_names=("ep",)),
        fx.api_resource("", "v1", "replicationcontrollers", "ReplicationController", subresources=("scale", "status"), short_names=("rc",)),
        fx.api_resource("", "v1", "podtemplates", "PodTemplate"),
        fx.api_resource("discovery.k8s.io", "v1", "endpointslices", "EndpointSlice"),
        fx.api_resource("coordination.k8s.io", "v1", "leases", "Lease"),
        fx.api_resource("storage.k8s.io", "v1", "storageclasses", "StorageClass", namespaced=False, short_names=("sc",)),
        fx.api_resource("storage.k8s.io", "v1", "volumeattachments", "VolumeAttachment", namespaced=False, subresources=("status",)),
        fx.api_resource("apiregistration.k8s.io", "v1", "apiservices", "APIService", namespaced=False, subresources=("status",)),
        fx.api_resource("admissionregistration.k8s.io", "v1", "validatingwebhookconfigurations", "ValidatingWebhookConfiguration", namespaced=False),
        fx.api_resource("admissionregistration.k8s.io", "v1", "validatingadmissionpolicies", "ValidatingAdmissionPolicy", namespaced=False, subresources=("status",)),
        fx.api_resource("flowcontrol.apiserver.k8s.io", "v1", "flowschemas", "FlowSchema", namespaced=False, subresources=("status",)),
        fx.api_resource("node.k8s.io", "v1", "runtimeclasses", "RuntimeClass", namespaced=False),
        fx.api_resource("source.toolkit.fluxcd.io", "v1", "gitrepositories", "GitRepository", subresources=("status",)),
        fx.api_resource("kustomize.toolkit.fluxcd.io", "v1", "kustomizations", "Kustomization", subresources=("status",), short_names=("ks",)),
        fx.api_resource("helm.toolkit.fluxcd.io", "v2", "helmreleases", "HelmRelease", subresources=("status",), short_names=("hr",)),
    ]
    return out


# The OpenAPI v3 document of apps/v1 as far as explain walks it, in the API server's own shape (allOf-wrapped
# references, arrays of named types, a map). One description holds a credential-like string, to show it is scrubbed.
_META = "io.k8s.apimachinery.pkg.apis.meta.v1.ObjectMeta"
SCHEMAS = {
    "apis/apps/v1": {
        "io.k8s.api.apps.v1.Deployment": {
            "type": "object", "description": "Deployment enables declarative updates for Pods and ReplicaSets.",
            "x-kubernetes-group-version-kind": [{"group": "apps", "kind": "Deployment", "version": "v1"}],
            "properties": {
                "apiVersion": {"type": "string", "description": "APIVersion defines the versioned schema of this representation."},
                "kind": {"type": "string"},
                "metadata": {"allOf": [{"$ref": f"#/components/schemas/{_META}"}], "default": {}, "description": "Standard object's metadata."},
                "spec": {"allOf": [{"$ref": "#/components/schemas/io.k8s.api.apps.v1.DeploymentSpec"}], "description": "Specification of the desired behavior of the Deployment."},
            },
        },
        "io.k8s.api.apps.v1.DeploymentSpec": {
            "type": "object", "required": ["selector", "template"],
            "properties": {
                "replicas": {"type": "integer", "format": "int32", "description": "Number of desired pods. Defaults to 1."},
                "selector": {"type": "object", "description": "Label selector for pods."},
                "template": {"allOf": [{"$ref": "#/components/schemas/io.k8s.api.core.v1.PodTemplateSpec"}], "description": "Template describes the pods."},
                "strategy": {"type": "object", "properties": {"type": {"type": "string", "enum": ["Recreate", "RollingUpdate"]}}},
            },
        },
        "io.k8s.api.core.v1.PodTemplateSpec": {"type": "object", "properties": {"spec": {"allOf": [{"$ref": "#/components/schemas/io.k8s.api.core.v1.PodSpec"}]}}},
        "io.k8s.api.core.v1.PodSpec": {
            "type": "object", "required": ["containers"],
            "properties": {"containers": {"type": "array", "items": {"allOf": [{"$ref": "#/components/schemas/io.k8s.api.core.v1.Container"}]}, "description": "List of containers belonging to the pod."}},
        },
        "io.k8s.api.core.v1.Container": {
            "type": "object", "required": ["name"],
            "properties": {
                "name": {"type": "string", "description": "Name of the container."},
                "env": {"type": "array", "items": {"allOf": [{"$ref": "#/components/schemas/io.k8s.api.core.v1.EnvVar"}]}},
                "token": {"type": "string", "description": "A field whose name is a secret word: its name must still be listed."},
                "ports": {"type": "array", "items": {"type": "object"}},
            },
        },
        "io.k8s.api.core.v1.EnvVar": {
            "type": "object", "required": ["name"],
            "properties": {"name": {"type": "string"}, "value": {"type": "string", "description": f"Example: password={fx.CANARY}"}},
        },
        _META: {"type": "object", "properties": {"labels": {"type": "object", "additionalProperties": {"type": "string", "default": ""}}}},
    },
}

DEFAULT_REVIEWS = {
    "access": {"allowed": True, "reason": "RBAC: allowed by ClusterRoleBinding \"ari-k8s-agent\""},
    "rules": {"resourceRules": [{"verbs": ["*"], "apiGroups": ["*"], "resources": ["*"]}], "nonResourceRules": [{"verbs": ["get"], "nonResourceURLs": ["*"]}], "incomplete": False},
    "whoami": {"userInfo": {
        "username": "system:serviceaccount:ari:ari-k8s-agent", "uid": "uid-sa", "groups": ["system:serviceaccounts", "system:authenticated"],
        "extra": {"authentication.kubernetes.io/credential-id": [f"JTI={fx.CANARY}"], "authentication.kubernetes.io/pod-name": ["ari-k8s-agent-worker-1"]},
    }},
}


class CoverageClient(fx.FakeClient):
    def __init__(self, objects: dict, logs: dict | None = None):
        super().__init__(objects, logs)
        self.removed_kinds: set[str] = set()
        self.reviews: list = []
        self.review_status = copy.deepcopy(DEFAULT_REVIEWS)
        self.raw_any: list = []
        self.raw_any_text = f"I1209 apiserver started\nrequest header Authorization: Bearer {fx.CANARY}\npassword={fx.CANARY}\n"
        self.raw_any_binary = False
        self.forwards: list = []
        self.forward_results: list = []
        self.metrics_error: Exception | None = None
        self.watch_hook = None
        self.watch_calls = 0
        # What a review create answers (reviews are answered, never stored).
        self.review_answers = {
            "SubjectAccessReview": {"allowed": False, "reason": "no RBAC rule allows it"},
            "LocalSubjectAccessReview": {"allowed": True},
            "TokenReview": {"authenticated": True, "user": {"username": "system:serviceaccount:shop:app", "extra": {"authentication.kubernetes.io/credential-id": [f"JTI={fx.CANARY}"]}}},
        }

    async def api_resources(self):
        self.discovery_calls += 1
        return [dict(r) for r in resources() + self.extra_resources if r["kind"] not in self.removed_kinds]

    async def list_clean(self, kind, namespace=None, label_selector=None, field_selector=None, max_items=500, scrub=(), max_chars=None):
        if self.metrics_error is not None and fx._kind_name(kind) in ("PodMetrics", "NodeMetrics"):
            raise self.metrics_error
        return await super().list_clean(kind, namespace, label_selector, field_selector, max_items, scrub)

    async def watch(self, kind, namespace=None, name=None, label_selector=None, field_selector=None, resource_version=None, timeout_seconds=10, max_events=None):
        self.watch_calls += 1
        if self.watch_hook:
            self.watch_hook(self, self.watch_calls)
        return await super().watch(kind, namespace, name, label_selector, field_selector, resource_version, timeout_seconds, max_events)

    async def create(self, kind, namespace, body, dry_run, subresource=None, name=None, field_manager=None, scrub=()):
        from k8s_agent.tools import client

        kind_name = fx._kind_name(kind)
        if kind_name in self.review_answers and not subresource:
            self.creates.append({"kind": kind_name, "namespace": namespace, "name": name, "subresource": None, "body": copy.deepcopy(body), "dry_run": dry_run})
            self._fail("create", kind_name, None)
            return client.clean(kind_name, {**copy.deepcopy(body), "status": copy.deepcopy(self.review_answers[kind_name])}, scrub)
        return await super().create(kind, namespace, body, dry_run, subresource, name, field_manager, scrub)

    async def self_review(self, review, spec=None):
        from k8s_agent.tools import client

        if review not in client.SELF_REVIEWS:
            raise ValueError(f"unknown self review {review!r}")
        self.reviews.append((review, copy.deepcopy(spec)))
        api_version, kind, _ = client.SELF_REVIEWS[review]
        raw = {"apiVersion": api_version, "kind": kind, "spec": copy.deepcopy(spec or {}), "status": copy.deepcopy(self.review_status[review])}
        return client.clean(kind, client.mask_credential_ids(raw))

    async def raw_get_any(self, path, query=None, max_bytes=64000, scrub=()):
        from k8s_agent.tools import client

        self.raw_any.append((client.nonresource_path(path), query))
        if self.raw_any_binary:
            return {"binary": True, "bytes": 4096, "truncated": False}
        return {"text": client.clean_text(self.raw_any_text, scrub, log=False), "truncated": False}

    async def port_forward(self, namespace, pod, port, payload=None, timeout_seconds=10, max_bytes=64000, scrub=()):
        from k8s_agent.tools import client

        self.forwards.append({"namespace": namespace, "pod": pod, "port": port, "payload": payload, "timeout_seconds": timeout_seconds, "max_bytes": max_bytes})
        self._fail("portforward", "Pod", pod)
        if self._find("Pod", pod, namespace) is None:
            raise fx._not_found("Pod", pod)
        raw = self.forward_results.pop(0) if self.forward_results else {"data": "HTTP/1.0 200 OK\r\n\r\nok\n"}
        binary = bool(raw.get("binary"))
        out = {"bytes_sent": len(payload or ""), "bytes_received": len(raw.get("data") or ""), "truncated": False, "ended": raw.get("ended", "closed"),
               "timeout_seconds": timeout_seconds or 10, "binary": binary, "output": None if binary else client.clean_text(raw.get("data") or "", scrub)}
        if raw.get("error"):
            out["error"] = client.forward_error(raw["error"], scrub)
        return out

    async def openapi_document(self, group_version):
        doc = await super().openapi_document(group_version)
        doc["components"] = {"schemas": copy.deepcopy(SCHEMAS.get(group_version, {}))}
        return doc
