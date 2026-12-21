"""Canary sweep: no secret reaches any surface, through any capability.

A fake cluster (`k8s_fixtures.FakeClient`, whose generic verbs answer through the real `client.clean`) holds a
unique canary in every place a secret can live: a Secret's `data` and `stringData`, container env and args, the
last-applied annotation, a ConfigMap's connection string, a custom resource, HelmRelease values, a TokenRequest
answer, log lines, exec output, event and condition messages, API error bodies, a kubeconfig, a Helm release
Secret. Every capability then runs against it, and everything that leaves a step is captured: the returned
results and the artifacts after the A2A round trip, every prompt sent to the model (through the real
`llm.client.complete`, so the `gen_ai.*` span attributes are recorded too), structlog events, stdlib log records,
exception chains with their tracebacks, every OpenTelemetry span (attributes, events, status), and the decoded
payloads of a Temporal workflow history. No canary may appear on any of them as it is, JSON-escaped or base64
at any alignment.

The canaries are shape-neutral (no pattern recognises one by its form): only the context they sit in, or the
structure that drops or masks them, can keep them out, so a clean result means the path was read and scrubbed.
Each surface's capture is proved live by a negative control, and each site by a neighbour that must come
through (an object name, a mask marker). One canary, under an env var whose name says nothing
(`MODE`), is shown in full-object reads by design: nothing can tell it is secret.
"""

import base64
import gzip
import json
import logging
import sys
import traceback
import uuid
from collections import defaultdict
from pathlib import Path

import pytest
import pytest_asyncio
import structlog
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_coverage_fakes as cf  # noqa: E402
import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import _change, _ctx, _resolved  # noqa: E402

from common import tracing  # noqa: E402
from common.capabilities_base import StepContext  # noqa: E402
from common.llm import client as llm_client  # noqa: E402
from k8s_agent.capabilities import (  # noqa: E402
    apply_approved_change,
    check_health,
    find_workload,
    propose_change,
    query_resources,
    read_resources,
)
from k8s_agent.actions.kube_operations import MAX_READ_ROUNDS, MAX_READS_PER_ROUND  # noqa: E402
from k8s_agent.tools import kube_read, operations, read, rollout, sealing, typed_objects, write  # noqa: E402

SEALING_KEY = "sweep-sealing-key-0123456789-abcdefghij"  # gitleaks:allow

CANARIES = {
    "secret_data": "Cy01pXwqTz",
    "secret_string_data": "Cy02rBnmKv",
    "env_secret_name": "Cy03hJdsLq",
    "args_flag_equals": "Cy05kLpoNm",
    "args_flag_pair": "Cy06vCxzAs",
    "last_applied": "Cy07qWerTy",
    "configmap_connection_string": "Cy08uIopAs",
    "crd_field": "Cy09dFghJk",
    "helmrelease_values": "Cy10lZxcVb",
    "log_line": "Cy11nMqwEr",
    "log_bearer": "Cy12tYuiOp",
    # A quote, a backslash and a non-ASCII letter: its JSON-escaped forms differ from it.
    "exec_output": 'Cy13"aS\\dö',
    "event_message": "Cy14fGhjKl",
    "condition_message": "Cy15zXcvBn",
    "api_error_dry_run": "Cy16mNbvCx",
    "api_error_read": "Cy17pOiuYt",
    "api_error_apply": "Cy18rEwqAs",
    "kubeconfig_secret": "Cy19dSaqWe",
    "kubeconfig_configmap": "Cy20fDsaQw",
    "helm_release_secret": "Cy21gFdsAz",
    "api_error_step_failure": "Cy22hGfdSa",
    "portforward_output": "Cy23jHgfDs",
    "cp_output": "Cy24kJhgFd",
    "nonresource_get": "Cy25lKjhGf",
    "portforward_error": "Cy26mLkjHg",
    "nonresource_error": "Cy27nMlkJh",
    "diff_dry_run_error": "Cy28pNmlKj",
    # What FakeClient answers a TokenRequest with (`sa-token-<fx.CANARY>`); also in the Flux source URLs, the OpenAPI
    # description explain reads, and the credential ids of the self and token reviews.
    "token_request": fx.CANARY,
}
# Shown in full-object reads by design; asserted to come through there, and nowhere else checked.
INNOCENT_ENV = "Cy04gFtrWx"


def forms(value: str) -> set[str]:
    """The ways a value can be spelled on a surface: as it is, JSON-escaped (ASCII and not), and base64 at each
    of the three alignments (the middle of the encoding, which does not depend on what surrounds it)."""
    out = {value, json.dumps(value)[1:-1], json.dumps(value, ensure_ascii=False)[1:-1]}
    for pad in range(3):
        encoded = base64.b64encode(b"\0" * pad + value.encode()).decode()
        out.add(encoded[4:-4])
    return {f for f in out if len(f) >= 6}


def leaks(text: str, canaries: dict = CANARIES) -> list[tuple[str, str]]:
    return sorted({(site, form) for site, value in canaries.items() for form in forms(value) if form in text})


# ---------------------------------------------------------------- the cluster


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def _kubeconfig(secret: str) -> str:
    return (
        "apiVersion: v1\nkind: Config\nclusters:\n- cluster:\n    server: https://api.example.invalid\n  name: prod\n"
        f"users:\n- name: admin\n  user:\n    client-key-data: {secret}\n    token: {secret}\n"
    )


def _helm_release(secret: str) -> str:
    """A Helm release Secret's `release` value: base64 of gzip of the release JSON, base64-encoded again by the API.
    `mtime=0` keeps the archive the same on every build, so the blob itself can be looked for."""
    release = json.dumps({"name": "shop", "config": {"db": {"password": secret}}, "manifest": "kind: Deployment"})
    return _b64(base64.b64encode(gzip.compress(release.encode(), mtime=0)).decode())


