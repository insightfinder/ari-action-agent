"""The capability matrix (docs/K8S_CAPABILITY_MATRIX.md) checked against the agent's own code.

The document is the source: this test parses its table and asserts, per row, what can be checked mechanically. A read
row's requests are answered by `kube_read` without an error; a generic row's operations, and the generic fallback of
a typed row, are accepted by `operations.normalize` (discovery, verbs, subresources, every check a
proposal has) on the coverage fake. It also asserts that every kubectl top-level command has a row, that every cited
test exists, that the support types and approvals are consistent, and that the counts the document states match its
table, so the document and the code cannot drift apart unnoticed.
"""

import base64
import re
import sys
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_coverage_fakes as cf  # noqa: E402
import k8s_fixtures as fx  # noqa: E402

from k8s_agent.tools import kube_read, operations, read, sealing, typed_objects, write  # noqa: E402

DOC = ROOT / "docs" / "K8S_CAPABILITY_MATRIX.md"
SUPPORTS = ("read", "generic", "typed", "client-side", "not supported")
CHECKED = ("read", "generic", "typed")
# The top-level commands of kubectl 1.3x (kubectl --help), each of which must have at least one row.
KUBECTL_COMMANDS = (
    "create", "expose", "run", "set", "explain", "get", "edit", "delete", "rollout", "scale", "autoscale", "certificate",
    "cluster-info", "top", "cordon", "uncordon", "drain", "taint", "describe", "logs", "attach", "exec", "port-forward",
    "proxy", "cp", "auth", "debug", "events", "diff", "apply", "patch", "replace", "wait", "kustomize", "label", "annotate",
    "completion", "alpha", "api-resources", "api-versions", "config", "plugin", "version",
)
# The typed action names, in kubectl word order.
FINAL_TYPED = (
    "scale", "set_autoscaler_bounds", "autoscale", "set_resources", "resize_pod", "set_startup_probe", "set_image", "set_env",
    "set_service_account", "set_selector", "set_subject", "rollout_restart", "rollout_undo", "rollout_pause", "rollout_resume",
    "delete_pod", "run", "expose", "debug", "suspend_cronjob", "resume_cronjob", "create_job_from_cronjob", "cordon", "uncordon",
    "drain", "taint", "label", "annotate", "delete", "create_secret", "create_configmap", "create_namespace", "create_serviceaccount",
    "create_role", "create_clusterrole", "create_rolebinding", "create_clusterrolebinding", "create_quota", "create_priorityclass",
    "create_poddisruptionbudget", "create_deployment", "create_service", "create_ingress", "create_cronjob", "create_job",
    "create_token", "certificate_approve", "certificate_deny", "expand_pvc", "flux_reconcile", "flux_suspend", "flux_resume",
    "kube_operations",
)
# Names typed actions no longer have: none of them may appear in the matrix.
RETIRED_NAMES = ("scale_replicas", "restart_rollout", "pause_rollout", "resume_rollout", "cordon_node", "uncordon_node", "drain_node", "trigger_cronjob")
# Subcommands that must each have a row of their own.
KUBECTL_SUBCOMMANDS = (
    "create deployment", "create job", "create job --from", "create cronjob", "create namespace", "create quota",
    "create priorityclass", "create poddisruptionbudget", "create role", "create clusterrole", "create rolebinding",
    "create clusterrolebinding", "create serviceaccount", "create token", "create secret generic", "create secret tls",
    "create secret docker-registry", "create configmap", "create service", "create ingress", "set image", "set env",
    "set resources", "set serviceaccount", "set selector", "set subject", "rollout history", "rollout pause",
    "rollout resume", "rollout restart", "rollout status", "rollout undo", "certificate approve", "certificate deny",
    "auth can-i", "auth whoami", "auth reconcile", "apply --server-side", "apply --prune", "apply view-last-applied",
    "apply set-last-applied", "apply edit-last-applied", "debug node/", "debug <pod> --image", "debug <pod> --copy-to",
)


def _cells(line: str) -> list:
    return [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line.strip())[1:-1]]


def _rows() -> list:
    text = DOC.read_text()
    table = text.split("## The matrix", 1)[1].split("\n## ", 1)[0]
    rows = []
    for line in table.splitlines():
        if not line.startswith("| `"):
            continue
        ident, kubectl, support, how, approval, tested, notes = _cells(line)
        rows.append({"id": ident.strip("`"), "kubectl": kubectl, "support": support, "how": how, "approval": approval,
                     "tested": [] if tested == "-" else tested.split("<br>"), "notes": notes})
    return rows


ROWS = _rows()
P = "shop"


def _container(**extra):
    return {"name": "app", "image": "registry.example/app:2", **extra}


