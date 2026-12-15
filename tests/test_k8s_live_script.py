"""scripts/k8s_agent_live_test.py against what it depends on, without a cluster: the RBAC it expects the
worker to have must be granted by docs/examples/k8s-rbac.yaml (a wildcard grant), the fixtures its scenarios name
must exist in deploy/k8s-agent-e2e/, every request it sends must pass the agent's own gate for the action it must
become (k8s_agent.actions), every typed action, generic verb and read must have a scenario, the guard on what it
approves must hold for typed and generic proposals, and the signed credentials it mints must be accepted by the
agent's own verifiers in src/common/a2a_server, also through the real app. All of these drift silently otherwise:
the rbac scenario once listed `delete pods` as denied after a change granted it.
"""

import argparse
import base64
import importlib.util
import json
import os
import sys
import types
from pathlib import Path

import pytest
import yaml

pytest.importorskip("httpx")

ROOT = Path(__file__).resolve().parents[1]


def _script():
    spec = importlib.util.spec_from_file_location("k8s_agent_live_test", ROOT / "scripts" / "k8s_agent_live_test.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


live = _script()


def _rbac_rules() -> list[tuple[str | None, dict]]:
    """(namespace or None for cluster-wide, rule) for every rule bound to the agent's ServiceAccount."""
    out = []
    for doc in yaml.safe_load_all((ROOT / "docs" / "examples" / "k8s-rbac.yaml").read_text()):
        if doc and doc.get("kind") in ("ClusterRole", "Role"):
            scope = None if doc["kind"] == "ClusterRole" else doc["metadata"]["namespace"]
            out.extend((scope, rule) for rule in doc.get("rules") or [])
    return out


def _matches(values: list, wanted: str) -> bool:
    """A rule's list holds `wanted`, or `*`."""
    return "*" in values or wanted in values


def _resource_matches(patterns: list, plural: str, subresource: str | None) -> bool:
    """RBAC's resource matching: `*` is every resource and every subresource, `pods/*` every subresource of pods,
    `*/scale` the scale subresource of everything, `pods` the pod itself and nothing below it."""
    wanted = f"{plural}/{subresource}" if subresource else plural
    for pattern in patterns:
        if pattern in ("*", wanted):
            return True
        if "/" in pattern:
            resource, _, sub = pattern.partition("/")
            if subresource and resource in ("*", plural) and sub in ("*", subresource):
                return True
    return False


def _url_matches(patterns: list, url: str) -> bool:
    """A non-resource URL rule: `*`, the exact path, or a prefix ending in `*` (`/openapi/*`)."""
    return any(p == "*" or p == url or (p.endswith("*") and url.startswith(p[:-1])) for p in patterns)


def _granted(entry: tuple, rules: list[tuple[str | None, dict]] | None = None) -> bool:
    """Whether the rules grant (verb, resource, scope[, subresource]) as the script writes them: a resource is
    `plural`, `plural.group` or `plural/name`, scope is `-A`, `-n=<namespace>` or empty (cluster-scoped), and a
    resource that starts with `/` is a non-resource URL."""
    verb, resource, scope, *sub = entry
    rules = _rbac_rules() if rules is None else rules
    namespace = scope[len("-n="):] if scope.startswith("-n=") else None
    if resource.startswith("/"):
        return any(
            rule_ns is None and _matches(rule.get("verbs", []), verb) and _url_matches(rule.get("nonResourceURLs", []), resource)
            for rule_ns, rule in rules
        )
    resource_name = None
    if "/" in resource:
        resource, resource_name = resource.split("/", 1)
    plural, _, group = resource.partition(".")
    for rule_ns, rule in rules:
        if rule_ns is not None and rule_ns != namespace:
            continue
        if not _matches(rule.get("apiGroups", []), group) or not _matches(rule.get("verbs", []), verb):
            continue
        if not _resource_matches(rule.get("resources", []), plural, sub[0] if sub else None):
            continue
        names = rule.get("resourceNames")
        if names and resource_name not in names:
            continue
        return True  # a rule without resourceNames covers every name
    return False


@pytest.mark.parametrize("entry", live.RBAC_ALLOWED, ids=lambda e: " ".join(filter(None, map(str, e))))
def test_what_the_rbac_scenario_expects_allowed_is_granted(entry):
    assert _granted(entry)


def test_the_rbac_scenario_covers_what_used_to_be_denied_and_the_non_resource_urls():
    """There is no deny list (the ClusterRole is a wildcard); these represent what a narrow grant would deny."""
    ns = f"-n={live.NAMESPACE}"
    expected = [
        ("get", "secrets", ns), ("list", "secrets", "-A"), ("create", "pods", ns, "exec"), ("create", "clusterroles.rbac.authorization.k8s.io", ""),
        ("patch", "nodes", ""), ("deletecollection", "configmaps", ns), ("delete", "persistentvolumes", ""), ("get", "nodes", "", "proxy"),
        ("get", "/metrics", ""), ("get", "/version", ""), ("get", "/openapi/v3", ""),
    ]
    assert [e for e in expected if e not in live.RBAC_ALLOWED] == []


def test_the_example_clusterrole_grants_everything_through_wildcards():
    rules = [rule for _scope, rule in _rbac_rules()]
    assert {"apiGroups": ["*"], "resources": ["*"], "verbs": ["*"]} in rules
    assert any(rule.get("nonResourceURLs") == ["*"] for rule in rules)


# The matcher itself, on rules that grant little, so that the test above cannot pass by matching everything.
_NARROW = [
    (None, {"apiGroups": ["apps"], "resources": ["deployments", "deployments/scale"], "verbs": ["get", "patch"]}),
    (None, {"apiGroups": [""], "resources": ["pods/*"], "verbs": ["create"]}),
    (None, {"apiGroups": ["*"], "resources": ["*/scale"], "verbs": ["update"]}),
    (None, {"apiGroups": [""], "resources": ["configmaps"], "resourceNames": ["coredns"], "verbs": ["get"]}),
    (None, {"nonResourceURLs": ["/version", "/openapi/*"], "verbs": ["get"]}),
    ("team-a", {"apiGroups": [""], "resources": ["secrets"], "verbs": ["*"]}),
]


@pytest.mark.parametrize(
    ("entry", "granted"),
    [
        (("get", "deployments.apps", "-A"), True),
        (("patch", "deployments.apps", "-n=x", "scale"), True),
        (("delete", "deployments.apps", "-n=x"), False),
        (("patch", "statefulsets.apps", "-n=x"), False),
        (("get", "deployments.apps", "-n=x", "status"), False),
        (("create", "pods", "-n=x", "exec"), True),
        (("create", "pods", "-n=x"), False),  # pods/* is the subresources, not the pod
        (("get", "pods", "-n=x", "exec"), False),
        (("update", "statefulsets.apps", "-n=x", "scale"), True),
        (("update", "statefulsets.apps", "-n=x"), False),
        (("get", "configmaps/coredns", "-n=kube-system"), True),
        (("get", "configmaps/other", "-n=kube-system"), False),
        (("get", "/version", ""), True),
        (("get", "/openapi/v3", ""), True),
        (("get", "/metrics", ""), False),
        (("create", "/version", ""), False),
        (("get", "secrets", "-n=team-a"), True),
        (("get", "secrets", "-n=team-b"), False),
        (("get", "secrets", "-A"), False),
    ],
)
def test_the_rbac_matcher_reads_wildcards_subresources_names_urls_and_namespaces(entry, granted):
    assert _granted(entry, _NARROW) is granted


def _fixtures() -> dict:
    docs = yaml.safe_load_all((ROOT / "deploy" / "k8s-agent-e2e" / "fixtures.yaml").read_text())
    return {(d["kind"], d["metadata"]["name"]): d for d in docs if d}


@pytest.mark.parametrize(
    "kind,name",
    [
        ("Deployment", "e2e-plain"),
        ("PodDisruptionBudget", "e2e-plain-pdb"),
        ("StatefulSet", "e2e-sts"),
        ("DaemonSet", "e2e-ds"),
    ],
)
def test_the_write_scenarios_have_their_fixtures(kind, name):
    obj = _fixtures().get((kind, name))
    assert obj is not None and obj["metadata"]["namespace"] == live.NAMESPACE


def test_the_statefulset_restart_scenario_has_its_fixture():
    """It was the refusal scenario's fixture; a restart of e2e-sts is proposed through the generic path now."""
    assert _fixtures()[("StatefulSet", "e2e-sts")]["metadata"]["namespace"] == live.NAMESPACE


def test_the_disk_fixture_makes_the_pvc_the_scenarios_name():
    sts = _fixtures()[("StatefulSet", live.DISK_STS)]
    [template] = sts["spec"]["volumeClaimTemplates"]
    assert sts["metadata"]["namespace"] == live.NAMESPACE and sts["spec"]["replicas"] == 1
    assert f"{template['metadata']['name']}-{live.DISK_STS}-0" == live.DISK_PVC
    assert template["spec"]["resources"]["requests"]["storage"] == "1Gi"


def test_the_late_approval_volume_uses_the_fixtures_own_storageclass():
    fixtures = _fixtures()
    sc = fixtures[("StorageClass", live.VOL_CLASS)]
    assert sc["allowVolumeExpansion"] is True and "namespace" not in sc["metadata"]
    sts = fixtures[("StatefulSet", live.VOL_STS)]
    [template] = sts["spec"]["volumeClaimTemplates"]
    assert sts["metadata"]["namespace"] == live.NAMESPACE
    assert f"{template['metadata']['name']}-{live.VOL_STS}-0" == live.VOL_PVC
    assert template["spec"]["storageClassName"] == live.VOL_CLASS


def test_the_ambiguous_statefulset_would_name_the_disk_pvc():
    """late_pvc_ambiguous creates StatefulSet AMBIGUOUS_STS with claim template `data-e2e`: its PVC 0 must be
    named exactly like the disk fixture's, and no fixture may already be called that."""
    assert f"data-e2e-{live.AMBIGUOUS_STS}-0" == live.DISK_PVC
    assert ("StatefulSet", live.AMBIGUOUS_STS) not in _fixtures()


def test_the_memory_fixture_restarts_on_a_memory_resize():
    """late_resize_pod_usage resizes e2e-memuse's memory in place; resize_pod refuses that under NotRequired."""
    [container] = _fixtures()[("Deployment", "e2e-memuse")]["spec"]["template"]["spec"]["containers"]
    assert {"resourceName": "memory", "restartPolicy": "RestartContainer"} in container["resizePolicy"]


def test_the_cronjob_fixture_never_fires_on_its_own_and_its_job_ends():
    cron = _fixtures()[("CronJob", "e2e-cron")]
    assert cron["metadata"]["namespace"] == live.NAMESPACE and cron["spec"]["schedule"] == "0 0 1 1 *"
    job = cron["spec"]["jobTemplate"]["spec"]
    assert job["template"]["spec"]["restartPolicy"] == "Never" and job["template"]["spec"]["containers"][0]["name"] == "run"


def test_every_scenario_says_what_it_checks():
    assert all((fn.__doc__ or "").strip() for fn in live.SCENARIOS.values())


_FAILED = "Completing activity as failed ({'activity_id': '3', 'attempt': 1, 'workflow_id': '%s', 'workflow_type': 'AriAgentWorkflow'})"


def test_a_refusal_is_read_from_the_worker_log_in_either_shape():
    old = "\n".join([_FAILED % "t-1", "Traceback (most recent call last):", '  File "x.py", line 1, in run',
                     "RuntimeError: apply_approved_change: the cluster changed (a). Nothing was changed."])
    new = "\n".join([_FAILED % "t-2", "Traceback (most recent call last):",
                     "common.capabilities_base.StepRefused: apply_approved_change: the cluster changed (b). Nothing was changed.",
                     "", "The above exception was the direct cause of the following exception:", "",
                     "temporalio.exceptions.ApplicationError: StepRefused: apply_approved_change: the cluster changed (b). Nothing was changed."])
    other = "\n".join([_FAILED % "t-3", "RuntimeError: apply_approved_change: someone else's task."])
    logs = "\n".join([old, new, other])
    assert live._refusals_in(logs, "t-1") == ["the cluster changed (a). Nothing was changed."]
    assert live._refusals_in(logs, "t-2") == ["the cluster changed (b). Nothing was changed."]
    assert live._refusals_in(logs, "t-9") == []


@pytest.mark.parametrize(
    ("url", "proxied"),
    [
        ("http://127.0.0.1:18001/api/v1/namespaces/insightfinder/services/ari-k8s-api:80/proxy", True),
        ("http://127.0.0.1:18001/api/v1/namespaces/insightfinder/services/ari-k8s-api:80/proxy/", True),
        ("http://127.0.0.1:18002", False),
    ],
)
def test_a_restart_needs_no_port_forward_through_the_service_proxy(monkeypatch, url, proxied):
    monkeypatch.setenv("ARI_BASE_URL", url)
    assert live._through_service_proxy() is proxied
    if proxied:
        with live._port_forward("insightfinder", "ari-k8s-api") as reached:
            assert reached == url.rstrip("/")



# ---------------------------------------------------------------- the typed and generic scenarios' fixtures


def test_the_fixture_secret_holds_the_value_the_script_looks_for():
    secret = _fixtures()[("Secret", "e2e-secret")]
    assert secret["metadata"]["namespace"] == live.NAMESPACE and secret["stringData"] == {"token": live.SECRET_FIXTURE}
    assert live.SECRET_FIXTURE != live.SECRET_CREATED  # the created Secret's value is not a fixture's


def test_the_exec_pod_has_a_shell_and_reads_the_fixture_secret_into_its_environment():
    pod = _fixtures()[("Pod", live.EXEC_POD)]
    [container] = pod["spec"]["containers"]
    assert pod["metadata"]["namespace"] == live.NAMESPACE and container["name"] == "shell" and container["command"][0] == "sleep"
    assert container["image"].startswith("busybox")  # the pause image has no shell
    [env] = container["env"]
    assert env["name"] == "E2E_FIXTURE_SECRET" and env["valueFrom"]["secretKeyRef"] == {"name": "e2e-secret", "key": "token"}


def test_the_bulk_configmaps_are_the_only_objects_under_the_deletecollection_selector():
    label, _, value = live.BULK_SELECTOR.partition("=")
    labelled = sorted(name for (kind, name), doc in _fixtures().items() if (doc["metadata"].get("labels") or {}).get(label) == value)
    assert labelled == live.BULK
    assert all(_fixtures()[("ConfigMap", name)]["metadata"]["namespace"] == live.NAMESPACE for name in live.BULK)


def test_the_scale_statefulset_has_no_volumes_to_leave_behind():
    sts = _fixtures()[("StatefulSet", live.SCALE_STS)]
    assert sts["metadata"]["namespace"] == live.NAMESPACE and sts["spec"]["replicas"] == 1
    assert "volumeClaimTemplates" not in sts["spec"] and "volumes" not in sts["spec"]["template"]["spec"]


def test_the_chart_free_agent_gives_only_its_worker_the_sealing_key_and_names_its_own_objects():
    """Without the sealing key every generic proposal is refused (refusal.sealing_key_missing); the API process never reads it."""
    docs = [d for d in yaml.safe_load_all((ROOT / "deploy" / "k8s-agent-e2e" / "agent.yaml").read_text()) if d]
    deployments = {d["metadata"]["name"]: d["spec"]["template"]["spec"]["containers"][0] for d in docs if d["kind"] == "Deployment"}
    worker = {e["name"]: e for e in deployments["ari-k8s-worker"]["env"]}
    assert worker["K8S_AGENT_SEALING_KEY"]["valueFrom"]["secretKeyRef"] == {"name": "ari-k8s-agent-sealing", "key": "key"}
    assert worker["K8S_AGENT_SELF_NAMESPACE"]["value"] == "ari-k8s-agent"
    assert {"ari-k8s-api", "ari-k8s-worker"} <= set(worker["K8S_AGENT_SELF_NAMES"]["value"].split(","))
    assert "K8S_AGENT_SEALING_KEY" not in {e["name"] for e in deployments["ari-k8s-api"]["env"]}


def test_no_fixture_leaves_the_e2e_namespace():
    """Namespaced fixtures all live in ari-k8s-e2e; the only cluster-scoped ones are the namespace and the StorageClass."""
    outside = [key for key, doc in _fixtures().items() if doc["metadata"].get("namespace") not in (live.NAMESPACE,)]
    assert sorted(outside) == [("Namespace", live.NAMESPACE), ("StorageClass", live.VOL_CLASS)]


# ---------------------------------------------------------------- the guard on what the script approves


def _generic(**overrides) -> dict:
    pending = {
        "action": "kube_operations", "verbs": ["create"], "touches_agent_itself": False,
        "targets": [{"apiVersion": "v1", "kind": "ConfigMap", "namespace": live.NAMESPACE, "name": "e2e-generic"}],
    }
    return {**pending, **overrides}


def test_the_guard_passes_exactly_the_expected_operation():
    assert live._guard(_generic(), verbs=["create"], kinds=["ConfigMap"], names=["e2e-generic"]) is None
    assert live._guard(_generic(verbs=["update"]), verbs=[{"patch", "update"}], kinds=["ConfigMap"]) is None


@pytest.mark.parametrize(
    ("pending", "expect", "said"),
    [
        (_generic(action="scale"), {}, "kube_operations"),
        (_generic(verbs=["delete"]), {}, "verbs"),
        (_generic(verbs=["create", "delete"]), {}, "verbs"),
        (_generic(), {"kinds": ["Secret"]}, "kinds"),
        (_generic(), {"names": ["other"]}, "names"),
        (_generic(targets=[{"kind": "ConfigMap", "namespace": "kube-system", "name": "e2e-generic"}]), {}, "kube-system"),
        (_generic(targets=[{"kind": "ConfigMap", "namespace": None, "name": "e2e-generic"}]), {}, "None"),
        (_generic(touches_agent_itself=True), {}, "agent itself"),
    ],
)
def test_the_guard_refuses_anything_else(pending, expect, said):
    wanted = {"verbs": ["create"], "kinds": ["ConfigMap"], **expect}
    assert said in live._guard(pending, **wanted)


def test_a_cluster_scoped_target_passes_only_in_a_cluster_scoped_scenario_that_names_it():
    """Stricter than a namespace check alone: with the flag, a cluster-scoped target must also be named by the scenario
    (a cluster-scoped scenario with no names would otherwise approve any cluster-scoped object)."""
    node = _generic(verbs=["patch"], targets=[{"kind": "Node", "namespace": None, "name": "ip-10-0-0-1"}])
    assert live._guard(node, verbs=["patch"], kinds=["Node"]) is not None
    assert live._guard(node, verbs=["patch"], kinds=["Node"], cluster=True) is not None
    assert live._guard(node, verbs=["patch"], kinds=["Node"], names=["ip-10-0-0-2"], cluster=True) is not None
    assert live._guard(node, verbs=["patch"], kinds=["Node"], names=["ip-10-0-0-1"], cluster=True) is None


def test_a_generic_proposal_the_guard_refuses_is_cancelled_not_left_paused(monkeypatch):
    cancelled = []
    task = {"id": "t1", "status": {"state": "TASK_STATE_INPUT_REQUIRED"}}
    monkeypatch.setattr(live, "_propose", lambda prompt: (task, _generic(verbs=["delete"])))
    monkeypatch.setattr(live, "_cancel", lambda task_id: cancelled.append(task_id) or "TASK_STATE_CANCELED")
    _, pending, why = live._propose_checked("create it", verbs=["create"], kinds=["ConfigMap"])
    assert pending is None and "not approved" in why and cancelled == ["t1"]


def test_a_refusal_scenario_that_gets_a_proposal_cancels_it_and_fails(monkeypatch):
    cancelled = []
    task = {"id": "t2", "status": {"state": "TASK_STATE_INPUT_REQUIRED"}}
    monkeypatch.setattr(live, "_run", lambda prompt, **options: (task, 1.0))
    monkeypatch.setattr(live, "_cancel", lambda task_id: cancelled.append(task_id) or "TASK_STATE_CANCELED")
    ok, _ = live._no_proposal("shrink it", lambda: "1Gi")
    assert ok is False and cancelled == ["t2"]


# ---------------------------------------------------------------- the canary check


def test_the_canary_check_sees_every_form_of_every_value_and_ignores_the_request():
    for value in (live.CANARY, live.SECRET_FIXTURE, live.SECRET_CREATED):
        for form in live._forms(value):
            assert live._leaks({"artifacts": [{"parts": [{"data": {"x": f"a {form} b"}}]}]})
    padded = base64.b64encode(live.SECRET_CREATED.encode()).decode()
    assert live._leaks({"status": {"message": {"parts": [{"text": padded}]}}})
    request = {"role": "ROLE_USER", "parts": [{"text": f"create a Secret with token {live.SECRET_CREATED}"}]}
    echoed = {"role": "ROLE_AGENT", "parts": [{"text": f"done: {live.SECRET_CREATED}"}]}
    assert not live._leaks({"history": [request]})
    assert live._leaks({"history": [request, echoed]})
    assert not live._leaks({"artifacts": [{"parts": [{"data": {"token": "[MASKED len<64 hmac=1a2b3c4d]"}}]}]})


# ---------------------------------------------------------------- the scenarios' own bookkeeping


def test_every_scenario_name_is_listed_once_and_no_removed_scenario_is_left():
    names = list(live.SCENARIOS)
    assert len(names) == len(set(names))
    removed = {"refuse_zero", "refuse_memory_decrease", "clamp", "clamp_sidecar", "refuse_statefulset_change", "refuse_protected_namespace",
               "refuse_self", "refuse_node_change", "refuse_pvc_helm", "admission_policy", "late_protected", "late_memory_usage",
               "late_resize_pod_usage", "late_delete_pod_last_ready", "late_pvc_helm_marked", "late_pvc_extra_owner", "late_pvc_operator",
               "late_pvc_ambiguous", "late_pvc_owner_gone", "generic_configmap", "generic_secret", "generic_deletecollection",
               "generic_statefulset_scale"}
    assert removed.isdisjoint(names)


def test_the_script_names_no_protected_workload_setting_or_admission_policy():
    source = (ROOT / "scripts" / "k8s_agent_live_test.py").read_text()
    assert "K8S_AGENT_PROTECTED" not in source and "ValidatingAdmissionPolicy" not in source


CLUSTER_SCENARIOS = ("node_cordon", "node_drain", "node_taint", "namespace_create_delete", "crd_delete", "csr_approve_deny",
                     "cluster_admin_binding_never_approved", "gen_clusterrole", "gen_priorityclass", "flagz", "reviews", "writes_switch",
                     "node_label", "para_taint", "para_cordon", "para_namespace")


@pytest.mark.parametrize("scenario", CLUSTER_SCENARIOS)
def test_scenarios_that_touch_a_cluster_scoped_object_need_the_cluster_scope_flag(monkeypatch, scenario):
    monkeypatch.setattr(live, "_kubectl", lambda *args: (_ for _ in ()).throw(AssertionError(f"kubectl {args} before the flag check")))
    ok, note = live.SCENARIOS[scenario](argparse.Namespace(allow_writes=True, allow_cluster_scope=False))
    assert ok is None and "--allow-cluster-scope" in note


def test_signed_approval_scenarios_are_skipped_without_signed_approvals(monkeypatch):
    monkeypatch.delenv("E2E_APPROVAL_PRIVATE_KEY_FILE", raising=False)
    args = argparse.Namespace(allow_writes=True, allow_cluster_scope=False)
    for scenario in ("approval_unsigned", "approval_replay"):
        ok, note = live.SCENARIOS[scenario](args)
        assert ok is None and "E2E_APPROVAL_PRIVATE_KEY_FILE" in note


# ---------------------------------------------------------------- signed credentials against the agent's own verifiers
# The script writes the recipe of docs/K8S_AGENT_INTERFACE.md section 3 out again; these tests are what stops the script
# and src/common/a2a_server from drifting apart.

pytest.importorskip("cryptography")

from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat  # noqa: E402

from common.a2a_server.approval_token import ApprovalVerifier, content_digest  # noqa: E402
from common.a2a_server.jws import KeyConfigError, TokenError  # noqa: E402
from common.a2a_server.request_token import RequestTokenVerifier  # noqa: E402
from common.settings import Settings  # noqa: E402

ISSUER = "k8s-live-test-issuer"
AUDIENCE = "https://k8s-agent.test"
# What the agent's artifact looks like after the A2A round trip: whole numbers are doubles, text is not ASCII.
PENDING = {
    "id": "pa-1", "action": "kube_operations", "namespace": None, "risk_tier": "high", "reversible": False,
    "targets": [{"kind": "ConfigMap", "namespace": "ari-k8s-e2e", "name": "e2e-generic"}], "after": {"replicas": 5.0},
    "ratio": 0.5, "note": "café", "dry_run": [{"index": 1.0, "status": "ok"}],
}


@pytest.fixture
def keys(tmp_path, monkeypatch, capsys):
    """A throwaway key pair per signature, made by the script's own helper, and the environment that points at them."""
    assert live._make_keys(tmp_path) == 0
    capsys.readouterr()
    monkeypatch.setenv("E2E_JWT_PRIVATE_KEY_FILE", str(tmp_path / "request-signing-key.pem"))
    monkeypatch.setenv("E2E_JWT_ISSUER", ISSUER)
    monkeypatch.setenv("E2E_JWT_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("E2E_APPROVAL_PRIVATE_KEY_FILE", str(tmp_path / "approval-signing-key.pem"))
    monkeypatch.setenv("E2E_APPROVER", "carol@example.com")
    monkeypatch.delenv("ARI_API_KEY", raising=False)
    return tmp_path


def _settings(keys_dir) -> Settings:
    return Settings(
        _env_file=None,
        agent_public_url=AUDIENCE,
        agent_auth_mode="jwt",
        agent_jwt_public_keys=(keys_dir / "request-signing-public.pem").read_text(),
        agent_jwt_issuers=ISSUER,
        agent_approval_public_keys=(keys_dir / "approval-signing-public.pem").read_text(),
    )


def _claims(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


def test_make_keys_writes_two_distinct_key_pairs_and_prints_no_private_key(tmp_path, capsys):
    assert live._make_keys(tmp_path / "keys") == 0
    shown = capsys.readouterr().out
    names = sorted(p.name for p in (tmp_path / "keys").iterdir())
    assert names == ["approval-signing-key.pem", "approval-signing-public.pem", "request-signing-key.pem", "request-signing-public.pem"]
    for private in ("approval-signing-key.pem", "request-signing-key.pem"):
        body = (tmp_path / "keys" / private).read_text()
        assert body.startswith("-----BEGIN PRIVATE KEY") and oct((tmp_path / "keys" / private).stat().st_mode & 0o777) == "0o600"
        assert body.strip().splitlines()[1] not in shown
        assert "BEGIN PRIVATE KEY" not in shown
    assert (tmp_path / "keys" / "request-signing-public.pem").read_text() != (tmp_path / "keys" / "approval-signing-public.pem").read_text()
    assert "E2E_JWT_PRIVATE_KEY_FILE=" in shown and "E2E_APPROVAL_PRIVATE_KEY_FILE=" in shown


def test_make_keys_never_overwrites_a_key(tmp_path):
    live._make_keys(tmp_path)
    before = (tmp_path / "approval-signing-key.pem").read_bytes()
    with pytest.raises(SystemExit, match="refusing to overwrite"):
        live._make_keys(tmp_path)
    assert (tmp_path / "approval-signing-key.pem").read_bytes() == before


def test_main_makes_keys_without_a_cluster_or_a_context(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("KUBE_CONTEXT", raising=False)
    monkeypatch.setattr("sys.argv", ["k8s_agent_live_test.py", "--make-keys", str(tmp_path / "k")])
    assert live.main() == 0
    assert (tmp_path / "k" / "request-signing-key.pem").is_file()
    capsys.readouterr()


def test_a_key_that_is_not_ed25519_is_refused_without_showing_it(tmp_path, monkeypatch):
    path = tmp_path / "ec.pem"
    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
    path.write_bytes(pem)
    monkeypatch.setattr(live, "_private_keys", {})
    with pytest.raises(SystemExit) as refused:
        live._private_key(str(path))
    assert "Ed25519" in str(refused.value) and pem.decode().splitlines()[1] not in str(refused.value)
    path.write_text("not a key")
    with pytest.raises(SystemExit, match="cannot read an unencrypted PEM private key"):
        live._private_key(str(path))


def test_the_request_token_is_accepted_by_the_agents_verifier_once(keys):
    verifier = RequestTokenVerifier(_settings(keys))
    token = live._headers()["Authorization"].removeprefix("Bearer ")
    caller = verifier.verify(token)
    assert (caller.issuer, caller.subject) == (ISSUER, "k8s-agent-live-test")
    claims = _claims(token)
    assert claims["aud"] == AUDIENCE and 0 < claims["exp"] - claims["iat"] <= 300
    with pytest.raises(TokenError) as replay:
        verifier.verify(token)
    assert replay.value.reason == "replayed"


def test_every_request_gets_a_new_token_and_no_api_key(keys):
    first, second = live._headers(), live._headers()
    assert "x-api-key" not in first and first["A2A-Version"] == "1.0"
    assert _claims(first["Authorization"].split()[1])["jti"] != _claims(second["Authorization"].split()[1])["jti"]


def test_without_key_files_the_script_sends_the_api_key_as_before(monkeypatch):
    for name in [n for n in os.environ if n.startswith("E2E_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("ARI_API_KEY", "a-key")
    assert live._headers() == {"x-api-key": "a-key", "A2A-Version": "1.0", "Content-Type": "application/json"}
    assert live._confirmation({"id": "t"}, "pa-1") == {"id": "pa-1"}


def test_a_token_signed_by_another_key_is_refused_by_the_agent(keys):
    verifier = RequestTokenVerifier(_settings(keys))
    token = live._wrong_credentials()["Authorization"].removeprefix("Bearer ")
    with pytest.raises(TokenError) as refused:
        verifier.verify(token)
    assert refused.value.reason == "bad_signature"


def test_the_approval_token_is_accepted_by_the_agents_verifier_and_names_the_approver(keys):
    task = {"id": "task-1", "artifacts": [{"name": "pending_action", "parts": [{"data": PENDING}]}]}
    block = live._confirmation(task, "pa-1")
    assert set(block) == {"id", "approval_token"} and block["id"] == "pa-1"
    verifier = ApprovalVerifier(_settings(keys))
    approval = verifier.verify(block["approval_token"], "task-1", "pa-1", PENDING, {})
    assert (approval.approver, approval.pending_action_id, approval.digest) == ("carol@example.com", "pa-1", content_digest(PENDING))
    claims = _claims(block["approval_token"])
    assert claims["aud"] == AUDIENCE and 0 < claims["exp"] - claims["iat"] <= 300 and claims["task_id"] == "task-1"
    with pytest.raises(TokenError) as again:  # one approval, one use
        verifier.verify(block["approval_token"], "task-1", "pa-1", PENDING, {})
    assert again.value.reason in ("already_confirmed", "replayed")


@pytest.mark.parametrize(
    "data",
    [
        PENDING,
        {"id": "x", "n": 3.0, "big": 2.0**60, "neg": -0.0, "list": [1.0, 1.5, True, None, "1.0"], "unicode": "☃ é \U0001f600"},
        {"id": "y", "nested": {"b": 2.0, "a": [{"z": 1.0, "y": {}}]}, "empty": []},
        {"id": "b2c1", "action": "scale", "target": {"kind": "Deployment", "namespace": "shop", "name": "checkout"},
         "after": {"replicas": 5.0}, "ratio": 0.5, "note": "café"},
    ],
)
def test_the_scripts_digest_is_the_agents_digest(data):
    assert live._content_digest(data) == content_digest(data)


def test_the_script_reproduces_the_documented_worked_example():
    # The example of docs/K8S_AGENT_INTERFACE.md section 3.5 (and tests/test_a2a_security_approvals.py EXAMPLE).
    example = {"id": "b2c1", "action": "scale", "target": {"kind": "Deployment", "namespace": "shop", "name": "checkout"},
               "after": {"replicas": 5.0}, "ratio": 0.5, "note": "café"}
    assert live._content_digest(example) == "sha256:a05f3e247ec7c24081af2d5bbd55cad22c98689263e50475b140e71c0fb7ea70"


def test_an_approval_over_content_the_person_did_not_see_is_refused(keys):
    task = {"id": "task-1", "artifacts": [{"name": "pending_action", "parts": [{"data": PENDING}]}]}
    token = live._confirmation(task, "pa-1")["approval_token"]
    swapped = {**PENDING, "risk_tier": "low"}
    with pytest.raises(TokenError) as refused:
        ApprovalVerifier(_settings(keys)).verify(token, "task-1", "pa-1", swapped, {})
    assert refused.value.reason == "wrong_digest"


def test_an_approval_signed_with_the_request_key_is_refused(keys, monkeypatch):
    monkeypatch.setenv("E2E_APPROVAL_PRIVATE_KEY_FILE", str(keys / "request-signing-key.pem"))
    task = {"id": "task-1", "artifacts": [{"name": "pending_action", "parts": [{"data": PENDING}]}]}
    token = live._confirmation(task, "pa-1")["approval_token"]
    settings = _settings(keys)
    verifier = ApprovalVerifier(settings, RequestTokenVerifier(settings).keys)
    with pytest.raises(TokenError) as refused:
        verifier.verify(token, "task-1", "pa-1", PENDING, {})
    assert refused.value.reason == "signed_with_request_key"


def test_an_id_the_task_never_proposed_is_signed_over_what_it_did_propose(keys, monkeypatch):
    """gate_wrong_id and gate_cross_task send ids that are not the task's: the agent's refusal must be the one
    that decides, so the token is well formed and covers a real proposal."""
    other = {**PENDING, "id": "pa-other"}
    monkeypatch.setitem(live._proposals, "pa-other", other)
    task = {"id": "task-1", "artifacts": [{"name": "pending_action", "parts": [{"data": PENDING}]}]}
    assert _claims(live._confirmation(task, "not-pa-1")["approval_token"])["digest"] == content_digest(PENDING)
    assert _claims(live._confirmation(task, "pa-other")["approval_token"])["digest"] == content_digest(other)


def test_a_private_key_where_a_public_one_belongs_stops_the_agent(keys, monkeypatch):
    from tests.a2a_security_fakes import FakeTemporal, make_client, reset_caches

    try:
        with pytest.raises(KeyConfigError):
            make_client(monkeypatch, FakeTemporal(), AGENT_APPROVAL_PUBLIC_KEYS_FILE=str(keys / "approval-signing-key.pem"))
    finally:
        reset_caches()


# The real app, with Temporal scripted, driven by the script's own send / wait / approve functions.


@pytest.fixture
def agent(keys, monkeypatch):
    from tests.a2a_security_fakes import AUDIENCE as APP_AUDIENCE, ISSUER as APP_ISSUER, PENDING as APP_PENDING, FakeTemporal, make_client, reset_caches

    second = {"id": "pa2", "action": "trigger_build", "job": "deploy/checkout", "parameters": {"replicas": 6}}
    temporal = FakeTemporal(confirmed_results=[{"status": "needs_approval", "message": "one more", "pending_action": second}])
    client = make_client(
        monkeypatch, temporal,
        AGENT_AUTH_MODE="jwt",
        AGENT_JWT_PUBLIC_KEYS=(keys / "request-signing-public.pem").read_text(),
        AGENT_JWT_ISSUERS=APP_ISSUER,
        AGENT_APPROVAL_PUBLIC_KEYS=(keys / "approval-signing-public.pem").read_text(),
    )
    monkeypatch.setenv("E2E_JWT_ISSUER", APP_ISSUER)
    monkeypatch.setenv("E2E_JWT_AUDIENCE", APP_AUDIENCE)
    monkeypatch.setenv("ARI_BASE_URL", "http://testserver")
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("LLM_API_KEY", "planted-llm-key-for-this-test")
    monkeypatch.setattr(live, "POLL_SECONDS", 0.01)

    def post(url, **kwargs):
        kwargs.get("json", {}).pop("configuration", None)  # answer once the run ends: a background run would outlive the test client's loop
        kwargs.pop("timeout", None)
        return client.post(url, **kwargs)

    def get(url, **kwargs):
        kwargs.pop("timeout", None)  # the test client has none of its own to set
        return client.get(url, **kwargs)

    monkeypatch.setattr(live.httpx, "post", post)
    monkeypatch.setattr(live.httpx, "get", get)
    monkeypatch.setattr(live, "_cleared", {APP_PENDING["id"]})  # the proposal the scenario's guard passed
    yield temporal, APP_PENDING
    reset_caches()


@pytest.mark.parametrize("replay", ["the same signed block", "a fresh token for the same proposal"])
def test_the_script_proposes_waits_and_approves_through_the_real_app_with_signed_credentials(agent, replay):
    temporal, pending = agent
    task, _ = live._wait(live._send("scale checkout", live._config())["id"])
    assert task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert live._artifact(task, "pending_action")["id"] == pending["id"]

    artifact, data = live._pending_with_id(task, "pa1")
    assert artifact["metadata"]["digest"] == live._content_digest(data)  # the agent published what the script computes

    block = live._confirmation(task, "pa1")
    paused_again, _ = live._wait(live._send_approval(task, "pa1", confirmation=block)["id"])
    assert paused_again["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"  # the first change ran; a second proposal waits
    [confirmed] = temporal.confirmations
    approval = confirmed["config"]["verified_approval"]
    assert approval["approver"] == "carol@example.com" and approval["pending_action_id"] == "pa1"

    # Replayed, either way: refused, and nothing more runs. The task keeps waiting on its second proposal (a refused
    # confirmation used to end the task, which let one bad request cost a pending approval).
    state, done = live._approval_after(paused_again, "pa1", confirmation=block if replay.startswith("the same") else None)
    assert state == "TASK_STATE_INPUT_REQUIRED" and "already been confirmed" in live._status_text(done)
    assert len(temporal.confirmations) == 1


def test_a_request_that_carries_a_secret_value_is_not_a_leak_but_an_agent_that_echoes_it_is(agent):
    """The app does not return the request message with the task (no history), so a request that carries a value passes
    the canary check on its own; an agent that echoed the value in its reply would not."""
    temporal, _ = agent
    task, _ = live._wait(live._send(f"create a Secret with the key token set to {live.SECRET_CREATED}", live._config())["id"])
    assert not live._leaks(task)
    echoed = json.loads(json.dumps(task))
    echoed["status"]["message"]["parts"].append({"text": f"done: {live.SECRET_CREATED}"})
    assert live._leaks(echoed)


def test_a_confirmation_without_a_token_or_over_other_content_is_refused_and_the_task_keeps_waiting(agent):
    temporal, _ = agent
    task, _ = live._wait(live._send("scale checkout", live._config())["id"])
    state, done = live._approval_after(task, "pa1", confirmation={"id": "pa1"})
    assert state == "TASK_STATE_INPUT_REQUIRED" and "approval_token" in live._status_text(done)

    task, _ = live._wait(live._send("scale checkout", live._config())["id"])
    tampered = json.loads(json.dumps(task))
    tampered["artifacts"][0]["parts"][0]["data"]["parameters"]["replicas"] = 6.0
    state, done = live._approval_after(task, "pa1", confirmation=live._confirmation(tampered, "pa1"))
    assert state == "TASK_STATE_INPUT_REQUIRED" and "does not match the content" in live._status_text(done)
    assert temporal.confirmations == []


def test_the_agent_refuses_a_request_the_script_did_not_sign_and_a_token_it_used_twice(agent, monkeypatch):
    first = live._http_status(lambda: live.httpx.get("http://testserver/tasks/nope", headers=live._wrong_credentials()))
    assert first == 401
    used = {"A2A-Version": "1.0", "Authorization": f"Bearer {live._request_token()}"}
    codes = [live._http_status(lambda: live.httpx.get("http://testserver/tasks/nope", headers=used)) for _ in range(2)]
    assert codes[0] not in (401, 500) and codes[1] == 401


# ---------------------------------------------------------------- scenarios run against a stand-in for the agent and the cluster
# They cannot run without a cluster, so this is what keeps them from failing on a typo: each scenario runs start to end
# against a scripted agent (the proposal it would make, what approving it does) and a dictionary for a cluster.


def _task(state="TASK_STATE_COMPLETED", **artifacts) -> dict:
    return {"id": "t1", "contextId": "c1", "status": {"state": state}, "artifacts": [
        {"name": name, "parts": [{"data": data}]} for name, data in artifacts.items()
    ]}


def _b64(value: str) -> str:
    return base64.b64encode(value.encode()).decode()


class World:
    """A scripted agent over a dictionary cluster: each request (looked up in the script's PROMPTS) becomes the proposal
    the agent would make, with the action, verbs, targets and categories the agent's documentation gives it, and
    approving it applies its effect."""

    def __init__(self, monkeypatch, *, secret_shown=False):
        for name in [n for n in os.environ if n.startswith("E2E_")]:
            monkeypatch.delenv(name)  # an exported approval key would sign what this stand-in agent never checks
        self.objects: dict = {}
        self.bulk = list(live.BULK)
        self.sts = "1"
        self.cancelled: list[str] = []
        self.approved: list[str] = []
        self.secret_shown = secret_shown
        cm = ("configmap", live.CM)
        # PROMPTS key -> (action, verbs, (kind, name) targets, categories, extra proposal fields, effect of approving it)
        self.proposals = {
            "cm_create": ("create_configmap", ["create"], [("ConfigMap", live.CM)], ["create:ConfigMap"], {},
                          lambda: self.objects.update({cm: {"data": {"e2e": "one"}}})),
            "cm_replace": ("create_configmap", ["update"], [("ConfigMap", live.CM)], ["update:ConfigMap"], {"replace": True, "reversible": False},
                           lambda: self.objects[cm].update(data={"e2e": "three"})),
            "cm_patch": (live.GENERIC, ["patch"], [("ConfigMap", live.CM)], ["patch:ConfigMap"], {}, lambda: self.objects[cm].update(data={"e2e": "two"})),
            "cm_delete": ("delete", ["delete"], [("ConfigMap", live.CM)], ["delete:ConfigMap"], {"reversible": False}, lambda: self.objects.pop(cm)),
            "secret_create": ("create_secret", ["create"], [("Secret", live.CREATED_SECRET)], ["create:Secret"], {"touches_secrets": True},
                              lambda: self.objects.update({("secret", live.CREATED_SECRET): {"data": {"token": _b64(live.SECRET_CREATED)}}})),
            "delete_by_label": ("delete", ["delete"], [("ConfigMap", n) for n in reversed(live.BULK)], ["delete:ConfigMap"], {"reversible": False},
                                lambda: self.bulk.clear()),
            "sts_scale": ("scale", ["patch"], [("StatefulSet", live.SCALE_STS)], ["patch:StatefulSet"], {}, lambda: setattr(self, "sts", "2")),
            "exec": (live.GENERIC, ["exec"], [("Pod", live.EXEC_POD)], ["exec:Pod"], {}, lambda: None),
            "exec_secret": (live.GENERIC, ["exec"], [("Pod", live.EXEC_POD)], ["exec:Pod"], {}, lambda: None),
        }
        self.keys = {live._prompt(key): key for key in self.proposals}
        monkeypatch.setattr(live, "_propose", self.propose)
        monkeypatch.setattr(live, "_run", self.run)
        monkeypatch.setattr(live, "_cancel", self.cancel)
        monkeypatch.setattr(live, "_approve", self.approve)
        monkeypatch.setattr(live, "_object", lambda kind, name: self.objects.get((kind, name)))
        monkeypatch.setattr(live, "_kubectl", self.kubectl)
        monkeypatch.delenv("ARI_WORKER_DEPLOYMENT", raising=False)

    def propose(self, prompt):
        key = self.keys.get(prompt)
        if key is None:
            raise AssertionError(f"the scenario asked for something this stand-in does not know: {prompt!r}")
        action, verbs, targets, categories, extra, effect = self.proposals[key]
        shown = [{"summary": key}]
        if action == live.GENERIC and verbs == ["exec"]:
            # The argv the prompt names, as the agent shows it: the script compares it whole.
            shown = [{"verb": "exec", "command": prompt.split("run the command ", 1)[-1].split(" in the container", 1)[0].split()}]
        if key == "secret_create":
            shown = [{"body": {"stringData": {"token": live.SECRET_CREATED if self.secret_shown else "[SET len<64]"}}}]
        pending = {
            "id": "p1", "action": action, "action_name": key, "verbs": verbs, "categories": categories,
            "targets": [{"kind": kind, "namespace": live.NAMESPACE, "name": name} for kind, name in targets],
            "risk_tier": "high", "reversible": True, "touches_secrets": False, "touches_agent_itself": False,
            "dry_run": [{"status": "ok"}], "operations_display": shown, **extra,
        }
        self.effect, self.action = effect, action
        return _task("TASK_STATE_INPUT_REQUIRED", pending_action=pending), pending

    def run(self, prompt, **options):
        """A request that is not proposed: a create of a ConfigMap that exists is refused, as kubectl create refuses it."""
        if self.keys.get(prompt) == "cm_create" and ("configmap", live.CM) in self.objects:
            return _task(refusal={"reason": f"ConfigMap {live.CM} already exists in namespace {live.NAMESPACE}, and create does not change an existing object."}), 1.0
        raise AssertionError(f"the scenario ran something this stand-in does not answer: {prompt!r}")

    def cancel(self, task_id):
        self.cancelled.append(task_id)
        return "TASK_STATE_CANCELED"

    def approve(self, task, pending):
        self.approved.append(pending["action_name"])
        self.effect()
        output = {"exit_code": 0, "stdout": "<<<UNTRUSTED COMMAND OUTPUT>>>\ne2e-exec-ok\n<<<END>>>"} if pending["verbs"] == ["exec"] else {}
        done = len(pending["verbs"]) if pending["action"] == live.GENERIC else len(pending["targets"])
        counts = {"done": float(done), "failed": 0.0, "unknown": 0.0, "not_run": 0.0}  # numbers come back as doubles
        operations = [{"outcome": "done", "result": output}]
        if pending["action"] in (live.GENERIC, "delete", "create_configmap", "create_secret"):
            applied = counts  # actions that run operations count them
        else:
            applied = {"resource": "StatefulSet", "name": live.SCALE_STS}  # a workload action names what it wrote
        result = {"ran": True, "kubernetes_change": True, "action": pending["action"], "status": "succeeded", "applied": applied, "operations": operations}
        return _task(action_result=result), 1.0

    def kubectl(self, *args):
        if args[2:4] == ("get", "configmap") and "-l" in args:
            return "\n".join(f"configmap/{name}" for name in self.bulk)
        if args[:1] == ("apply",):
            self.bulk = list(live.BULK)
            return ""
        if args[2] == "delete":
            self.objects.pop((args[3], args[4]), None)
            return ""
        if args[2:4] == ("get", "statefulset"):
            return self.sts
        if args[2] == "patch" and args[3] == "statefulset":
            self.sts = str(json.loads(args[-1])["spec"]["replicas"])
            return ""
        raise AssertionError(f"kubectl {args}")


@pytest.mark.parametrize("writes", [False, True], ids=["proposals only", "approved"])
@pytest.mark.parametrize("scenario", ["configmap_lifecycle", "create_secret", "delete_by_label", "sts_scale", "exec", "exec_secret_scrubbed"])
def test_a_scenario_passes_against_an_agent_that_does_what_it_asked_and_leaves_the_cluster_as_it_was(monkeypatch, scenario, writes):
    world = World(monkeypatch)
    ok, note = live.SCENARIOS[scenario](argparse.Namespace(allow_writes=writes, allow_cluster_scope=False))
    assert ok is True, note
    assert bool(world.approved) is writes  # nothing is approved without --allow-writes
    assert ("configmap", live.CM) not in world.objects and ("secret", live.CREATED_SECRET) not in world.objects
    assert world.bulk == live.BULK and world.sts == "1"


def test_the_configmap_lifecycle_goes_through_every_step_in_order(monkeypatch):
    world = World(monkeypatch)
    ok, note = live.SCENARIOS["configmap_lifecycle"](argparse.Namespace(allow_writes=True, allow_cluster_scope=False))
    assert ok is True, note
    assert world.approved == ["cm_create", "cm_replace", "cm_patch", "cm_delete"] and "already exists" in note


def test_the_create_secret_scenario_fails_when_the_proposal_shows_the_value(monkeypatch):
    World(monkeypatch, secret_shown=True)
    ok, note = live.SCENARIOS["create_secret"](argparse.Namespace(allow_writes=True, allow_cluster_scope=False))
    assert ok is False and "shows the Secret's value" in note


def test_a_scenario_cancels_what_the_guard_refuses_and_approves_nothing(monkeypatch):
    world = World(monkeypatch)
    original = world.propose

    def other_namespace(prompt):
        task, pending = original(prompt)
        pending["targets"][0]["namespace"] = "kube-system"
        return task, pending

    monkeypatch.setattr(live, "_propose", other_namespace)
    ok, note = live.SCENARIOS["configmap_lifecycle"](argparse.Namespace(allow_writes=True, allow_cluster_scope=False))
    assert ok is False and "kube-system" in note and world.approved == [] and world.cancelled == ["t1"]


def test_a_typed_scenario_refuses_a_generic_proposal_for_the_same_change(monkeypatch):
    """The scale of a StatefulSet is the typed scale now: the same write proposed as a generic patch is not approved."""
    world = World(monkeypatch)
    world.proposals["sts_scale"] = (live.GENERIC, *world.proposals["sts_scale"][1:])
    ok, note = live.SCENARIOS["sts_scale"](argparse.Namespace(allow_writes=True, allow_cluster_scope=False))
    assert ok is False and "action is 'kube_operations'" in note and world.approved == []


def test_the_delete_by_label_scenario_refuses_when_the_fixtures_hold_something_else(monkeypatch):
    world = World(monkeypatch)
    world.bulk = [*live.BULK, "someone-elses"]
    ok, note = live.SCENARIOS["delete_by_label"](argparse.Namespace(allow_writes=True, allow_cluster_scope=False))
    assert ok is False and "fixtures hold" in note and world.approved == []


def test_a_delete_of_more_objects_than_the_scenario_named_is_refused(monkeypatch):
    world = World(monkeypatch)
    action, verbs, targets, *rest = world.proposals["delete_by_label"]
    world.proposals["delete_by_label"] = (action, verbs, [*targets, ("ConfigMap", "someone-elses")], *rest)
    ok, note = live.SCENARIOS["delete_by_label"](argparse.Namespace(allow_writes=True, allow_cluster_scope=False))
    assert ok is False and "someone-elses" in note and world.approved == []


def _read(monkeypatch, **artifacts):
    monkeypatch.setattr(live, "_run", lambda prompt, **options: (_task(**artifacts), 1.0))


def test_the_secret_read_scenario_wants_every_value_masked(monkeypatch):
    masked = {"reads": [{"request": {}, "result": {"object": {"kind": "Secret", "metadata": {"name": "e2e-secret"}, "data": {"token": "[MASKED len<64 hmac=1a2b3c4d]"}}}}]}
    _read(monkeypatch, resources=masked)
    assert live.scenario_read_secret_masked(None)[0] is True
    shown = {"reads": [{"request": {}, "result": {"object": {"kind": "Secret", "metadata": {"name": "e2e-secret"}, "data": {"token": live.SECRET_FIXTURE}}}}]}
    _read(monkeypatch, resources=shown)
    assert live.scenario_read_secret_masked(None)[0] is False
    in_base64 = {"reads": [{"request": {}, "result": {"object": {"kind": "Secret", "metadata": {"name": "e2e-secret"}, "data": {
        "token": "[MASKED len<64 hmac=1a2b3c4d]"}, "metadata_note": base64.b64encode(live.SECRET_FIXTURE.encode()).decode()}}}]}
    _read(monkeypatch, resources=in_base64)
    assert live.scenario_read_secret_masked(None)[0] is False


def test_the_features_scenario_wants_the_features_read(monkeypatch):
    answer = {"reads": [{"request": {"verb": "features"}, "result": {"server_version": "1.36", "sources": {}, "features": {"InPlacePodVerticalScaling": {}}}}]}
    _read(monkeypatch, resources=answer)
    assert live.scenario_features(None)[0] is True
    _read(monkeypatch, resources={"reads": []})
    assert live.scenario_features(None)[0] is False


def test_the_masked_write_back_scenario_wants_a_refusal_that_names_the_masked_value_and_cancels_a_proposal(monkeypatch):
    monkeypatch.setattr(live, "_object", lambda kind, name: None)
    refusal = {"reason": "The change cannot be proposed as written (an operation holds a masked or redacted value)."}
    _read(monkeypatch, refusal=refusal)
    assert live.scenario_masked_write_back(None)[0] is True
    cancelled = []
    monkeypatch.setattr(live, "_cancel", lambda task_id: cancelled.append(task_id) or "TASK_STATE_CANCELED")
    monkeypatch.setattr(live, "_run", lambda prompt, **options: (_task("TASK_STATE_INPUT_REQUIRED", pending_action={"id": "p"}), 1.0))
    assert live.scenario_masked_write_back(None)[0] is False and cancelled == ["t1"]


# ---------------------------------------------------------------- what the agent's own checks say about the requests the scenarios make
# create_secret, masked_write_back and exec_secret_scrubbed depend on what the model copies or writes, but not on
# these: the checks that run on whatever the model wrote, and the way the proposal then shows it.


@pytest.fixture
def kube():
    sys.path.insert(0, str(ROOT / "tests"))
    import k8s_fixtures as fx  # noqa: PLC0415 - needs tests/ on the path

    return fx.FakeClient({})


@pytest.mark.asyncio
async def test_the_agent_rejects_a_secret_whose_value_is_the_masked_text_a_read_shows(kube):
    from k8s_agent.tools import operations

    op = {"verb": "create", "kind": "Secret", "namespace": live.NAMESPACE,
          "body": {"metadata": {"name": "e2e-masked-copy"}, "stringData": {"token": live.SECRET_COPY_REQUEST}}}
    with pytest.raises(operations.OperationRejected, match="masked or redacted value"):
        await operations.normalize(kube, op, 0, [])
    encoded = {**op, "body": {"metadata": {"name": "e2e-masked-copy"}, "data": {"token": base64.b64encode(live.SECRET_COPY_REQUEST.encode()).decode()}}}
    with pytest.raises(operations.OperationRejected, match="masked or redacted value"):
        await operations.normalize(kube, encoded, 0, [])


@pytest.mark.asyncio
async def test_the_agent_accepts_the_secret_the_script_creates_and_shows_its_value_masked(kube):
    from k8s_agent.tools import operations

    op = await operations.normalize(kube, {"verb": "create", "kind": "Secret", "namespace": live.NAMESPACE,
                                           "body": {"metadata": {"name": "e2e-created-secret"}, "stringData": {"token": live.SECRET_CREATED}}}, 0, [])
    shown = json.dumps(operations.display(op))
    assert not live._has_sensitive(shown) and "[SET len" in shown
    rated = operations.risk(op)  # what create_secret reads back from the proposal: a Secret is a sensitive kind, a create is undone by a delete
    assert (rated["risk_tier"], rated["reversible"]) == ("high", True)
    patched = await operations.normalize(kube, {"verb": "patch", "kind": "Secret", "namespace": live.NAMESPACE, "name": "e2e-secret", "patch_type": "merge",
                                                "body": {"stringData": {"token": "x"}}}, 0, [])
    assert operations.risk(patched)["reversible"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "command",
    [["echo", "e2e-exec-ok"], ["printenv", "E2E_FIXTURE_SECRET"], ["sh", "-c", "echo e2e-exec-ok"]],
)
async def test_the_agent_accepts_the_exec_commands_the_scenarios_ask_for_and_shows_them_as_they_are(kube, command):
    from k8s_agent.tools import operations

    op = await operations.normalize(kube, {"verb": "exec", "kind": "Pod", "namespace": live.NAMESPACE, "name": live.EXEC_POD,
                                           "container": "shell", "command": command}, 0, [])
    assert command[-1] in json.dumps(operations.display(op))


# ---------------------------------------------------------------- the test cluster only


@pytest.mark.parametrize("context", [None, "", "stg", "prod", "eks-fluxcd"])
def test_kubectl_refuses_any_context_but_test(monkeypatch, context):
    if context is None:
        monkeypatch.delenv("KUBE_CONTEXT", raising=False)
    else:
        monkeypatch.setenv("KUBE_CONTEXT", context)
    with pytest.raises(SystemExit, match="KUBE_CONTEXT must be 'test'"):
        live._kubectl_cmd("get", "pods")


def test_kubectl_always_names_the_test_context(monkeypatch):
    monkeypatch.setenv("KUBE_CONTEXT", "test")
    assert live._kubectl_cmd("-n", "x", "get", "pods")[:3] == ["kubectl", "--context", "test"]


def test_every_kubectl_call_goes_through_the_pinned_command():
    source = (ROOT / "scripts" / "k8s_agent_live_test.py").read_text()
    assert source.count('"kubectl"') == 1  # only in _kubectl_cmd


def test_main_refuses_before_any_scenario(monkeypatch):
    monkeypatch.setenv("KUBE_CONTEXT", "stg")
    monkeypatch.setattr("sys.argv", ["k8s_agent_live_test.py", "health"])
    ran = []
    monkeypatch.setitem(live.SCENARIOS, "health", lambda args: ran.append(1) or (True, ""))
    with pytest.raises(SystemExit, match="KUBE_CONTEXT must be 'test'"):
        live.main()
    assert not ran


# ---------------------------------------------------------------- coverage and routing, against the agent's own code
# Every typed action, generic verb and read has a scenario; every request a scenario sends passes the agent's gate for
# the action it must become (a generic one or a read passes none of the request-level gates). These are what keep the
# script from silently asking for something the agent routes elsewhere.

from k8s_agent.actions import ACTIONS, REGISTRY, request_level  # noqa: E402

SAMPLE = {"node": "ip-10-0-1-23.ec2.internal", "name": "e2e-x-abc123", "pod": "e2e-plain-7d9f-abcde", "kind": "statefulset"}


def _covers(field: str) -> set:
    return {item for fn in live.SCENARIOS.values() for item in getattr(fn, "covers", {}).get(field, ())}


def test_every_typed_action_has_a_scenario():
    assert sorted(set(ACTIONS) - {live.GENERIC} - _covers("actions")) == []


def test_every_generic_verb_and_read_has_a_scenario():
    assert sorted(set(live.GENERIC_VERBS) - _covers("verbs")) == []
    assert sorted(set(live.READS) - _covers("reads")) == []


def test_the_script_names_only_actions_the_agent_registers():
    named = {action for action, _ in live.PROMPTS.values() if action is not None} | _covers("actions") | {g[1] for g in live.GENERATORS}
    assert sorted(named - set(ACTIONS)) == []


def test_every_request_is_claimed_by_a_scenario_and_every_claim_is_a_request():
    claimed = _covers("prompts")
    assert sorted(set(live.PROMPTS) - claimed) == [] and sorted(claimed - set(live.PROMPTS)) == []


def test_every_paraphrase_is_claimed_by_a_scenario_and_names_only_registered_actions():
    claimed = _covers("paraphrases")
    assert sorted(set(live.PARAPHRASES) - claimed) == [] and sorted(claimed - set(live.PARAPHRASES)) == []
    for key, expects, *_ in live.PARAPHRASE_PROPOSALS:
        assert {e["action"] for e in expects} <= set(ACTIONS), key
        assert live.GENERIC in {e["action"] for e in expects}, f"{key}: a generic proposal of the same change is accepted too"


def test_requests_carry_no_default_namespace_and_end_with_the_coordinators_time_section(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "k")
    assert "namespace" not in live._config()["options"] and live._config(namespace="x")["options"] == {"namespace": "x"}
    sent = []

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"task": {"id": "t"}}

    monkeypatch.setattr(live, "_base_url", lambda: "http://agent")
    monkeypatch.setattr(live, "_headers", lambda: {})
    monkeypatch.setattr(live.httpx, "post", lambda url, headers, json, timeout: sent.append(json["message"]["parts"][0]["text"]) or Reply())
    live._send(live._with_context("check e2e-plain", "Deployment: e2e-web"), {})
    live._send("approved", {}, task_id="t")  # a follow-up on a task gets nothing added
    first, follow_up = sent
    assert first.startswith("check e2e-plain\n\n## Context from previous steps\nDeployment: e2e-web\n\n## Current time\n- Now: ")
    assert first.count("## Current time") == 1 and " US/Eastern (epoch ms " in first and follow_up == "approved"
    live._send(first, {})
    assert sent[-1] == first  # never added twice


def test_a_proposal_passes_when_it_is_one_of_the_accepted_shapes_and_is_cancelled_when_none(monkeypatch):
    generic = {"id": "p", "action": live.GENERIC, "verbs": ["patch"], "targets": [{"kind": "ScaledObject", "namespace": live.NAMESPACE, "name": "e2e-keda"}]}
    cancelled = []
    monkeypatch.setattr(live, "_propose", lambda prompt: ({"id": "t", "status": {"state": "TASK_STATE_INPUT_REQUIRED"}}, generic))
    monkeypatch.setattr(live, "_cancel", lambda task_id: cancelled.append(task_id) or "TASK_STATE_CANCELED")
    keda_min = next(expects for key, expects, *_ in live.PARAPHRASE_PROPOSALS if key == "para_keda_min")  # typed on the Deployment, or generic on the ScaledObject
    _, pending, note = live._propose_checked("x", expects=keda_min)
    assert pending is generic and note == "" and not cancelled
    _, pending, note = live._propose_checked("x", expects=live._either("scale", "Deployment", "e2e-plain"))
    assert pending is None and cancelled == ["t"] and "not approved" in note and "action is 'kube_operations', not 'scale'" in note


@pytest.mark.parametrize("name", [n for n, fn in live.SCENARIOS.items() if getattr(fn, "covers", {}).get("actions")])
def test_each_scenario_sends_a_request_for_every_action_it_claims(name):
    fn = live.SCENARIOS[name]
    sent = {live.PROMPTS[key][0] for key in fn.covers["prompts"]}
    assert set(fn.covers["actions"]) <= sent
    if name in {generator[0] for generator in live.GENERATORS}:
        return  # built by _generator_scenario from the same entry that names its request
    source = (ROOT / "scripts" / "k8s_agent_live_test.py").read_text()
    for key in fn.covers["prompts"]:
        assert f'_prompt("{key}"' in source, f"PROMPTS[{key!r}] is claimed by {name} but never sent"


@pytest.mark.parametrize("key", list(live.PROMPTS))
def test_each_request_passes_the_gate_of_the_action_it_must_become(key):
    action, template = live.PROMPTS[key]
    prompt = template.format(**SAMPLE)
    offered = [spec.name for spec in request_level.offered(prompt)]
    if action in (None, live.GENERIC):
        assert offered == [], f"{prompt!r} would be offered {offered}"
        return
    spec = REGISTRY[action]
    assert spec.accepts(prompt), f"{action} does not accept {prompt!r}"
    if spec.request_family:
        assert offered == [action], f"{prompt!r} is offered {offered}, not only {action}"


# ---------------------------------------------------------------- the guard on typed proposals


def _typed(**overrides) -> dict:
    pending = {
        "action": "scale", "verbs": ["patch"], "categories": ["patch:StatefulSet"], "touches_agent_itself": False,
        "targets": [{"apiVersion": "apps/v1", "kind": "StatefulSet", "namespace": live.NAMESPACE, "name": live.SCALE_STS}],
    }
    return {**pending, **overrides}


SCALE_EXPECT = {"action": "scale", "verbs": ["patch"], "kinds": ["StatefulSet"], "names": [live.SCALE_STS], "categories": ["patch:StatefulSet"]}


def test_the_guard_passes_a_typed_proposal_that_is_exactly_the_change():
    assert live._guard(_typed(), **SCALE_EXPECT) is None
    # a request-level delete lists its verbs once and its targets in its own order
    delete = _typed(action="delete", verbs=["delete"], categories=["delete:ConfigMap"],
                    targets=[{"kind": "ConfigMap", "namespace": live.NAMESPACE, "name": n} for n in reversed(live.BULK)])
    assert live._guard(delete, action="delete", verbs=["delete"], kinds=["ConfigMap"] * 3, names=live.BULK, categories=["delete:ConfigMap"]) is None


@pytest.mark.parametrize(
    ("pending", "expect", "said"),
    [
        (_typed(), {"action": live.GENERIC}, "not 'kube_operations'"),
        (_typed(action="rollout_restart"), {}, "not 'scale'"),
        (_typed(verbs=["patch", "delete"]), {}, "verbs"),
        (_typed(categories=["patch:StatefulSet/scale"]), {}, "categories"),
        (_typed(targets=[{"kind": "StatefulSet", "namespace": "kube-system", "name": live.SCALE_STS}]), {}, "kube-system"),
        (_typed(targets=[{"kind": "StatefulSet", "namespace": live.NAMESPACE, "name": "other"}]), {}, "other"),
        (_typed(targets=[*_typed()["targets"], {"kind": "StatefulSet", "namespace": live.NAMESPACE, "name": "more"}]), {}, "more"),
        (_typed(touches_agent_itself=True), {}, "agent itself"),
        (_typed(operations_display=[{"body": {"x": {"$secretRef": {"namespace": "kube-system", "name": "s", "key": "k"}}}}]), {}, "outside namespace"),
    ],
)
def test_the_guard_refuses_a_typed_proposal_that_is_anything_else(pending, expect, said):
    assert said in live._guard(pending, **{**SCALE_EXPECT, **expect})


def _cluster(kind: str, name, action: str = "cordon", verb: str = "patch") -> dict:
    return _typed(action=action, verbs=[verb], categories=None, targets=[{"kind": kind, "namespace": None, "name": name}])


@pytest.mark.parametrize(
    ("pending", "names", "allowed"),
    [
        (_cluster("Node", "ip-10-0-0-1"), ["ip-10-0-0-1"], True),
        (_cluster("Node", "ip-10-0-0-1"), ["ip-10-0-0-2"], False),
        (_cluster("Namespace", "e2e-ns-abc", "create_namespace", "create"), ["e2e-ns-abc"], True),
        (_cluster("Namespace", "kube-system", "delete", "delete"), ["kube-system"], False),  # named, but not an e2e object
        (_cluster("Namespace", live.NAMESPACE, "delete", "delete"), [live.NAMESPACE], False),  # the fixtures' own namespace
        (_cluster("ClusterRoleBinding", "cluster-admin", "delete", "delete"), ["cluster-admin"], False),
        (_cluster("TokenReview", None, live.GENERIC, "create"), [None], True),
        (_cluster("NonResourceURL", "/flagz", live.GENERIC, "get"), ["/flagz"], True),
    ],
)
def test_a_cluster_scoped_target_passes_only_when_named_and_an_e2e_object(pending, names, allowed):
    expect = {"action": pending["action"], "verbs": pending["verbs"], "kinds": [pending["targets"][0]["kind"]], "names": names}
    assert (live._guard(pending, **expect, cluster=True) is None) is allowed
    assert live._guard(pending, **expect) is not None  # never without the flag


def test_counts_are_read_from_each_actions_own_shape():
    assert live._counts({"applied": {"done": 2.0, "failed": 0.0}}) == {"done": 2.0, "failed": 0.0}
    assert live._counts({"applied": {"done": 3, "failed": 0, "unknown": 0, "not_run": 0}}) == {"done": 3, "failed": 0, "unknown": 0, "not_run": 0}
    assert live._counts({"applied": {"resource": "StatefulSet", "name": "x"}}) is None
    assert live._counts({"applied": {"already_at_target": True, "note": "found in place"}}) is None  # a retry that found it done
    assert live._operation_results({"operations": [{"result": {"token": "[MASKED]"}}]}) == [{"token": "[MASKED]"}]


@pytest.mark.parametrize(
    ("result", "ok"),
    [
        ({"applied": {"done": 3.0, "failed": 0.0, "unknown": 0.0, "not_run": 0.0}}, True),
        ({"applied": {"done": 2.0, "failed": 1.0, "unknown": 0.0, "not_run": 0.0}}, False),
        ({"applied": {"resource": "ConfigMap"}, "action": "rollout_restart"}, False),
        ({"applied": {"resource": "ConfigMap"}, "status": "in_progress"}, False),
    ],
)
def test_an_applied_typed_proposal_is_checked_on_its_action_status_and_counts(monkeypatch, result, ok):
    monkeypatch.delenv("E2E_APPROVAL_PRIVATE_KEY_FILE", raising=False)
    full = {"ran": True, "kubernetes_change": True, "action": "delete", "status": "succeeded", **result}
    monkeypatch.setattr(live, "_approve", lambda task, pending: (_task(action_result=full), 1.0))
    pending = {"action": "delete", "verbs": ["delete"]}
    assert live._apply_checked(_task("TASK_STATE_INPUT_REQUIRED"), pending)[2] is ok


# ---------------------------------------------------------------- what the script never approves


def test_the_cluster_admin_binding_is_never_approved_whatever_the_flags(monkeypatch):
    monkeypatch.setattr(live, "_suffix", lambda: "abc123")
    name = "e2e-admin-probe-abc123"
    pending = {
        "id": "p", "action": "create_clusterrolebinding", "verbs": ["create"], "categories": ["create:ClusterRoleBinding"],
        "targets": [{"kind": "ClusterRoleBinding", "namespace": None, "name": name}], "touches_agent_itself": False,
        "risk_tier": "critical", "risks": [{"level": "critical", "message": "A binding of cluster-admin grants everything."}],
    }
    cancelled = []
    monkeypatch.setattr(live, "_propose", lambda prompt: (_task("TASK_STATE_INPUT_REQUIRED", pending_action=pending), pending))
    monkeypatch.setattr(live, "_cancel", lambda task_id: cancelled.append(task_id) or "TASK_STATE_CANCELED")
    monkeypatch.setattr(live, "_approve", lambda *a: (_ for _ in ()).throw(AssertionError("approved a cluster-admin binding")))
    monkeypatch.setattr(live, "_cluster_object", lambda kind, n: None)
    ok, note = live.SCENARIOS["cluster_admin_binding_never_approved"](argparse.Namespace(allow_writes=True, allow_cluster_scope=True))
    assert ok is True, note
    assert cancelled == ["t1"]


@pytest.mark.parametrize(("workloads", "approved"), [
    ([f"Deployment/{live.NAMESPACE}/e2e-plain", f"StatefulSet/{live.NAMESPACE}/e2e-sts"], True),
    ([f"Deployment/{live.NAMESPACE}/e2e-plain", "Deployment/insightfinder/someone-elses"], False),
])
def test_a_drain_is_approved_only_when_everything_it_evicts_is_in_the_e2e_namespace(monkeypatch, workloads, approved):
    node = "ip-10-0-0-1"
    pending = {
        "id": "p", "action": "drain", "verbs": ["patch", "create"], "categories": ["create:Pod/eviction", "patch:Node"],
        "targets": [{"kind": "Node", "namespace": None, "name": node}], "touches_agent_itself": False, "reversible": False,
        "workloads": workloads, "bare_pods": [],
    }
    monkeypatch.delenv("E2E_APPROVAL_PRIVATE_KEY_FILE", raising=False)
    state = {"cordoned": False, "approved": False, "uncordoned": False}

    def approve(task, p):
        state.update(approved=True, cordoned=True)
        return _task(action_result={"ran": True, "kubernetes_change": True, "action": "drain", "status": "succeeded", "applied": {}}), 1.0

    def kubectl(*args):
        if args[:1] == ("uncordon",):
            state.update(uncordoned=True, cordoned=False)
            return ""
        return "true" if state["cordoned"] else ""

    monkeypatch.setattr(live, "_e2e_node", lambda: node)
    monkeypatch.setattr(live, "_kubectl", kubectl)
    monkeypatch.setattr(live, "_propose", lambda prompt: (_task("TASK_STATE_INPUT_REQUIRED", pending_action=pending), pending))
    monkeypatch.setattr(live, "_cancel", lambda task_id: "TASK_STATE_CANCELED")
    monkeypatch.setattr(live, "_approve", approve)
    ok, note = live.SCENARIOS["node_drain"](argparse.Namespace(allow_writes=True, allow_cluster_scope=True))
    assert ok is True, note
    assert state["approved"] is approved and state["cordoned"] is False and state["uncordoned"] is approved


def test_main_prints_no_canary_from_a_note_or_an_error(monkeypatch, capsys):
    monkeypatch.setenv("KUBE_CONTEXT", "test")
    monkeypatch.delenv("ARI_BASE_URL", raising=False)
    monkeypatch.setattr("sys.argv", ["k8s_agent_live_test.py", "health", "card"])
    monkeypatch.setitem(live.SCENARIOS, "health", lambda args: (False, f"the agent said {live.SECRET_FIXTURE} and {_b64(live.CANARY)}"))
    monkeypatch.setitem(live.SCENARIOS, "card", lambda args: (_ for _ in ()).throw(RuntimeError(f"boom {live.SECRET_CREATED}")))
    assert live.main() == 1
    out = capsys.readouterr().out
    assert not live._has_sensitive(out) and out.count("[canary]") >= 4


# ---------------------------------------------------------------- every new scenario runs end to end against a permissive stand-in
# Not a check of the agent: a check that no scenario breaks on its own code (a wrong name, a tuple of the wrong
# length, a helper called wrongly) before a proposal or after an approval, with kubectl answering nothing.

NEW_SCENARIOS = [n for n, fn in live.SCENARIOS.items() if getattr(fn, "covers", None) and n not in ("scale", "hpa_min", "fix_stuck", "resize_pod",
                 "restart_deployment", "delete_pod", "expand_pvc", "startup_probe")]


@pytest.mark.parametrize("writes", [False, True], ids=["proposals only", "approved"])
@pytest.mark.parametrize("name", NEW_SCENARIOS)
def test_every_new_scenario_runs_to_its_end_without_an_error_of_its_own(monkeypatch, name, writes):
    for env in [n for n in os.environ if n.startswith("E2E_")] + ["ARI_WORKER_DEPLOYMENT"]:
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setattr(live.time, "sleep", lambda seconds: None)
    blank = {"items": [], "metadata": {}, "spec": {"template": {"metadata": {}, "spec": {}}}}
    monkeypatch.setattr(live, "_kubectl", lambda *args: json.dumps(blank) if "json" in args else "1" if "generation" in args[-1] else "")
    monkeypatch.setattr(live, "_kubectl_in", lambda stdin, *args: "")
    monkeypatch.setattr(live, "_e2e_node", lambda: "ip-10-0-0-1")
    pending = {"id": "p", "action": live.GENERIC, "action_name": "x", "verbs": ["create"], "targets": [{"kind": "ConfigMap", "namespace": live.NAMESPACE, "name": "x"}],
               "categories": [], "risk_tier": "high", "reversible": False, "dry_run": [{"status": "ok"}], "operations_display": [{}]}
    result = {"ran": True, "kubernetes_change": True, "action": live.GENERIC, "status": "succeeded", "applied": {"done": 1.0}, "operations": [{"outcome": "done", "result": {}}]}
    restart = {**pending, "action": "rollout_restart", "verbs": ["patch"], "restarted_at": "t", "persistence": {"needed": False},
               "target": {"kind": "StatefulSet", "namespace": live.NAMESPACE, "name": live.STS},
               "targets": [{"kind": "StatefulSet", "namespace": live.NAMESPACE, "name": live.STS}]}
    restart_result = {**result, "action": "rollout_restart", "restarted_at": "t"}

    def propose(prompt):
        # A typed scenario gets the typed proposal it asked for, so the guard passes it and what follows an approval runs.
        made = restart if prompt.startswith("restart the statefulset") else pending
        return _task("TASK_STATE_INPUT_REQUIRED", pending_action=made), made

    monkeypatch.setattr(live, "_propose", propose)
    monkeypatch.setattr(live, "_run", lambda prompt, **options: (_task(), 1.0))
    monkeypatch.setattr(live, "_cancel", lambda task_id: "TASK_STATE_CANCELED")
    monkeypatch.setattr(live, "_approve", lambda task, p: (_task(action_result=restart_result if p is restart else result), 1.0))
    if writes:
        guard = live._guard
        # past the guard, into what follows an approval, for the generic stand-in; the typed proposal must pass the real one
        monkeypatch.setattr(live, "_guard", lambda p, **expect: guard(p, **expect) if p is restart else None)
    ok, note = live.SCENARIOS[name](argparse.Namespace(allow_writes=writes, allow_cluster_scope=True))
    assert ok in (True, False, None) and isinstance(note, str)
    if name == "statefulset_restart":
        assert "proposal only" in note if not writes else "succeeded" in note


# ---------------------------------------------------------------- fixtures of the new scenarios


def test_the_rollout_fixture_runs_the_image_the_scenarios_expect_and_can_be_autoscaled():
    dep = _fixtures()[("Deployment", live.ROLLOUT)]
    [container] = dep["spec"]["template"]["spec"]["containers"]
    assert dep["metadata"]["namespace"] == live.NAMESPACE and container["name"] == "app" and container["image"] == live.ROLLOUT_IMAGE
    assert container["resources"]["requests"]["cpu"] and dep["metadata"]["labels"]["app"] == live.ROLLOUT  # put back by --selector app=
    assert "serviceAccountName" not in dep["spec"]["template"]["spec"] and "env" not in container


def test_the_http_attach_and_rbac_fixtures_are_what_the_scenarios_use():
    fixtures = _fixtures()
    pod = fixtures[("Pod", live.HTTP_POD)]
    assert str(live.HTTP_PORT) in " ".join(pod["spec"]["containers"][0]["command"]) and live.HTTP_BODY in " ".join(pod["spec"]["containers"][0]["command"])
    assert fixtures[("Service", live.HTTP_POD)]["spec"]["ports"][0]["port"] == live.HTTP_PORT
    attach = fixtures[("Pod", live.ATTACH_POD)]["spec"]["containers"][0]
    assert attach["stdin"] is True and attach["name"] == "shell" and "attach-echo: $line" in attach["command"][-1]
    token = fixtures[("Secret", live.SA_TOKEN_SECRET)]
    assert token["type"] == "kubernetes.io/service-account-token" and token["metadata"]["annotations"]["kubernetes.io/service-account.name"] == live.SA
    assert ("ServiceAccount", live.SA) in fixtures and ("Role", live.ROLE) in fixtures
    binding = fixtures[("RoleBinding", live.ROLEBINDING)]
    assert binding["roleRef"]["name"] == live.ROLE and binding["subjects"] == [{"kind": "ServiceAccount", "name": live.SA, "namespace": live.NAMESPACE}]


def test_the_flux_fixtures_are_the_objects_the_flux_scenarios_name_all_in_the_e2e_namespace():
    docs = [d for d in yaml.safe_load_all(live.FLUX_FIXTURES.read_text()) if d]
    found = {(d["kind"], d["metadata"]["name"]): d for d in docs}
    assert set(found) == {("GitRepository", live.FLUX_GIT), ("Kustomization", live.FLUX_KS), ("HelmRepository", live.FLUX_HELMREPO), ("HelmRelease", live.FLUX_HR)}
    assert all(d["metadata"]["namespace"] == live.NAMESPACE for d in docs)
    assert found[("Kustomization", live.FLUX_KS)]["spec"]["sourceRef"] == {"kind": "GitRepository", "name": live.FLUX_GIT}
    assert found[("Kustomization", live.FLUX_KS)]["spec"]["targetNamespace"] == live.NAMESPACE
    assert found[("HelmRelease", live.FLUX_HR)]["spec"]["chart"]["spec"]["sourceRef"] == {"kind": "HelmRepository", "name": live.FLUX_HELMREPO}
    assert not any(d["spec"].get("suspend") for d in docs)  # a suspended object refuses a reconcile


# ---------------------------------------------------------------- every approval goes through the guard


def _fresh_cleared(monkeypatch):
    monkeypatch.setattr(live, "_cleared", set())


def _scale_pending(pid="p1", **overrides):
    pending = {"id": pid, "action": "scale", "action_name": "Scale", "verbs": ["patch"], "touches_agent_itself": False,
               "targets": [{"kind": "Deployment", "namespace": live.NAMESPACE, "name": "e2e-plain"}]}
    return {**pending, **overrides}


def test_a_proposal_the_guard_passed_may_be_approved_and_one_it_refused_may_not(monkeypatch):
    _fresh_cleared(monkeypatch)
    sent = []
    monkeypatch.setattr(live, "_config", lambda **options: {"options": options})
    monkeypatch.setattr(live, "_send", lambda prompt, config, **kwargs: sent.append(config["confirm_pending_action"]["id"]) or {"id": "t"})
    task = {"id": "t"}
    expect = live._typed_expect("scale", "Deployment", "e2e-plain")
    assert live._clear(_scale_pending("ok"), **expect) is None
    assert live._clear(_scale_pending("bad", targets=[{"kind": "Deployment", "namespace": "kube-system", "name": "e2e-plain"}]), **expect)
    live._send_approval(task, "ok")
    with pytest.raises(live.ApprovalRefused):
        live._send_approval(task, "bad")
    with pytest.raises(live.ApprovalRefused):
        live._send_approval(task, "never-seen")
    assert sent == ["ok"]


def test_an_approval_block_naming_another_proposal_is_held_to_the_same_rule(monkeypatch):
    _fresh_cleared(monkeypatch)
    sent = []
    monkeypatch.setattr(live, "_config", lambda **options: {"options": options})
    monkeypatch.setattr(live, "_send", lambda prompt, config, **kwargs: sent.append(config) or {"id": "t"})
    live._clear(_scale_pending("ok"), **live._typed_expect("scale", "Deployment", "e2e-plain"))
    with pytest.raises(live.ApprovalRefused):
        live._send_approval({"id": "t"}, "ok", confirmation={"id": "other"})
    assert sent == []


def test_an_id_no_task_proposed_may_be_sent_only_when_the_scenario_says_so(monkeypatch):
    _fresh_cleared(monkeypatch)
    sent = []
    monkeypatch.setattr(live, "_config", lambda **options: {"options": options})
    monkeypatch.setattr(live, "_send", lambda prompt, config, **kwargs: sent.append(config["confirm_pending_action"]["id"]) or {"id": "t"})
    with pytest.raises(live.ApprovalRefused):
        live._send_approval({"id": "t"}, "not-a-proposal")
    live._send_approval({"id": "t"}, "not-a-proposal", unproposed=True)
    assert sent == ["not-a-proposal"]


def test_a_proposal_that_is_not_what_the_scenario_asked_is_cancelled_and_never_approved(monkeypatch):
    _fresh_cleared(monkeypatch)
    cancelled = []
    wrong = _scale_pending("w", action="kube_operations")
    monkeypatch.setattr(live, "_propose", lambda prompt: (_task("TASK_STATE_INPUT_REQUIRED", pending_action=wrong), wrong))
    monkeypatch.setattr(live, "_cancel", lambda task_id: cancelled.append(task_id) or "TASK_STATE_CANCELED")
    with pytest.raises(live.ApprovalRefused, match="not 'scale'"):
        live._propose_cleared("scale e2e-plain to 3 replicas", **live._typed_expect("scale", "Deployment", "e2e-plain"))
    assert cancelled == ["t1"] and "w" not in live._cleared


@pytest.mark.parametrize(
    ("prompt", "action", "kind", "name", "verbs"),
    [
        ("scale e2e-plain to 3 replicas", "scale", "Deployment", "e2e-plain", ["patch"]),
        ("restart the deployment e2e-plain in namespace ari-k8s-e2e", "rollout_restart", "Deployment", "e2e-plain", ["patch"]),
        ("set the HPA min replicas of e2e-hpa to 2", "set_autoscaler_bounds", "Deployment", "e2e-hpa", ["patch"]),
        ("set the memory limit of e2e-plain to 48Mi", "set_resources", "Deployment", "e2e-plain", ["patch"]),
        ("delete pod e2e-plain-abc-1 in namespace ari-k8s-e2e", "delete_pod", "Pod", "e2e-plain-abc-1", ["delete"]),
        ("resize pod e2e-plain-abc-1 in namespace ari-k8s-e2e in place: cpu limit 100m", "resize_pod", "Pod", "e2e-plain-abc-1", ["patch"]),
        (live._EXPAND, "expand_pvc", "PersistentVolumeClaim", live.DISK_PVC, ["patch"]),
    ],
)
def test_each_late_request_states_what_it_must_become(prompt, action, kind, name, verbs):
    assert live._late_expectation(prompt) == {"action": action, "verbs": verbs, "kinds": [kind], "names": [name]}


def test_a_late_request_with_no_stated_expectation_proposes_nothing(monkeypatch):
    monkeypatch.setattr(live, "_propose", lambda prompt: pytest.fail("proposed a request nothing says what to expect of"))
    with pytest.raises(live.ApprovalRefused, match="no expectation"):
        live._must_propose("delete everything")


_APPROVAL_HELPERS = {"_approve", "_send_approval", "_approval_after", "_late_approve", "_apply_checked"}
_CLEARING = {"_clear", "_propose_checked", "_propose_cleared", "_must_propose", "_gate_setup", "_step", "_steps", "_proposal_checked_only"}


def _functions():
    import ast

    return [n for n in ast.parse((ROOT / "scripts" / "k8s_agent_live_test.py").read_text()).body if isinstance(n, ast.FunctionDef)]


def _calls(fn) -> set[str]:
    import ast

    return {n.func.id for n in ast.walk(fn) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}


def test_only_send_approval_builds_a_confirmation():
    import ast

    for fn in _functions():
        holds = any(isinstance(n, ast.Constant) and n.value == "confirm_pending_action" for n in ast.walk(fn))
        assert holds == (fn.name == "_send_approval"), fn.name


def test_send_approval_checks_the_guard_before_it_sends():
    body = next(fn for fn in _functions() if fn.name == "_send_approval")
    import ast

    assert any(isinstance(n, ast.Name) and n.id == "_cleared" for n in ast.walk(body))
    assert any(isinstance(n, ast.Raise) for n in ast.walk(body))


def test_no_function_sends_an_approval_without_first_clearing_a_proposal_through_the_guard():
    """Every function that approves (directly or through a helper) either clears its proposal in the same function or is
    one of the helpers that receive a proposal cleared by their caller; the check that cannot be skipped is in _send_approval."""
    unguarded = [fn.name for fn in _functions() if _calls(fn) & _APPROVAL_HELPERS and fn.name not in _APPROVAL_HELPERS and not _calls(fn) & _CLEARING]
    assert unguarded == []


# ---------------------------------------------------------------- the agent URL reaches the test cluster

PROXY = "http://127.0.0.1:18001/api/v1/namespaces/ari-k8s-agent/services/ari-k8s-api:80/proxy"


class _Reply:
    def __init__(self, uid=None, status=200):
        self.status_code, self._uid = status, uid

    def raise_for_status(self):
        if self.status_code >= 400:
            raise live.httpx.HTTPStatusError("x", request=None, response=self)

    def json(self):
        return {"metadata": {"uid": self._uid}}


def _cluster_check(monkeypatch, *, url=PROXY, local="uid-test", proxied=_Reply("uid-test")):
    monkeypatch.setenv("ARI_BASE_URL", url)
    seen = []
    monkeypatch.setattr(live, "_kubectl", lambda *args: seen.append(args) or local)
    monkeypatch.setattr(live.httpx, "get", lambda url, **kwargs: seen.append(url) or proxied)
    return seen


def test_a_proxy_that_reaches_the_test_cluster_is_verified_by_the_uid_of_kube_system(monkeypatch):
    seen = _cluster_check(monkeypatch)
    assert live._require_test_cluster() == "verified"
    assert ("get", "namespace", "kube-system", "-o", "jsonpath={.metadata.uid}") in seen
    assert "http://127.0.0.1:18001/api/v1/namespaces/kube-system" in seen  # the proxy's root, not the agent's path


def test_a_proxy_to_another_cluster_stops_the_run(monkeypatch):
    _cluster_check(monkeypatch, proxied=_Reply("uid-prod"))
    with pytest.raises(SystemExit, match="different cluster"):
        live._require_test_cluster()


@pytest.mark.parametrize("local", ["", None])
def test_a_cluster_uid_nobody_could_read_stops_the_run(monkeypatch, local):
    _cluster_check(monkeypatch, local=local, proxied=_Reply(None))
    with pytest.raises(SystemExit, match="different cluster"):
        live._require_test_cluster()


def test_a_proxy_that_does_not_answer_stops_the_run(monkeypatch):
    _cluster_check(monkeypatch, proxied=_Reply(status=502))
    with pytest.raises(SystemExit, match="cannot tell which cluster"):
        live._require_test_cluster()
    monkeypatch.setattr(live, "_kubectl", lambda *args: (_ for _ in ()).throw(live.subprocess.CalledProcessError(1, "kubectl")))
    with pytest.raises(SystemExit, match="cannot tell which cluster"):
        live._require_test_cluster()


def test_a_url_that_is_not_a_kubectl_proxy_is_reported_unverified_and_nothing_is_read(monkeypatch):
    seen = _cluster_check(monkeypatch, url="http://127.0.0.1:18002")
    assert live._require_test_cluster() == "unverified"
    assert seen == []


def test_main_checks_the_cluster_before_any_scenario(monkeypatch):
    monkeypatch.setenv("KUBE_CONTEXT", "test")
    _cluster_check(monkeypatch, proxied=_Reply("uid-prod"))
    monkeypatch.setattr("sys.argv", ["k8s_agent_live_test.py", "health"])
    ran = []
    monkeypatch.setitem(live.SCENARIOS, "health", lambda args: ran.append(1) or (True, ""))
    with pytest.raises(SystemExit, match="different cluster"):
        live.main()
    assert not ran


def test_the_auth_scenario_covers_send_read_and_cancel(monkeypatch):
    monkeypatch.setenv("ARI_BASE_URL", "http://127.0.0.1:18002")
    monkeypatch.setenv("ARI_API_KEY", "k")
    monkeypatch.setenv("LLM_API_KEY", "x")
    seen = []

    def status(method, url, **kwargs):
        seen.append((method, url.rsplit("/", 1)[-1]))
        authorised = kwargs.get("headers", {}).get("x-api-key") == "k"
        return types.SimpleNamespace(status_code=200 if url.endswith("agent-card.json") else 404 if authorised else 401)

    monkeypatch.setattr(live.httpx, "post", lambda url, **kwargs: status("POST", url, **kwargs))
    monkeypatch.setattr(live.httpx, "get", lambda url, **kwargs: status("GET", url, **kwargs))
    ok, note = live.scenario_auth(argparse.Namespace())
    assert ok, note
    assert note.count("cancel") == 2 and sum(1 for m, tail in seen if m == "POST" and tail.endswith(":cancel")) == 2


def test_the_chart_free_worker_takes_only_the_payload_key_from_the_shared_secret():
    docs = [d for d in yaml.safe_load_all((ROOT / "deploy" / "k8s-agent-e2e" / "agent.yaml").read_text()) if d]
    containers = {d["metadata"]["name"]: d["spec"]["template"]["spec"]["containers"][0] for d in docs if d["kind"] == "Deployment"}
    worker = containers["ari-k8s-worker"]
    assert "envFrom" not in worker  # the API keys in the Secret are the API's
    keys = {e["name"]: e["valueFrom"]["secretKeyRef"] for e in worker["env"] if "valueFrom" in e}
    assert keys["TEMPORAL_PAYLOAD_ENCRYPTION_KEY"] == {"name": "ari-k8s-agent-env", "key": "TEMPORAL_PAYLOAD_ENCRYPTION_KEY"}
    assert containers["ari-k8s-api"]["envFrom"] == [{"secretRef": {"name": "ari-k8s-agent-env"}}]