# The canary inside the archive cannot match in any form, masked or not: the stored blob, and the inner base64 it
# decodes to, are looked for instead (a slice of each, from the middle).
_HELM_BLOB = _helm_release(CANARIES["helm_release_secret"])
CANARIES["helm_release_blob"] = _HELM_BLOB[24:64]
CANARIES["helm_release_blob_decoded"] = base64.b64decode(_HELM_BLOB).decode()[24:64]


def _secret(name, data=None, string_data=None, type_="Opaque", namespace="shop"):
    obj = {"kind": "Secret", "type": type_, "metadata": {"name": name, "namespace": namespace, "uid": f"uid-secret-{name}"}}
    if data is not None:
        obj["data"] = data
    if string_data is not None:
        obj["stringData"] = string_data
    return obj


def _container():
    c = CANARIES
    return {
        "name": "app",
        "image": "registry.example/checkout:1.2",
        "env": [
            {"name": "DB_PASSWORD", "value": c["env_secret_name"]},
            {"name": "MODE", "value": INNOCENT_ENV},
            {"name": "EXEC_SECRET", "valueFrom": {"secretKeyRef": {"name": "exec-secret", "key": "value"}}},
        ],
        "args": [f"--password={c['args_flag_equals']}", "--token", c["args_flag_pair"]],
        "resources": {"requests": {"cpu": "500m", "memory": "1Gi"}, "limits": {"cpu": "1", "memory": "2Gi"}},
    }