def _template(app="web", **spec):
    return {"metadata": {"labels": {"app": app}}, "spec": {"containers": [_container()], **spec}}


def _patch(kind, name, body, namespace=P, patch_type="merge", **extra):
    op = {"verb": "patch", "kind": kind, "name": name, "body": body, "patch_type": patch_type, **extra}
    if namespace:
        op["namespace"] = namespace
    return op


def _create(kind, name, body, namespace=P, **extra):
    op = {"verb": "create", "kind": kind, "name": name, "body": body, **extra}
    if namespace:
        op["namespace"] = namespace
    return op


RESTARTED = {"spec": {"template": {"metadata": {"annotations": {"kubectl.kubernetes.io/restartedAt": "2026-12-09T08:00:00Z"}}}}}
REQUESTED = {"metadata": {"annotations": {"reconcile.fluxcd.io/requestedAt": "2026-12-09T08:00:00Z"}}}
SECRET_REF = {"$secretRef": {"namespace": P, "name": "db-creds", "key": "password"}}
CRD = {"spec": {"group": "example.io", "scope": "Namespaced", "names": {"kind": "Widget", "plural": "widgets", "singular": "widget"},
                "versions": [{"name": "v1", "served": True, "storage": True, "schema": {"openAPIV3Schema": {"type": "object", "x-kubernetes-preserve-unknown-fields": True}}}]}}
CSR_APPROVAL = {"apiVersion": "certificates.k8s.io/v1", "kind": "CertificateSigningRequest", "metadata": {"name": "csr-1"}}