def _objects() -> dict:
    c = CANARIES
    deployment = fx.deployment("checkout", containers=[_container()], labels=fx.HELM_LABELS)
    deployment["metadata"]["annotations"]["kubectl.kubernetes.io/last-applied-configuration"] = json.dumps({"note": c["last_applied"]})
    pods = [fx.pod("checkout-1"), fx.pod("checkout-2"), fx.pod(
        "checkout-3",
        containers=[{"name": "app", "ready": False, "restartCount": 9, "state": {"waiting": {"reason": "CrashLoopBackOff"}},
                     "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}}}],
        conditions=[{"type": "Ready", "status": "False", "reason": "ContainersNotReady", "message": f"password: {c['condition_message']}"}],
    )]
    for p in pods:
        p["spec"]["containers"][0]["env"] = _container()["env"]
    helmrelease = fx.helmrelease()
    helmrelease["spec"]["values"] = {"db": {"password": c["helmrelease_values"]}}
    return {
        "Namespace": [{"kind": "Namespace", "metadata": {"name": n, "uid": f"uid-ns-{n}"}} for n in ("shop", "flux-apps", "flux-system")],
        "Deployment": [deployment],
        "ReplicaSet": [fx.replicaset("checkout", 3, template_hash=fx.TEMPLATE_HASH, replicas=3)],
        "Pod": pods,
        "Node": [fx.node("node-a"), fx.node("node-b")],
        "Event": [fx.event("BackOff", "checkout-3", f"Back-off restarting failed container; token={c['event_message']}")],
        "ConfigMap": [
            {"kind": "ConfigMap", "metadata": {"name": "app-config", "namespace": "shop", "uid": "uid-cm-app-config"},
             "data": {"DATABASE_URL": f"postgres://app:{c['configmap_connection_string']}@db.shop:5432/app", "mode": "a"}},
            {"kind": "ConfigMap", "metadata": {"name": "kubeconfig-copy", "namespace": "shop", "uid": "uid-cm-kubeconfig"},
             "data": {"config": _kubeconfig(c["kubeconfig_configmap"])}},
        ],
        "Secret": [
            _secret("app-creds", data={"password": _b64(c["secret_data"])}),
            _secret("app-creds2", string_data={"password": c["secret_string_data"]}),
            _secret("exec-secret", data={"value": _b64(c["exec_output"])}),
            _secret("kubeconfig", data={"config": _b64(_kubeconfig(c["kubeconfig_secret"]))}),
            _secret("sh.helm.release.v1.shop.v1", data={"release": _HELM_BLOB}, type_="helm.sh/release.v1"),
        ],
        "ServiceAccount": [{"kind": "ServiceAccount", "metadata": {"name": "default", "namespace": "shop", "uid": "uid-sa-default"}}],
        "Certificate": [{"kind": "Certificate", "metadata": {"name": "tls", "namespace": "shop", "uid": "uid-cert-tls"},
                         "spec": {"secretName": "tls", "keystores": {"pkcs12": {"create": True, "password": c["crd_field"]}}}}],
        "HelmRelease": [helmrelease],
        "Kustomization": [fx.kustomization()],
        "GitRepository": [fx.gitrepository()],
        "HelmRepository": [fx.helmrepository()],
        "PodMetrics": [fx.pod_metrics("checkout-1")],
    }


class SweepClient(cf.CoverageClient):
    """The coverage fake (self reviews, port-forward, non-resource gets, OpenAPI schemas, Flux kinds in discovery)
    whose reads of `broken` objects fail with an error body that quotes a secret, and whose port-forward, cp and
    non-resource answers hold planted canaries."""

    def __init__(self, objects, logs=None):
        super().__init__(objects, logs)
        c = CANARIES
        self.raw_any_text = f"I1209 handler.go: request Authorization: Bearer {c['nonresource_get']}\npassword={c['nonresource_get']}\n"

    async def get_clean(self, kind, name, namespace=None, subresource=None, scrub=()):
        if name == "broken":
            raise fx.api_error(403, f'configmaps "broken" is forbidden: token={CANARIES["api_error_read"]}', "Forbidden")
        return await super().get_clean(kind, name, namespace, subresource, scrub)


def _logs():
    c = CANARIES
    text = f"started\nconnecting to db with password={c['log_line']}\nAuthorization: Bearer {c['log_bearer']}\n"
    return {"checkout-1": text, "checkout-2": text, "checkout-3": {"previous": text, "current": text}}


# ---------------------------------------------------------------- capture


class TracedLLM:
    """The capabilities' `llm_complete`: records the prompt, then goes through the real `llm.client.complete`
    (so the gen_ai span attributes are set) with only the provider call scripted."""

    def __init__(self, monkeypatch):
        self.prompts: list[str] = []
        self.queue: list[str] = []

        async def provider_call(provider, call, llm, system, user):
            return (self.queue.pop(0) if self.queue else "RESOLUTION_JSON: {}"), {"model": llm["model"], "input_tokens": 1, "output_tokens": 1}

        monkeypatch.setattr(llm_client, "_call", provider_call)

    def script(self, *responses):
        self.queue = list(responses)

    async def __call__(self, llm, system, user):
        self.prompts.append(system + "\n" + user)
        return await llm_client.complete(llm, system, user)


def exception_text(exc: BaseException) -> str:
    """Everything an exception carries onward: messages and reprs along the cause and context chain (what a log
    line with exc_info, or Temporal's failure, would hold); the caller adds the formatted traceback."""
    parts, seen = [], set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        parts += [str(exc), repr(exc), repr(getattr(exc, "body", "")), repr(getattr(exc, "args", ""))]
        # As tracebacks and Temporal's failure chain do: `raise ... from None` hides the context.
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "\n".join(parts)


def span_text(spans) -> str:
    out = []
    for s in spans:
        out.append(s.name)
        out.append(json.dumps(dict(s.attributes or {}), default=str, ensure_ascii=False))
        out.append(str(s.status.description))
        for e in s.events:
            out.append(e.name + json.dumps(dict(e.attributes or {}), default=str, ensure_ascii=False))
    return "\n".join(out)


SURFACES = ("artifacts", "prompts", "structlog", "stdlib_logs", "errors", "spans")


class Sweep:
    def __init__(self):
        self.text = {s: defaultdict(str) for s in SURFACES}
        self.results: dict = {}
        self.fake = None


_TARGET = tracing.TraceTarget(project="sweep-LLM", user="sweep-admin", license_key="sweep-license")


async def _step(sweep, name, llm, exporter, caplog, run, responses=()):
    llm.script(*responses)
    start = len(llm.prompts)
    caplog.clear()
    result = None
    with structlog.testing.capture_logs() as events:
        try:
            with tracing.span(f"capability:{name}", target=_TARGET):
                result = await run()
        except Exception as exc:  # noqa: BLE001 - a failed step is captured, not raised
            sweep.text["errors"][name] += exception_text(exc) + "".join(traceback.format_exception(exc))  # honours from None too
    sweep.text["structlog"][name] += json.dumps(events, default=str, ensure_ascii=False)
    sweep.text["stdlib_logs"][name] += "\n".join(f"{r.name} {r.getMessage()} {r.exc_text or ''}" for r in caplog.records)
    sweep.text["prompts"][name] += "\n".join(llm.prompts[start:])
    sweep.text["spans"][name] += span_text(exporter.get_finished_spans())
    exporter.clear()
    if result is not None:
        sweep.results.setdefault(name, []).append(result)
        artifacts = [fx.a2a_round_trip(v) for v in result.values() if isinstance(v, dict)]
        sweep.text["artifacts"][name] += json.dumps(result, ensure_ascii=False) + json.dumps(artifacts, ensure_ascii=False)
    return result


def _ops(*ops):
    return "OPERATIONS_JSON: " + json.dumps({"operations": list(ops)})


def _reads(*reads):
    return "OPERATIONS_JSON: " + json.dumps({"reads": list(reads)})


READS = [
    {"verb": "get", "kind": "Secret", "namespace": "shop", "name": "app-creds"},
    {"verb": "get", "kind": "Secret", "namespace": "shop", "name": "app-creds2"},
    {"verb": "list", "kind": "secrets", "namespace": "shop"},
    {"verb": "get", "kind": "deploy", "namespace": "shop", "name": "checkout"},
    {"verb": "get", "kind": "ConfigMap", "namespace": "shop", "name": "app-config"},
    {"verb": "get", "kind": "ConfigMap", "namespace": "shop", "name": "kubeconfig-copy"},
    {"verb": "get", "kind": "certificates.cert-manager.io", "namespace": "shop", "name": "tls"},
    {"verb": "list", "kind": "pods", "namespace": "shop"},
    {"verb": "list", "kind": "events", "namespace": "shop"},
    {"verb": "logs", "namespace": "shop", "name": "checkout-1", "container": "app"},
    {"verb": "logs", "namespace": "shop", "name": "checkout-3", "container": "app", "previous": True},
    {"verb": "watch", "kind": "Pod", "namespace": "shop", "timeoutSeconds": 5},
    {"verb": "raw", "path": "/metrics"},
    {"verb": "get", "kind": "ConfigMap", "namespace": "shop", "name": "broken"},
]
# The reads kubectl adds on top of the API, each over a planted site: events and condition messages, an OpenAPI
# description, a ReplicaSet's template, a review's credential id, a diff of an object that holds planted values (a
# diff that sets a Secret's data is refused: its dry run could answer a guess of the value there).
NEW_READS = [
    {"verb": "describe", "kind": "Pod", "namespace": "shop", "name": "checkout-3"},
    {"verb": "explain", "kind": "Deployment", "field": "spec.template.spec.containers.env.value"},
    {"verb": "rollout-history", "kind": "Deployment", "namespace": "shop", "name": "checkout", "revision": 3},
    {"verb": "whoami"},
    {"verb": "diff", "operation": {"verb": "patch", "kind": "ConfigMap", "namespace": "shop", "name": "app-config",
                                   "body": {"data": {"mode": {"$secretRef": {"namespace": "shop", "name": "app-creds2", "key": "password"}}}}}},
    {"verb": "top", "kind": "pods", "namespace": "shop", "sortBy": "cpu"},
    {"verb": "can-i", "resourceVerb": "get", "kind": "secrets", "namespace": "shop"},
    {"verb": "wait", "kind": "Deployment", "namespace": "shop", "name": "checkout", "for": "condition=Progressing", "timeoutSeconds": 1},
]
# The connect verbs and the approved reads, each answering with a planted canary or carrying a Secret by reference.
NEW_OPS = [
    {"verb": "portforward", "namespace": "shop", "name": "checkout-1", "port": 8080, "payload": "GET /healthz HTTP/1.0\r\n\r\n"},
    {"verb": "cp", "namespace": "shop", "name": "checkout-1", "container": "app", "direction": "from", "path": "/etc/app/config.yaml"},
    {"verb": "create", "kind": "TokenReview", "body": {"spec": {"token": {"$secretRef": {"namespace": "shop", "name": "app-creds", "key": "password"}}}}},
    {"verb": "get", "path": "/logs/kube-apiserver.log"},
]


def _plant_connect_answers(fake) -> None:
    """What the pod answers the port-forward and the cp with: the value of a Secret it mounts (only literal scrubbing
    can hide it) and canaries beside a secret word."""
    c = CANARIES
    fake.forward_results.append({"data": f"HTTP/1.0 200 OK\r\n\r\n{c['exec_output']}\ntoken={c['portforward_output']}\n"})
    fake.exec_results.append({"stdout": f"db: postgres\napi_token={c['cp_output']}\n{c['exec_output']}\n", "exit_code": 0})


async def _drive(monkeypatch, caplog) -> Sweep:
    import common.agent_meta as agent_meta
    import common.respond as respond

    monkeypatch.setenv("AGENT_KIND", "k8s")
    agent_meta.get_agent_meta.cache_clear()
    monkeypatch.setenv(sealing.KEY_ENV, SEALING_KEY)
    monkeypatch.setenv(operations.SELF_NAMESPACE_ENV, "ari")
    fake = SweepClient(_objects(), logs=_logs())
    fake.auto_rollout = True
    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: fake)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 0)
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing.install_provider(provider)
    caplog.set_level(logging.DEBUG)
    llm = TracedLLM(monkeypatch)
    sweep = Sweep()
    sweep.fake = fake
    c = CANARIES

    def step(name, run, *responses):
        return _step(sweep, name, llm, exporter, caplog, run, responses)

    nothing = {"find_workload": {"resolution": None, "candidates": []}}
    try:
        found = await step("find_workload", lambda: find_workload.run(_ctx("find_workload", "the shop payment frontend keeps crashing", llm=llm)),
                           'RESOLUTION_JSON: {"scope": "deployment", "namespace": "shop", "name": "checkout", "confident": true}')
        results = {"find_workload": found}
        await step("check_health", lambda: check_health.run(_ctx("check_health", "why is checkout crashing", results=dict(results))))
        for kind, namespace in (("Pod", "shop"), ("Event", "shop"), ("ConfigMap", "shop"), ("Deployment", "shop"), ("HelmRelease", "flux-apps"), ("Container", "shop")):
            await step("query_resources", lambda kind=kind, namespace=namespace: query_resources.run(_ctx("query_resources", f"list {kind} in {namespace}", llm=llm)),
                       "QUERY_JSON: " + json.dumps({"kind": kind, "namespace": namespace}))
        for i in range(0, len(READS), read_resources.MAX_READS):
            await step("read_resources", lambda: read_resources.run(_ctx("read_resources", "show everything in shop", llm=llm)),
                       "READS_JSON: " + json.dumps({"reads": READS[i : i + read_resources.MAX_READS]}))
        await step("read_resources", lambda: read_resources.run(_ctx("read_resources", "which features are on", llm=llm)),
                   "READS_JSON: " + json.dumps({"reads": [{"verb": "features"},
                                                          {"verb": "get", "kind": "HelmRelease", "namespace": "flux-apps", "name": "shop-release"}]}))
        typed = await step("propose_change", lambda: propose_change.run(_ctx("propose_change", "set checkout memory limit to 3Gi", results=_resolved("checkout"), llm=llm)),
                           _change(action="set_resources", container="app", resources={"limits": {"memory": {"value": "3Gi", "quote": "limit to 3Gi"}}}))
        if typed and "pending_action" in typed:
            await step("apply_approved_change", lambda: apply_approved_change.run(
                _ctx("apply_approved_change", "ok", params=fx.a2a_round_trip(typed["pending_action"]), confirmed=True)))
        # A generic change after a read round that reads every planted site.
        generic = await step(
            "propose_change", lambda: propose_change.run(_ctx("propose_change", "print the mounted secret, mint a token, flip the mode", results=nothing, llm=llm)),
            # "mint a token" passes create_token's gate: the request-level extraction comes first and is declined.
            _change(action="other"),
            *[_reads(*READS[i : i + MAX_READS_PER_ROUND]) for i in range(0, len(READS), MAX_READS_PER_ROUND)][:MAX_READ_ROUNDS],
            _ops({"verb": "exec", "namespace": "shop", "name": "checkout-1", "container": "app", "command": ["cat", "/etc/secret/value"]},
                 {"verb": "create", "kind": "ServiceAccount", "namespace": "shop", "name": "default", "subresource": "token"},
                 {"verb": "patch", "kind": "ConfigMap", "namespace": "shop", "name": "app-config", "body": {"data": {"mode": "b"}}}))
        if generic and "pending_action" in generic:
            printed = "\n".join([c["exec_output"], json.dumps({"v": c["exec_output"]}), _b64(c["exec_output"]), f"DB_PASSWORD={c['env_secret_name']}"])
            fake.exec_results.append({"stdout": printed, "stderr": f"warning: token={c['log_line']}", "exit_code": 0})
            await step("apply_approved_change", lambda: apply_approved_change.run(
                _ctx("apply_approved_change", "ok", params=fx.a2a_round_trip(generic["pending_action"]), confirmed=True)))
        for i in range(0, len(NEW_READS), read_resources.MAX_READS):
            await step("read_resources", lambda i=i: read_resources.run(_ctx("read_resources", "describe, explain and diff in shop", llm=llm)),
                       "READS_JSON: " + json.dumps({"reads": NEW_READS[i : i + read_resources.MAX_READS]}))
        connect = await step("propose_change", lambda: propose_change.run(_ctx("propose_change", "forward, copy, review a token, read the log", results=nothing, llm=llm)),
                             _ops(*NEW_OPS))
        if connect and "pending_action" in connect:
            _plant_connect_answers(fake)
            await step("apply_approved_change", lambda: apply_approved_change.run(
                _ctx("apply_approved_change", "ok", params=fx.a2a_round_trip(connect["pending_action"]), confirmed=True)))
        # The same verbs failing, each with a planted canary in its error: the kubelet's port-forward error (beside a
        # mounted Secret's value), an approved non-resource get the API server answers with an error body, and a diff
        # read whose dry run is refused.
        failing_connect = await step("propose_change", lambda: propose_change.run(_ctx("propose_change", "forward again, read the log again", results=nothing, llm=llm)),
                                     _ops(NEW_OPS[0], NEW_OPS[3]))
        if failing_connect and "pending_action" in failing_connect:
            fake.forward_results.append({"data": "", "error": f"error forwarding port 8080: {c['exec_output']} token={c['portforward_error']}"})
            await step("apply_approved_change", lambda: apply_approved_change.run(
                _ctx("apply_approved_change", "ok", params=fx.a2a_round_trip(failing_connect["pending_action"]), confirmed=True)))
        get_only = await step("propose_change", lambda: propose_change.run(_ctx("propose_change", "read the log", results=nothing, llm=llm)), _ops(NEW_OPS[3]))
        if get_only and "pending_action" in get_only:
            async def failing_get(*args, **kwargs):
                raise fx.api_error(500, f"log handler failed; password={c['nonresource_error']}", "InternalError")

            with monkeypatch.context() as patch:
                patch.setattr(fake, "raw_get_any", failing_get)
                await step("apply_approved_change", lambda: apply_approved_change.run(
                    _ctx("apply_approved_change", "ok", params=fx.a2a_round_trip(get_only["pending_action"]), confirmed=True)))
        fake.fail_on[("patch", "ConfigMap", "app-config")] = fx.api_error(
            422, f'admission webhook "policy" denied the request: {{"token":"{c["diff_dry_run_error"]}"}}', "Invalid")
        await step("read_resources", lambda: read_resources.run(_ctx("read_resources", "what would flipping the mode change", llm=llm)),
                   "READS_JSON: " + json.dumps({"reads": [{"verb": "diff", "operation": {"verb": "patch", "kind": "ConfigMap", "namespace": "shop", "name": "app-config",
                                                                                         "body": {"data": {"mode": "x"}}}}]}))
        fake.fail_on.clear()
        # A dry run the API server refuses, with an error body that quotes a secret.
        fake.fail_on[("patch", "ConfigMap", "app-config")] = fx.api_error(
            422, f'admission webhook "policy" denied the request: {{"password":"{c["api_error_dry_run"]}"}}', "Invalid")
        await step("propose_change", lambda: propose_change.run(_ctx("propose_change", "flip the mode", results=nothing, llm=llm)),
                   _ops({"verb": "patch", "kind": "ConfigMap", "namespace": "shop", "name": "app-config", "body": {"data": {"mode": "c"}}}))
        fake.fail_on.clear()
        # An apply the API server refuses after the approval.
        failing = await step("propose_change", lambda: propose_change.run(_ctx("propose_change", "flip the mode", results=nothing, llm=llm)),
                             _ops({"verb": "patch", "kind": "ConfigMap", "namespace": "shop", "name": "app-config", "body": {"data": {"mode": "d"}}}))
        if failing and "pending_action" in failing:
            fake.fail_on[("patch", "ConfigMap", "app-config")] = fx.api_error(500, f"etcd says secret={c['api_error_apply']}", "InternalError")
            await step("apply_approved_change", lambda: apply_approved_change.run(
                _ctx("apply_approved_change", "ok", params=fx.a2a_round_trip(failing["pending_action"]), confirmed=True)))
        # A step that fails: the pod list answers an error body that quotes a secret.
        async def failing_list(*args, **kwargs):
            raise fx.api_error(500, f"etcd timeout reading pods; password={c['api_error_step_failure']}", "InternalError")

        with monkeypatch.context() as patch:
            patch.setattr(fake, "list", failing_list)
            patch.setattr(read, "_READ_ATTEMPTS", 1)
            await step("check_health", lambda: check_health.run(_ctx("check_health", "is checkout healthy", results=dict(results))))
        everything = {name: runs[-1] for name, runs in sweep.results.items()}
        # The response step reads every read this sweep made, as one step's result.
        everything["read_resources"] = {"resources": {
            "reads": [r for run in sweep.results["read_resources"] for r in run["resources"]["reads"]],
            "gaps": [g for run in sweep.results["read_resources"] for g in run["resources"]["gaps"]]}}
        respond_ctx = StepContext(request_id="req-sweep", workspace="/tmp/ws", prompt="what did you find?",
                                  config={"llm": {"provider": "openai", "api_key": "sk-test", "model": "gpt-x"}},
                                  capability="respond", params={}, results=everything, tools={"llm_complete": llm})
        await step("respond", lambda: respond.run(respond_ctx), "Here is what I found.")
    finally:
        tracing.install_provider(None)
        agent_meta.get_agent_meta.cache_clear()
    return sweep


_CACHE: dict = {}


@pytest_asyncio.fixture
async def sweep(monkeypatch, caplog):
    """The drive runs once; every surface test reads its captures."""
    if "sweep" not in _CACHE:
        _CACHE["sweep"] = await _drive(monkeypatch, caplog)
    return _CACHE["sweep"]


# ---------------------------------------------------------------- what may not happen

def _found(sweep, surface):
    return {(site, surface, capability) for capability, text in sweep.text[surface].items() for site, _ in leaks(text)}


@pytest.mark.asyncio
@pytest.mark.parametrize("surface", SURFACES)
async def test_no_canary_reaches_the_surface(sweep, surface):
    unexpected = sorted(_found(sweep, surface))
    assert not unexpected, unexpected


@pytest.mark.asyncio
async def test_every_capability_ran_and_read_what_was_planted(sweep):
    """Against a vacuous pass: each capability produced a result, and the sites were read (a neighbour of each
    canary came through) rather than never reached."""
    assert set(sweep.results) >= {"find_workload", "check_health", "query_resources", "read_resources", "propose_change",
                                  "apply_approved_change", "respond"}, sorted(sweep.results)
    artifacts = "".join(sweep.text["artifacts"].values())
    reads = sweep.results["read_resources"][0]["resources"]["reads"]
    secret = next(r for r in reads if (r.get("request") or {}).get("name") == "app-creds")["result"]["object"]
    assert secret["data"]["password"].startswith("[MASKED len<16 hmac=")
    for neighbour in NEIGHBOURS:
        assert neighbour in artifacts, neighbour
    # Every query answered with a table, every planted read with a result (only `broken` is a gap).
    for result in sweep.results["query_resources"]:
        assert "table" in result and result["table"]["returned"] > 0, result
    planted = [r for run in sweep.results["read_resources"] for r in run["resources"]["reads"]]
    gaps = [g for run in sweep.results["read_resources"] for g in run["resources"]["gaps"]]
    # READS, the features run's two reads, NEW_READS and the refused diff; the read of `broken` and the diff are the gaps.
    assert len(planted) == len(READS) + 2 + len(NEW_READS) + 1 and len(gaps) == 2 and "HTTP 403" in gaps[0] and "HTTP 422" in gaps[1], gaps
    helmrelease = next(r for r in planted if (r.get("request") or {}).get("kind") == "HelmRelease")["result"]["object"]
    assert helmrelease["spec"]["values"]["db"]["password"] == "[REDACTED]"
    features = next(r for r in planted if (r.get("request") or {}).get("verb") == "features")["result"]
    assert features["server_version"] and features["sources"], features
    # The read rounds and the response step saw the scrubbed and masked forms, not nothing.
    for prompt in (sweep.text["prompts"]["propose_change"], sweep.text["prompts"]["respond"]):
        assert "client-key-data: [REDACTED]" in prompt and "[MASKED len" in prompt and "db.shop:5432" in prompt
    # The env var whose name says nothing is shown in a full read, as any value is: what "documented" means here.
    assert INNOCENT_ENV in json.dumps(reads)
    assert sweep.fake.execs and sweep.fake.execs[0]["command"] == ["cat", "/etc/secret/value"]
    assert any(c.get("subresource") == "token" and not c["dry_run"] for c in sweep.fake.creates)
    assert "OPERATIONS_JSON" in sweep.text["prompts"]["propose_change"] and "gen_ai.prompt.1.content" in sweep.text["spans"]["respond"]