SHAPES = {
    "get": ("read", [{"verb": "get", "kind": "deploy", "namespace": P, "name": "checkout"}, {"verb": "list", "kind": "pods", "labelSelector": "app=checkout"}]),
    "get-watch": ("read", [{"verb": "watch", "kind": "Pod", "namespace": P, "timeoutSeconds": 1}]),
    "get-raw": ("read", [{"verb": "raw", "path": "/healthz"}, {"verb": "raw", "path": "/metrics/slis"}]),
    "get-raw-sensitive": ("op", [{"verb": "get", "path": "/logs/kube-apiserver.log"}, {"verb": "get", "path": "/debug/pprof/heap"},
                                 {"verb": "get", "path": "/flagz"}, {"verb": "get", "path": "/statusz"}]),
    "describe": ("read", [{"verb": "describe", "kind": "Pod", "namespace": P, "name": "checkout-1"}, {"verb": "describe", "kind": "Node", "name": "node-a"}]),
    "explain": ("read", [{"verb": "explain", "kind": "Deployment", "field": "spec.replicas"}, {"verb": "raw", "path": "/openapi/v3/apis/apps/v1"}]),
    "events": ("read", [{"verb": "list", "kind": "Event", "namespace": P, "fieldSelector": "involvedObject.name=checkout-1"}]),
    "logs": ("read", [{"verb": "logs", "namespace": P, "name": "checkout-1", "container": "app", "previous": True, "tailLines": 10, "sinceSeconds": 60, "timestamps": True}]),
    "top-pod": ("read", [{"verb": "top", "kind": "pods", "namespace": P, "sortBy": "cpu", "containers": True}]),
    "top-node": ("read", [{"verb": "top", "kind": "nodes", "sortBy": "memory"}]),
    "api-resources": ("read", [{"verb": "api-resources"}]),
    "api-versions": ("read", [{"verb": "raw", "path": "/api"}, {"verb": "raw", "path": "/apis"}]),
    "version": ("read", [{"verb": "raw", "path": "/version"}]),
    "cluster-info": ("read", [{"verb": "raw", "path": "/version"}, {"verb": "list", "kind": "Service", "namespace": "kube-system", "labelSelector": "kubernetes.io/cluster-service=true"}]),
    "cluster-info-dump": ("read", [{"verb": "list", "kind": "Node"}, {"verb": "list", "kind": "Pod", "namespace": P}, {"verb": "list", "kind": "Event", "namespace": P},
                                   {"verb": "logs", "namespace": P, "name": "checkout-1"}]),
    "auth-can-i": ("read", [{"verb": "can-i", "resourceVerb": "create", "kind": "deployments", "namespace": P}, {"verb": "can-i", "resourceVerb": "get", "path": "/metrics"}]),
    "auth-can-i-list": ("read", [{"verb": "can-i-list", "namespace": P}]),
    "auth-whoami": ("read", [{"verb": "whoami"}]),
    "auth-can-i-as": ("op", [{"verb": "create", "kind": "SubjectAccessReview", "body": {"spec": {"user": "bob", "resourceAttributes": {"verb": "get", "resource": "secrets", "namespace": P}}}},
                             {"verb": "create", "kind": "LocalSubjectAccessReview", "namespace": P, "body": {"spec": {"groups": ["devs"], "resourceAttributes": {"verb": "list", "resource": "pods", "namespace": P}}}}]),
    "auth-reconcile": ("op", [{"verb": "apply", "kind": "Role", "namespace": P, "name": "reader", "body": {"rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get"]}]}},
                              {"verb": "apply", "kind": "RoleBinding", "namespace": P, "name": "reader",
                               "body": {"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "reader"}, "subjects": [{"kind": "User", "name": "bob"}]}}]),
    "diff": ("read", [{"verb": "diff", "operation": _patch("ConfigMap", "app-config", {"data": {"mode": "b"}})}]),
    "wait": ("read", [{"verb": "wait", "kind": "Deployment", "namespace": P, "name": "checkout", "for": "condition=Progressing", "timeoutSeconds": 1}]),
    "rollout-status": ("read", [{"verb": "rollout-status", "kind": "Deployment", "namespace": P, "name": "checkout", "timeoutSeconds": 1}]),
    "rollout-history": ("read", [{"verb": "rollout-history", "kind": "Deployment", "namespace": P, "name": "checkout"}]),
    "rollout-undo": ("op", [_patch("Deployment", "checkout", {"spec": {"template": {"spec": {"containers": [_container(image="registry.example/checkout:1.1")]}}}}, patch_type="strategic")]),
    "rollout-pause": ("op", [_patch("Deployment", "checkout", {"spec": {"paused": True}})]),
    "rollout-resume": ("op", [_patch("Deployment", "checkout", {"spec": {"paused": False}})]),
    "rollout-restart": ("op", [_patch("Deployment", "checkout", RESTARTED), _patch("StatefulSet", "db", RESTARTED), _patch("DaemonSet", "agent", RESTARTED)]),
    "scale": ("op", [_patch(k, n, {"spec": {"replicas": 4}}, subresource="scale") for k, n in (("Deployment", "checkout"), ("StatefulSet", "db"), ("ReplicaSet", f"checkout-{fx.TEMPLATE_HASH}"), ("ReplicationController", "legacy"))]),
    "autoscale": ("op", [_create("HorizontalPodAutoscaler", "checkout", {"spec": {"scaleTargetRef": {"apiVersion": "apps/v1", "kind": "Deployment", "name": "checkout"}, "minReplicas": 2, "maxReplicas": 6}})]),
    "create-file": ("op", [_create("NetworkPolicy", "deny-all", {"spec": {"podSelector": {}, "policyTypes": ["Ingress"]}})]),
    "create-deployment": ("op", [_create("Deployment", "web", {"spec": {"replicas": 2, "selector": {"matchLabels": {"app": "web"}}, "template": _template()}})]),
    "create-job": ("op", [_create("Job", "once", {"spec": {"template": _template(restartPolicy="Never")}})]),
    "create-job-from": ("op", [_create("Job", "report-manual", {"metadata": {"annotations": {"cronjob.kubernetes.io/instantiate": "manual"}}, "spec": {"template": _template(restartPolicy="Never")}})]),
    "cronjob-suspend": ("op", [_patch("CronJob", "report", {"spec": {"suspend": True}})]),
    "cronjob-resume": ("op", [_patch("CronJob", "report", {"spec": {"suspend": False}})]),
    "startup-probe": ("op", [_patch("Deployment", "checkout", {"spec": {"template": {"spec": {"containers": [{"name": "app", "startupProbe": {
        "httpGet": {"path": "/healthz", "port": 8080}, "periodSeconds": 10, "failureThreshold": 30}}]}}}}, patch_type="strategic")]),
    "expand-pvc": ("op", [_patch("PersistentVolumeClaim", "data", {"spec": {"resources": {"requests": {"storage": "20Gi"}}}})]),
    "create-cronjob": ("op", [_create("CronJob", "nightly", {"spec": {"schedule": "0 2 * * *", "jobTemplate": {"spec": {"template": _template(restartPolicy="Never")}}}})]),
    "create-namespace": ("op", [_create("Namespace", "team-a", {}, namespace=None)]),
    "create-quota": ("op", [_create("ResourceQuota", "compute", {"spec": {"hard": {"pods": "20"}}})]),
    "create-priorityclass": ("op", [_create("PriorityClass", "high", {"value": 1000, "globalDefault": False}, namespace=None)]),
    "create-pdb": ("op", [_create("PodDisruptionBudget", "checkout", {"spec": {"minAvailable": 1, "selector": {"matchLabels": {"app": "checkout"}}}})]),
    "create-role": ("op", [_create("Role", "reader", {"rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list"]}]})]),
    "create-clusterrole": ("op", [_create("ClusterRole", "reader", {"rules": [{"apiGroups": [""], "resources": ["nodes"], "verbs": ["get"]}]}, namespace=None)]),
    "create-rolebinding": ("op", [_create("RoleBinding", "reader", {"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "reader"}, "subjects": [{"kind": "Group", "name": "devs"}]})]),
    "create-clusterrolebinding": ("op", [_create("ClusterRoleBinding", "reader", {"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "reader"},
                                                                                  "subjects": [{"kind": "ServiceAccount", "name": "ci", "namespace": P}]}, namespace=None)]),
    "create-serviceaccount": ("op", [_create("ServiceAccount", "ci", {})]),
    "create-token": ("op", [{"verb": "create", "kind": "ServiceAccount", "namespace": P, "name": "default", "subresource": "token", "body": {"spec": {"expirationSeconds": 600}}}]),
    "create-secret-generic": ("op", [_create("Secret", "api", {"type": "Opaque", "stringData": {"user": "svc", "password": SECRET_REF}})]),
    "create-secret-tls": ("op", [_create("Secret", "tls", {"type": "kubernetes.io/tls", "stringData": {"tls.crt": "-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n", "tls.key": SECRET_REF}})]),
    "create-secret-docker-registry": ("op", [_create("Secret", "pull", {"type": "kubernetes.io/dockerconfigjson",
                                                                       "data": {".dockerconfigjson": {"$secretRef": {**SECRET_REF["$secretRef"], "encoding": "base64"}}}})]),
    "create-configmap": ("op", [_create("ConfigMap", "settings", {"data": {"mode": "a"}})]),
    "create-service": ("op", [_create("Service", f"svc-{t.lower()}", {"spec": {"type": t, **({"externalName": "db.example.com"} if t == "ExternalName" else {"selector": {"app": "web"}, "ports": [{"port": 80}]})}})
                              for t in ("ClusterIP", "NodePort", "LoadBalancer", "ExternalName")]),
    "create-ingress": ("op", [_create("Ingress", "web", {"spec": {"rules": [{"host": "web.example.com", "http": {"paths": [{"path": "/", "pathType": "Prefix",
                                                                     "backend": {"service": {"name": "web", "port": {"number": 80}}}}]}}]}})]),
    "expose": ("op", [_create("Service", "checkout-exposed", {"spec": {"selector": {"app": "checkout"}, "ports": [{"port": 80, "targetPort": 8080}]}})]),
    "run": ("op", [_create("Pod", "shell", {"spec": {"restartPolicy": "Never", "containers": [_container(command=["sleep", "3600"])]}})]),
    "set-image": ("op", [_patch("Deployment", "checkout", {"spec": {"template": {"spec": {"containers": [{"name": "app", "image": "registry.example/checkout:1.3"}]}}}}, patch_type="strategic"),
                         _patch("StatefulSet", "db", {"spec": {"template": {"spec": {"containers": [{"name": "db", "image": "registry.example/db:17"}]}}}}, patch_type="strategic")]),
    "set-env": ("op", [_patch("Deployment", "checkout", {"spec": {"template": {"spec": {"containers": [{"name": "app", "env": [{"name": "MODE", "value": "2"},
                       {"name": "DB_PASSWORD", "valueFrom": {"secretKeyRef": {"name": "db-creds", "key": "password"}}}]}]}}}}, patch_type="strategic")]),
    "set-resources": ("op", [_patch("StatefulSet", "db", {"spec": {"template": {"spec": {"containers": [{"name": "db", "resources": {"limits": {"memory": "2Gi"}}}]}}}}, patch_type="strategic")]),
    "set-serviceaccount": ("op", [_patch("Deployment", "checkout", {"spec": {"template": {"spec": {"serviceAccountName": "builder"}}}})]),
    "set-selector": ("op", [_patch("Service", "checkout", {"spec": {"selector": {"app": "checkout", "tier": "web"}}})]),
    "set-subject": ("op", [_patch("RoleBinding", "readers", [{"op": "add", "path": "/subjects/-", "value": {"kind": "User", "name": "carol"}}], patch_type="json")]),
    "edit": ("op", [{"verb": "update", "kind": "ConfigMap", "namespace": P, "name": "app-config", "body": {"data": {"mode": "c"}}}]),
    "delete": ("op", [{"verb": "delete", "kind": "Pod", "namespace": P, "name": "checkout-2", "options": {"gracePeriodSeconds": 0, "propagationPolicy": "Foreground"}}]),
    "delete-selector": ("op", [{"verb": "deletecollection", "kind": "Pod", "namespace": P, "options": {"labelSelector": "app=checkout"}},
                               {"verb": "deletecollection", "kind": "ConfigMap", "namespace": P}]),
    "apply": ("op", [{"verb": "apply", "kind": "ConfigMap", "namespace": P, "name": "app-config", "body": {"data": {"mode": "d"}}}]),
    "apply-server-side": ("op", [{"verb": "patch", "patch_type": "apply", "kind": "Deployment", "namespace": P, "name": "checkout", "body": {"spec": {"replicas": 3}},
                                  "options": {"force": True, "fieldManager": "ci"}}]),
    "apply-prune": ("op", [{"verb": "apply", "kind": "ConfigMap", "namespace": P, "name": "kept", "body": {"metadata": {"labels": {"managed-by": "ci"}}, "data": {}}},
                           {"verb": "deletecollection", "kind": "ConfigMap", "namespace": P, "options": {"labelSelector": "managed-by=ci,stale=true"}}]),
    "apply-set-last-applied": ("op", [_patch("ConfigMap", "app-config", {"metadata": {"annotations": {"kubectl.kubernetes.io/last-applied-configuration": '{"data":{"mode":"a"}}'}}})]),
    "patch": ("op", [_patch("ConfigMap", "app-config", {"data": {"mode": "e"}}), _patch("Deployment", "checkout", {"spec": {"replicas": 5}}, patch_type="strategic"),
                     _patch("ConfigMap", "app-config", [{"op": "test", "path": "/metadata/uid", "value": "uid-cm"}, {"op": "replace", "path": "/data/mode", "value": "f"}], patch_type="json")]),
    "replace": ("op", [{"verb": "replace", "kind": "Deployment", "namespace": P, "name": "checkout",
                        "body": {"spec": {"replicas": 3, "selector": {"matchLabels": {"app": "checkout"}}, "template": _template("checkout")}}}]),
    "replace-force": ("op", [{"verb": "delete", "kind": "ConfigMap", "namespace": P, "name": "app-config"}, _create("ConfigMap", "app-config", {"data": {"mode": "z"}})]),
    "label": ("op", [_patch("Pod", "checkout-1", {"metadata": {"labels": {"debug": "true"}}}), _patch("Node", "node-a", {"metadata": {"labels": {"pool": "b"}}}, namespace=None)]),
    "annotate": ("op", [_patch("Deployment", "checkout", {"metadata": {"annotations": {"owner": "team-a"}}})]),
    "cordon": ("op", [_patch("Node", "node-a", {"spec": {"unschedulable": True}}, namespace=None)]),
    "uncordon": ("op", [_patch("Node", "node-a", {"spec": {"unschedulable": False}}, namespace=None)]),
    "drain": ("op", [_patch("Node", "node-a", {"spec": {"unschedulable": True}}, namespace=None),
                     {"verb": "create", "kind": "Pod", "namespace": P, "name": "checkout-1", "subresource": "eviction"}]),
    "taint": ("op", [_patch("Node", "node-a", {"spec": {"taints": [{"key": "dedicated", "value": "gpu", "effect": "NoSchedule"}]}}, namespace=None)]),
    "certificate-approve": ("op", [{"verb": "update", "kind": "CertificateSigningRequest", "name": "csr-1", "subresource": "approval",
                                    "body": {**CSR_APPROVAL, "status": {"conditions": [{"type": "Approved", "status": "True", "reason": "ApprovedByARI"}]}}}]),
    "certificate-deny": ("op", [{"verb": "update", "kind": "CertificateSigningRequest", "name": "csr-1", "subresource": "approval",
                                 "body": {**CSR_APPROVAL, "status": {"conditions": [{"type": "Denied", "status": "True", "reason": "DeniedByARI"}]}}}]),
    "attach": ("op", [{"verb": "attach", "namespace": P, "name": "checkout-1", "container": "app", "stdin": "status\n", "options": {"timeoutSeconds": 10}}]),
    "exec": ("op", [{"verb": "exec", "namespace": P, "name": "checkout-1", "container": "app", "command": ["df", "-h"]}]),
    "port-forward": ("op", [{"verb": "port-forward", "namespace": P, "name": "checkout-1", "port": 8080, "payload": "GET /healthz HTTP/1.0\r\n\r\n", "options": {"timeoutSeconds": 5, "maxBytes": 4096}}]),
    "proxy": ("op", [{"verb": "proxy", "kind": "Service", "namespace": P, "name": "checkout", "port": 8080, "path": "/healthz"},
                     {"verb": "proxy", "kind": "Node", "name": "node-a", "path": "/stats/summary"}]),
    "cp-from": ("op", [{"verb": "cp", "namespace": P, "name": "checkout-1", "direction": "from", "path": "/etc/hosts"}]),
    "cp-to": ("op", [{"verb": "cp", "namespace": P, "name": "checkout-1", "direction": "to", "path": "/tmp/x.txt", "content": "hello\n"}]),
    "debug-ephemeral": ("op", [_patch("Pod", "checkout-1", {"spec": {"ephemeralContainers": [{"name": "debugger", "image": "busybox:1.36", "command": ["sh"], "stdin": True,
                                                                                               "targetContainerName": "app"}]}}, patch_type="strategic", subresource="ephemeralcontainers")]),
    "debug-copy": ("op", [_create("Pod", "checkout-1-debug", {"spec": {"containers": [_container(command=["sleep", "3600"])], "shareProcessNamespace": True}})]),
    "debug-node": ("op", [_create("Pod", "node-debugger-node-a", {"spec": {"nodeName": "node-a", "hostPID": True, "hostNetwork": True, "restartPolicy": "Never",
                                                                          "containers": [_container(image="busybox:1.36", command=["chroot", "/host", "sh"], volumeMounts=[{"name": "host", "mountPath": "/host"}])],
                                                                          "volumes": [{"name": "host", "hostPath": {"path": "/"}}]}})]),
    "api-every-verb": ("op", [_create("FlowSchema", "ari", {"spec": {"priorityLevelConfiguration": {"name": "workload-low"}, "matchingPrecedence": 9000}}, namespace=None),
                              {"verb": "update", "kind": "LimitRange", "namespace": P, "name": "limits", "body": {"spec": {"limits": []}}},
                              {"verb": "delete", "kind": "Lease", "namespace": P, "name": "leader"},
                              {"verb": "deletecollection", "kind": "EndpointSlice", "namespace": P, "options": {"labelSelector": "kubernetes.io/service-name=old"}},
                              _patch("RuntimeClass", "gvisor", {"metadata": {"labels": {"a": "b"}}}, namespace=None)]),
    "api-status": ("op", [_patch("Deployment", "checkout", {"status": {"observedGeneration": 7}}, subresource="status")]),
    "api-scale": ("op", [{"verb": "update", "kind": "StatefulSet", "namespace": P, "name": "db", "subresource": "scale",
                          "body": {"apiVersion": "autoscaling/v1", "kind": "Scale", "metadata": {"name": "db", "namespace": P}, "spec": {"replicas": 3}}}]),
    "api-eviction": ("op", [{"verb": "create", "kind": "Pod", "namespace": P, "name": "checkout-2", "subresource": "eviction"}]),
    "api-binding": ("op", [{"verb": "create", "kind": "Pod", "namespace": P, "name": "checkout-2", "subresource": "binding",
                            "body": {"apiVersion": "v1", "kind": "Binding", "metadata": {"name": "checkout-2"}, "target": {"apiVersion": "v1", "kind": "Node", "name": "node-a"}}}]),
    "api-resize": ("op", [_patch("Pod", "checkout-1", {"spec": {"containers": [{"name": "app", "resources": {"requests": {"cpu": "750m"}}}]}}, patch_type="strategic", subresource="resize")]),
    "api-ephemeralcontainers": ("op", [_patch("Pod", "checkout-2", {"spec": {"ephemeralContainers": [{"name": "dbg", "image": "busybox:1.36"}]}}, patch_type="strategic", subresource="ephemeralcontainers")]),
    "api-approval": ("op", [{"verb": "update", "kind": "csr", "name": "csr-1", "subresource": "approval",
                             "body": {**CSR_APPROVAL, "status": {"conditions": [{"type": "Approved", "status": "True"}]}}}]),
    "api-token": ("op", [{"verb": "create", "kind": "ServiceAccount", "namespace": P, "name": "default", "subresource": "token"}]),
    "api-finalize": ("op", [{"verb": "update", "kind": "Namespace", "name": "stuck", "subresource": "finalize",
                             "body": {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": "stuck"}, "spec": {"finalizers": []}}}]),
    "api-log": ("read", [{"verb": "logs", "namespace": P, "name": "checkout-1"}]),
    "api-connect": ("op", [{"verb": "exec", "namespace": P, "name": "checkout-1", "command": ["true"]}, {"verb": "attach", "namespace": P, "name": "checkout-1"},
                           {"verb": "portforward", "namespace": P, "name": "checkout-1", "port": 5432}, {"verb": "proxy", "kind": "Pod", "namespace": P, "name": "checkout-1", "port": 9090, "path": "/metrics"}]),
    "api-crd": ("op", [_create("CustomResourceDefinition", "widgets.example.io", CRD, namespace=None), _create("Widget", "w1", {"spec": {"size": 3}}, apiVersion="example.io/v1")]),
    "api-aggregated": ("read", [{"verb": "list", "kind": "PodMetrics", "namespace": P}, {"verb": "get", "kind": "NodeMetrics", "name": "node-a"}]),
    "api-nonresource": ("read", [{"verb": "raw", "path": "/metrics"}, {"verb": "raw", "path": "/livez"}, {"verb": "raw", "path": "/.well-known/openid-configuration"},
                                 {"verb": "raw", "path": "/openid/v1/jwks"}]),
    "api-watch": ("read", [{"verb": "watch", "kind": "Deployment", "namespace": P, "name": "checkout", "timeoutSeconds": 1}]),
    "api-deletecollection": ("op", [{"verb": "deletecollection", "kind": "Job", "namespace": P, "options": {"labelSelector": "team=data", "propagationPolicy": "Background"}}]),
    "api-self-reviews": ("read", [{"verb": "can-i", "resourceVerb": "list", "kind": "secrets", "namespace": P}, {"verb": "can-i-list"}, {"verb": "whoami"}]),
    "api-reviews": ("op", [{"verb": "create", "kind": "TokenReview", "body": {"spec": {"token": SECRET_REF}}},
                           {"verb": "create", "kind": "SubjectAccessReview", "body": {"spec": {"user": "bob", "nonResourceAttributes": {"path": "/metrics", "verb": "get"}}}}]),
    "flux-reconcile": ("op", [_patch("Kustomization", "apps", REQUESTED), _patch("HelmRelease", "checkout", REQUESTED), _patch("GitRepository", "repo", REQUESTED)]),
    "flux-reconcile-options": ("op", [_patch("HelmRelease", "checkout", {"metadata": {"annotations": {
        "reconcile.fluxcd.io/requestedAt": "2026-12-09T10:00:00Z", "reconcile.fluxcd.io/forceAt": "2026-12-09T10:00:00Z",
        "reconcile.fluxcd.io/resetAt": "2026-12-09T10:00:00Z"}}}), _patch("GitRepository", "repo", REQUESTED), _patch("Kustomization", "apps", REQUESTED)]),
    "flux-suspend": ("op", [_patch("Kustomization", "apps", {"spec": {"suspend": True}}), _patch("HelmRelease", "checkout", {"spec": {"suspend": True}})]),
    "flux-resume": ("op", [_patch("Kustomization", "apps", {"spec": {"suspend": False}}), _patch("HelmRelease", "checkout", {"spec": {"suspend": False}})]),
    "helm-release-change": ("op", [_patch("HelmRelease", "checkout", {"spec": {"chart": {"spec": {"version": "1.4.2"}}, "values": {"replicaCount": 3}}})]),
    "helm-list": ("read", [{"verb": "list", "kind": "Secret", "namespace": P, "labelSelector": "owner=helm"}, {"verb": "list", "kind": "HelmRelease", "namespace": P}]),
}


def _secret(name, values, labels=None):
    data = {k: base64.b64encode(v.encode()).decode() for k, v in values.items()}
    return {"kind": "Secret", "type": "Opaque", "metadata": {"name": name, "namespace": P, "uid": f"uid-secret-{name}", "labels": labels or {}}, "data": data}


@pytest.fixture
def cluster(monkeypatch):
    fake = cf.CoverageClient({
        "Namespace": [{"kind": "Namespace", "metadata": {"name": n, "uid": f"uid-ns-{n}"}} for n in (P, "ari", "kube-system")],
        "Deployment": [fx.deployment("checkout")],
        "ReplicaSet": [fx.replicaset("checkout", 3, template_hash=fx.TEMPLATE_HASH, replicas=3)],
        "StatefulSet": [fx.statefulset("db")],
        "DaemonSet": [fx.daemonset("agent")],
        "Pod": [fx.pod("checkout-1"), fx.pod("checkout-2")],
        "Node": [fx.node("node-a")],
        "Service": [{"kind": "Service", "metadata": {"name": "checkout", "namespace": P, "uid": "uid-svc"}, "spec": {}}],
        "ConfigMap": [{"kind": "ConfigMap", "metadata": {"name": "app-config", "namespace": P, "uid": "uid-cm"}, "data": {"mode": "a"}}],
        "Secret": [_secret("db-creds", {"password": cf.SECRET_VALUE}),
                   _secret("sh.helm.release.v1.checkout.v3", {"release": "H4sI" + cf.SECRET_VALUE}, {"owner": "helm", "name": "checkout", "status": "deployed", "version": "3"})],
        "Event": [fx.event("BackOff", "checkout-1", "Back-off restarting failed container")],
        "PodMetrics": [fx.pod_metrics("checkout-1"), fx.pod_metrics("checkout-2")],
        "NodeMetrics": [{"metadata": {"name": "node-a"}, "usage": {"cpu": "2", "memory": "8Gi"}}],
    }, logs={"checkout-1": "started\n"})
    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: fake)
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "ari")
    now = [0.0]

    async def pause(seconds):
        now[0] += max(seconds, 0.5)

    monkeypatch.setattr(kube_read, "time", types.SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr(kube_read, "_pause", pause)
    return fake


# ---------------------------------------------------------------- the document itself


def test_the_matrix_parses_and_its_counts_match():
    ids = [r["id"] for r in ROWS]
    assert len(ids) > 100 and len(ids) == len(set(ids)), "row ids must be unique"
    counts = {s: sum(1 for r in ROWS if r["support"] == s) for s in SUPPORTS}
    stated = re.search(r"^Counts: (.+) \((\d+) rows\)\.$", DOC.read_text(), re.M)
    assert stated, "the Counts line is missing"
    assert stated.group(1) == ", ".join(f"{s} {counts[s]}" for s in SUPPORTS) and int(stated.group(2)) == len(ROWS)


def test_every_kubectl_command_and_subcommand_has_a_row():
    commands = {m.group(1) for r in ROWS for m in re.finditer(r"`kubectl ([a-z-]+)", r["kubectl"])}
    assert set(KUBECTL_COMMANDS) <= commands, sorted(set(KUBECTL_COMMANDS) - commands)
    text = " ".join(r["kubectl"] for r in ROWS)
    missing = [s for s in KUBECTL_SUBCOMMANDS if f"kubectl {s}" not in text]
    assert not missing, missing


def test_every_row_is_classified_consistently():
    for r in ROWS:
        assert r["support"] in SUPPORTS, r
        expected = {"read": "no", "generic": "yes", "typed": "yes"}.get(r["support"], "n/a")
        assert r["approval"] == expected, r
        if r["support"] in CHECKED:
            assert r["id"] in SHAPES, f"{r['id']}: a {r['support']} row needs a request shape the test checks"
            assert f"matrix[{r['id']}]" in r["tested"], r
            assert (SHAPES[r["id"]][0] == "read") == (r["support"] == "read"), r
        else:
            assert r["id"] not in SHAPES and r["how"] == "-" and r["tested"] == [], r
            assert len(r["notes"]) > 40, f"{r['id']}: a {r['support']} row says why"
        if r["support"] == "typed":
            assert "fallback" in r["how"], r
    assert set(SHAPES) == {r["id"] for r in ROWS if r["support"] in CHECKED}


def test_typed_rows_use_the_final_action_names():
    from k8s_agent.actions import ACTIONS

    for r in (r for r in ROWS if r["support"] == "typed"):
        typed = [n for group in re.findall(r"typed `([a-z_]+)`|and `([a-z_]+)`", r["how"]) for n in group if n]
        assert typed, f"{r['id']}: a typed row names its action"
        for name in typed:
            assert name in FINAL_TYPED, f"{r['id']}: {name} is not a final typed action name"
        assert all(name in ACTIONS for name in typed), f"{r['id']}: a typed row names only registered actions ({typed})"
    cited = {n for r in ROWS for n in re.findall(r"`([a-z_]+)`", r["how"])}
    assert set(FINAL_TYPED) - {"kube_operations"} <= cited, sorted(set(FINAL_TYPED) - {"kube_operations"} - cited)
    text = DOC.read_text()
    assert not [name for name in RETIRED_NAMES if name in text], "the matrix names an action by a name it no longer has"


def test_every_cited_test_exists():
    tests = ROOT / "tests"
    for r in ROWS:
        for ref in r["tested"]:
            if ref.startswith("matrix["):
                assert ref == f"matrix[{r['id']}]", ref
                continue
            path, _, name = ref.partition("::")
            source = (tests / path).read_text()
            assert re.search(rf"^(async )?def {re.escape(name)}\(", source, re.M), f"{r['id']}: {ref} does not exist"


# ---------------------------------------------------------------- each row's request shape, against the agent's code


@pytest.mark.asyncio
@pytest.mark.parametrize("row_id", sorted(SHAPES))
async def test_row(cluster, row_id):
    kind, requests = SHAPES[row_id]
    if kind == "read":
        for request in requests:
            verb = str(request["verb"]).lower().replace(" ", "-")
            assert kube_read._VERB_ALIASES.get(verb, verb) in kube_read.READ_VERBS + ("rollout-status",)
            result = await kube_read.kube_read(dict(request))
            assert "error" not in result, (request, result)
        return
    earlier: list = []
    for i, raw in enumerate(requests):
        op = await operations.normalize(cluster, raw, i, earlier)
        assert op["verb"] in operations.VERBS
        facts = operations.risk(op)
        assert facts["risk_tier"] in ("medium", "high", "critical") and isinstance(facts["reversible"], bool)
        earlier.append(op)
    # Nothing was sent: normalizing checks, it never writes or connects.
    assert cluster.creates == cluster.updates == cluster.collection_deletes == cluster.execs == cluster.forwards == cluster.proxies == []
    assert not [p for p in cluster.patches if not p.get("dry_run")] and not [d for d in cluster.deletes if not d.get("dry_run")]