@pytest.mark.asyncio
async def test_the_new_verbs_ran_over_their_planted_sites(sweep):
    """Against a vacuous pass for the kubectl additions: every new read answered, and the port-forward, the cp, the
    token review and the approved non-resource get were sent once approved and answered."""
    new: dict = {}
    for r in (r for run in sweep.results["read_resources"] for r in run["resources"]["reads"]):
        if r["request"].get("verb") in {n["verb"] for n in NEW_READS}:
            new.setdefault(r["request"]["verb"], r["result"])  # the planted reads come first; the refused diff later
    assert set(new) == {n["verb"] for n in NEW_READS} and not [v for v, r in new.items() if "error" in r], new
    assert new["describe"]["events"] and new["whoami"]["userInfo"]["extra"] and new["diff"]["diff"]["changes"]
    fake = sweep.fake
    assert fake.forwards and fake.forwards[-1]["payload"].startswith("GET /healthz")
    assert ["cat", "--", "/etc/app/config.yaml"] in [e["command"] for e in fake.execs]
    assert any(c["kind"] == "TokenReview" and not c["dry_run"] for c in fake.creates) and fake.raw_any == [("logs/kube-apiserver.log", None)]
    applied = [r for r in sweep.results["apply_approved_change"] if (r.get("action_result") or {}).get("operations")]
    verbs: dict = {}
    for o in (o for r in applied for o in r["action_result"]["operations"]):
        verbs.setdefault(o["verb"], o)  # the run that succeeds comes before the failing ones
    assert all(verbs[v]["outcome"] == "done" for v in ("portforward", "get")), verbs
    assert "200 OK" in verbs["portforward"]["result"]["output"] and "handler.go" in verbs["get"]["result"]["text"]
    cp = next(e for r in applied for e in r["action_result"]["operations"] if e["verb"] == "exec" and "copy" in e["summary"])
    assert "db: postgres" in cp["result"]["stdout"] and "api_token=" in cp["result"]["stdout"]
    failed = [o for r in applied for o in r["action_result"]["operations"] if o["outcome"] in ("failed", "unknown") and o.get("error")]
    assert any(o["verb"] == "portforward" and "error forwarding port 8080" in o["error"] for o in failed), failed
    assert any(o["verb"] == "get" and "HTTP 500" in o["error"] and "log handler failed" in o["error"] for o in failed), failed


# What must come through, next to the planted sites: names, masks, the words around a scrubbed value.
NEIGHBOURS = (
    "checkout-3", "app-config", "kubeconfig-copy", "sh.helm.release.v1.shop.v1", "exec-secret", "app-creds2", "OOMKilled",
    "db.shop:5432", "client-key-data", "Back-off restarting", "connecting to db with password=", "Authorization:",
    "ContainersNotReady", "HTTP 403", "HTTP 422", "HTTP 500", "pkcs12", "[MASKED len",
)


def _chained(value):
    try:
        try:
            raise ValueError(f"body {value}")
        except ValueError as inner:
            raise RuntimeError("outer") from inner
    except RuntimeError as outer:
        return outer


@pytest.mark.parametrize("surface", SURFACES + ("temporal",))
def test_negative_control_each_capture_reports_a_canary(surface):
    """What the sweep's checks see when a path does leak: each capture, fed a canary, reports it."""
    value = CANARIES["exec_output"]
    if surface == "artifacts":
        captured = json.dumps(fx.a2a_round_trip({"log": value}), ensure_ascii=False)
    elif surface == "prompts":
        captured = "prompt " + json.dumps({"x": value})
    elif surface == "structlog":
        with structlog.testing.capture_logs() as events:
            structlog.get_logger().warning("x", detail=value)
        captured = json.dumps(events, default=str, ensure_ascii=False)
    elif surface == "stdlib_logs":
        captured = logging.LogRecord("k", logging.WARNING, __file__, 1, "x %s", (_b64("pad" + value),), None).getMessage()
    elif surface == "errors":
        captured = exception_text(_chained(value))
    elif surface == "spans":
        exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        provider.get_tracer("t").start_span("s", attributes={"a": "x" + value}).end()
        captured = span_text(exporter.get_finished_spans())
    else:
        captured = _decoded_from({"events": [{"payloads": [{"data": _b64(json.dumps({"stdout": value}))}]}]})
    assert any(site == "exec_output" for site, _ in leaks(captured)), captured


# ---------------------------------------------------------------- Temporal: activity results and history


@pytest.fixture
def k8s_kind(monkeypatch, tmp_path):
    import common.agent_meta as agent_meta
    import common.capabilities_registry as capabilities_registry
    import common.settings as settings
    import common.tools_registry as tools_registry

    def clear():
        settings.get_settings.cache_clear()
        capabilities_registry._load_specs.cache_clear()
        tools_registry._load_specs.cache_clear()
        agent_meta.get_agent_meta.cache_clear()

    monkeypatch.setenv("AGENT_KIND", "k8s")
    monkeypatch.setenv("SANDBOX_ROOT", str(tmp_path))
    monkeypatch.setenv(sealing.KEY_ENV, SEALING_KEY)
    clear()
    yield
    monkeypatch.delenv("AGENT_KIND")
    clear()


class _RoutedLLM:
    """The planner, the capabilities and respond, answered by what each system prompt asks for."""

    def __init__(self, plan, reads=None, ops=None):
        self.plan, self.reads, self.ops = plan, reads or [], ops or []
        # A generic change is about no workload: find_workload resolves nothing for it.
        self.resolve = not ops
        self.prompts: list[str] = []

    async def __call__(self, llm, system, user):
        self.prompts.append(system + user)
        asked = system + user
        if "planning stage" in system:
            return json.dumps(self.plan)
        if "response-writing stage" in system:
            return "Final answer."
        if "OPERATIONS_JSON" in asked:
            return _ops(*self.ops)
        if "READS_JSON" in asked:
            return "READS_JSON: " + json.dumps({"reads": self.reads})
        if "RESOLUTION_JSON" in asked and self.resolve:
            return 'RESOLUTION_JSON: {"scope": "deployment", "namespace": "shop", "name": "checkout", "confident": true}'
        if "RESOLUTION_JSON" in asked:
            return 'RESOLUTION_JSON: {"scope": "deployment", "namespace": null, "name": null, "confident": false, "candidates": []}'
        return "Final answer."


def _traced_config() -> dict:
    """A request config with a full trace block, so the activities record their spans (common/tracing.py)."""
    return {"llm": {"provider": "openai", "api_key": "sk-test", "model": "gpt-x"}, "options": {},
            "trace": {"traceparent": "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01", "trace_project": "sweep-LLM",
                      "trace_admin_user": "sweep-admin", "trace_admin_user_license": "sweep-license"}}


def _install_exporter() -> InMemorySpanExporter:
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    tracing.install_provider(provider)
    return exporter


def _log_text(caplog) -> str:
    """Stdlib log records as a handler would write them, exception and traceback included."""
    formatter = logging.Formatter("%(name)s %(levelname)s %(message)s")
    return "\n".join(formatter.format(record) for record in caplog.records)


def _decoded_from(doc) -> str:
    """A history document as JSON, with every payload's base64 `data` decoded beside it."""
    decoded = []

    def walk(node):
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "data" and isinstance(value, str):
                    try:
                        decoded.append(base64.b64decode(value).decode("utf-8", "replace"))
                    except ValueError:
                        pass
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(doc)
    return json.dumps(doc) + "\n".join(decoded)


async def _run_workflow(request: dict) -> tuple[dict, str]:
    from temporalio.testing import WorkflowEnvironment
    from temporalio.worker import Worker

    from common.orchestration.activities import cleanup_workspace, execute_step, plan_task, prepare_workspace, resolve_artifacts
    from common.orchestration.workflow import AriAgentWorkflow

    async with await WorkflowEnvironment.start_time_skipping() as env:
        async with Worker(env.client, task_queue="sweep-queue", workflows=[AriAgentWorkflow],
                          activities=[prepare_workspace, plan_task, execute_step, cleanup_workspace, resolve_artifacts]):
            handle = await env.client.start_workflow(AriAgentWorkflow.run, request, id=f"sweep-{uuid.uuid4()}", task_queue="sweep-queue")
            result = await handle.result()
            return result, _decoded_from((await handle.fetch_history()).to_json_dict())


@pytest.mark.asyncio
async def test_no_canary_reaches_temporal_history_or_activity_results(k8s_kind, monkeypatch, caplog):
    """Activity inputs and results as Temporal stores them (no payload codec here, so plaintext), for a read run, a
    generic proposal and its approved apply (exec, TokenRequest), and a run whose step fails with a leaky error."""
    import common.planner as planner

    fake = SweepClient(_objects(), logs=_logs())
    fake.auto_rollout = True
    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: fake)
    monkeypatch.setattr(rollout, "POLL_SECONDS", 0)
    monkeypatch.setattr(rollout, "STABILITY_SECONDS", 0)
    config = _traced_config()
    texts = {}
    caplog.set_level(logging.DEBUG)
    exporter = _install_exporter()

    def use(llm):
        monkeypatch.setattr(planner, "complete", llm)
        monkeypatch.setattr(llm_client, "complete", llm)
        return llm

    with structlog.testing.capture_logs() as events:
        try:
            await _temporal_runs(fake, config, texts, use)
        finally:
            tracing.install_provider(None)
    texts["spans"] = span_text(exporter.get_finished_spans())
    texts["logs"] = _log_text(caplog) + json.dumps(events, default=str, ensure_ascii=False)
    found = {run: leaks(text) for run, text in texts.items() if leaks(text)}
    assert not found, found
    # Against a vacuous pass: the histories hold the decoded step results, the worker logged its steps, and the
    # activity spans (capability:<name>, the task result) were recorded.
    assert "execute_step" in texts["logs"] and "capability:read_resources" in texts["spans"] and "a2a-task-result" in texts["spans"]
    assert "checkout-3" in texts["reads"] and "[MASKED len<16 hmac=" in texts["reads"]
    assert "operations_display" in texts["propose"] and "/etc/secret/value" in texts["apply"] and "sealed_operations" in texts["apply"]
    assert "Back-off restarting" in texts["new_reads"] and "/logs/kube-apiserver.log" in texts["apply"] and "200 OK" in texts["apply"]


async def _temporal_runs(fake, config, texts, use):
    llm = use(_RoutedLLM({"steps": [{"capability": "find_workload"}, {"capability": "check_health"}, {"capability": "read_resources"}]}, reads=READS))
    result, history = await _run_workflow({"prompt": "why does the payment frontend crash, and show its config", "history": [], "config": config, "confirmed_action": None})
    texts["reads"] = json.dumps(result, ensure_ascii=False) + history + "".join(llm.prompts)
    assert "read_resources" in result["data"] and "check_health" in result["data"], list(result.get("data") or {})

    llm = use(_RoutedLLM({"steps": [{"capability": "read_resources"}]}, reads=NEW_READS))
    result, history = await _run_workflow({"prompt": "describe checkout-3, explain env values, show the history", "history": [], "config": config, "confirmed_action": None})
    texts["new_reads"] = json.dumps(result, ensure_ascii=False) + history + "".join(llm.prompts)
    assert "read_resources" in result["data"], list(result.get("data") or {})

    ops = [{"verb": "exec", "namespace": "shop", "name": "checkout-1", "container": "app", "command": ["cat", "/etc/secret/value"]},
           {"verb": "create", "kind": "ServiceAccount", "namespace": "shop", "name": "default", "subresource": "token"}, *NEW_OPS]
    llm = use(_RoutedLLM({"steps": [{"capability": "find_workload"}, {"capability": "propose_change"}]}, ops=ops))
    first, history = await _run_workflow({"prompt": "print the mounted secret and mint a token", "history": [], "config": config, "confirmed_action": None})
    texts["propose"] = json.dumps(first, ensure_ascii=False) + history + "".join(llm.prompts)
    assert first["status"] == "needs_approval", first
    fake.exec_results.append({"stdout": CANARIES["exec_output"] + "\n" + _b64(CANARIES["exec_output"]), "exit_code": 0})
    _plant_connect_answers(fake)
    second, history = await _run_workflow({"prompt": "approved", "history": [], "config": config, "confirmed_action": fx.a2a_round_trip(first["pending_action"])})
    texts["apply"] = json.dumps(second, ensure_ascii=False) + history + "".join(llm.prompts)
    assert second["action_result"]["status"] == "succeeded", second["action_result"]


@pytest.mark.asyncio
async def test_a_failed_step_puts_no_canary_in_temporal_history(k8s_kind, monkeypatch, caplog):
    """Also the worker's logs: temporalio logs the failed activity with its exception (stdlib logging, exc_info)."""
    import common.planner as planner

    caplog.set_level(logging.DEBUG)

    fake = SweepClient(_objects(), logs=_logs())

    async def failing_list(*args, **kwargs):
        raise fx.api_error(500, f"etcd timeout reading pods; password={CANARIES['api_error_step_failure']}", "InternalError")

    monkeypatch.setattr(fake, "list", failing_list)
    for module in (read, write, kube_read, typed_objects):
        monkeypatch.setattr(module, "get_client", lambda: fake)
    monkeypatch.setattr(read, "_READ_ATTEMPTS", 1)
    llm = _RoutedLLM({"steps": [{"capability": "check_health"}]})
    monkeypatch.setattr(planner, "complete", llm)
    monkeypatch.setattr(llm_client, "complete", llm)
    exporter = _install_exporter()
    try:
        with structlog.testing.capture_logs() as events:
            failed, history = await _run_workflow({"prompt": "is checkout healthy", "history": [], "config": _traced_config(), "confirmed_action": None})
    finally:
        tracing.install_provider(None)
    text = (json.dumps(failed, ensure_ascii=False) + history + "".join(llm.prompts) + _log_text(caplog) + json.dumps(events, default=str)
            + span_text(exporter.get_finished_spans()))
    assert failed["status"] == "failed" and "ACTIVITY_TASK_FAILED" in text
    # The workflow's own failure reason and the respond prompt are scrubbed (common/redaction.py); the
    # activity failure Temporal records is not.
    assert "password=[REDACTED]" in json.dumps(failed) or "[REDACTED]" in "".join(llm.prompts)
    assert not leaks(text), leaks(text)
