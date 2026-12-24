"""The Flux actions against a real API server (a local kind cluster; see conftest.py) with the Flux CRDs installed and
no Flux controller running: the real server-side dry run changes nothing, the approved uid-bound write lands, and
the verification reads the outcome from status. The controllers' part is simulated by the test: a task that
writes status.lastHandledReconcileAt and the Ready condition through the status subresource, under a field
manager of its own, once it sees a reconcile request. A canary in a HelmRelease's values, a source's URL and a
Ready message must appear in no proposal, result or error.

Cluster: any kind cluster with the Flux CRDs only, e.g. the CustomResourceDefinitions of a flux2 release's
install.yaml applied with kubectl --server-side. Without them these tests are skipped.
"""

import asyncio
import json
import uuid

import pytest
import pytest_asyncio

pytest.importorskip("kubernetes")

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx  # noqa: E402

from k8s_agent.actions import flux as flux_actions  # noqa: E402
from k8s_agent.capabilities import apply_approved_change, find_workload, propose_change  # noqa: E402
from k8s_agent.tools import discovery  # noqa: E402
from k8s_agent.tools import flux as fluxtools  # noqa: E402

pytestmark = [pytest.mark.kind, pytest.mark.asyncio]

MERGE = "application/merge-patch+json"
_SIMULATED_MANAGER = "test-flux-controller"


@pytest_asyncio.fixture
async def flux_kube(agent_kube, monkeypatch):
    try:
        await fluxtools.flux_kind(agent_kube, "HelmRelease")
    except discovery.UnknownKind:
        pytest.skip("the kind cluster does not serve the Flux CRDs (install the CustomResourceDefinitions of a flux2 release)")
    monkeypatch.setattr(flux_actions, "SOURCE_WAIT_SECONDS", 30)
    return agent_kube


async def _create(kube, kind, namespace, name, spec):
    k = await fluxtools.flux_kind(kube, kind)
    body = {"apiVersion": k.api_version, "kind": kind, "metadata": {"name": name, "namespace": namespace}, "spec": spec}
    return await kube.create(k, namespace, body, False)


async def _get(kube, kind, namespace, name):
    return await kube.get_clean(await fluxtools.flux_kind(kube, kind), name, namespace)


def _condition(status, message, generation):
    reason = {"True": "ReconciliationSucceeded", "False": "ReconciliationFailed"}.get(status, "Progressing")
    return {"type": "Ready", "status": status, "reason": reason, "message": message, "observedGeneration": generation,
            "lastTransitionTime": "2026-12-09T00:00:00Z"}


class Controller:
    """Plays the Flux controllers for the objects it is given: each reconcile request it sees on one of them is
    marked handled, for the current generation, with the Ready status chosen for that object."""

    def __init__(self, kube, namespace, outcomes):
        self.kube, self.namespace, self.outcomes = kube, namespace, outcomes
        self.task = None

    async def _once(self):
        for (kind, name), (ready, message) in self.outcomes.items():
            raw = await _get(self.kube, kind, self.namespace, name)
            token = (raw["metadata"].get("annotations") or {}).get(fluxtools.REQUESTED_AT)
            status = raw.get("status") or {}
            if not token or status.get("lastHandledReconcileAt") == token or (raw.get("spec") or {}).get("suspend"):
                continue
            generation = raw["metadata"]["generation"]
            body = {"status": {"lastHandledReconcileAt": token, "observedGeneration": generation, "conditions": [_condition(ready, message, generation)]}}
            k = await fluxtools.flux_kind(self.kube, kind)
            await self.kube.patch_clean(k, name, self.namespace, body, MERGE, False, subresource="status", field_manager=_SIMULATED_MANAGER)

    async def _run(self):
        for _ in range(240):
            await self._once()
            await asyncio.sleep(0.5)

    def __enter__(self):
        self.task = asyncio.get_running_loop().create_task(self._run())
        return self

    def __exit__(self, *exc):
        self.task.cancel()


async def _repository(kube, namespace):
    await _create(kube, "HelmRepository", namespace, "charts", {"interval": "10m", "url": f"https://reader:{fx.CANARY}@charts.example.invalid"})


async def _helmrelease(kube, namespace, name="podinfo"):
    spec = {
        "interval": "10m",
        "chart": {"spec": {"chart": "podinfo", "version": "6.x", "sourceRef": {"kind": "HelmRepository", "name": "charts"}}},
        "values": {"db": {"password": fx.CANARY}},
    }
    await _create(kube, "HelmRelease", namespace, name, spec)


async def _kustomization(kube, namespace):
    await _create(kube, "GitRepository", namespace, "fleet", {"interval": "10m", "url": f"https://bot:{fx.CANARY}@git.example.invalid/fleet.git", "ref": {"branch": "main"}})
    spec = {"interval": "10m", "path": "./apps", "prune": True, "sourceRef": {"kind": "GitRepository", "name": "fleet"}}
    await _create(kube, "Kustomization", namespace, "apps", spec)


def _resolved(kind, name, namespace):
    return {"find_workload": {"resolution": {"scope": "flux", "kind": kind, "namespace": namespace, "name": name}}}


def _no_canary(*things):
    for thing in things:
        assert fx.CANARY not in json.dumps(thing, default=str)


async def _propose(prompt, action, results):
    llm = ScriptedLLM(_change(action=action))
    result = await propose_change.run(_ctx("propose_change", prompt, results=results, llm=llm))
    _no_canary(result, llm.prompts)
    assert "pending_action" in result, result
    return fx.a2a_round_trip(result["pending_action"])


async def _apply(pa):
    result = (await asyncio.wait_for(apply_approved_change.run(_ctx("apply_approved_change", "", params=pa, confirmed=True)), timeout=180))["action_result"]
    _no_canary(result)
    return result


async def test_reconcile_dry_runs_writes_bound_to_uid_and_verifies(flux_kube, namespace):
    await _repository(flux_kube, namespace)
    await _helmrelease(flux_kube, namespace)
    pa = await _propose(f"reconcile helmrelease podinfo in namespace {namespace}", "flux_reconcile", _resolved("HelmRelease", "podinfo", namespace))
    assert pa["targets"][0]["apiVersion"].startswith("helm.toolkit.fluxcd.io/") and pa["dry_run"]["resource"] == "HelmRelease"
    # The server-side dry run changed nothing.
    assert fluxtools.REQUESTED_AT not in ((await _get(flux_kube, "HelmRelease", namespace, "podinfo"))["metadata"].get("annotations") or {})
    with Controller(flux_kube, namespace, {("HelmRelease", "podinfo"): ("True", "Helm install succeeded")}):
        result = await _apply(pa)
    assert result["status"] == "succeeded", result
    raw = await _get(flux_kube, "HelmRelease", namespace, "podinfo")
    assert raw["metadata"]["annotations"][fluxtools.REQUESTED_AT] == pa["requested_at"]
    assert raw["status"]["lastHandledReconcileAt"] == pa["requested_at"]


async def test_reconcile_with_source_requests_the_chain_in_order(flux_kube, namespace):
    await _repository(flux_kube, namespace)
    await _helmrelease(flux_kube, namespace)
    await _create(flux_kube, "HelmChart", namespace, f"{namespace}-podinfo",
                  {"interval": "10m", "chart": "podinfo", "version": "6.x", "sourceRef": {"kind": "HelmRepository", "name": "charts"}})
    pa = await _propose("reconcile hr podinfo --with-source", "flux_reconcile", _resolved("HelmRelease", "podinfo", namespace))
    assert [t["kind"] for t in pa["targets"]] == ["HelmRepository", "HelmChart", "HelmRelease"]
    outcomes = {("HelmRepository", "charts"): ("True", "stored index"), ("HelmChart", f"{namespace}-podinfo"): ("True", "pulled chart"),
                ("HelmRelease", "podinfo"): ("True", "upgraded")}
    with Controller(flux_kube, namespace, outcomes):
        result = await _apply(pa)
    assert result["status"] == "succeeded", result
    for kind, name in outcomes:
        raw = await _get(flux_kube, kind, namespace, name)
        assert raw["metadata"]["annotations"][fluxtools.REQUESTED_AT] == pa["requested_at"], kind


async def test_a_failed_reconcile_reports_the_ready_message_without_the_secret(flux_kube, namespace):
    await _repository(flux_kube, namespace)
    await _helmrelease(flux_kube, namespace)
    pa = await _propose("reconcile helmrelease podinfo", "flux_reconcile", _resolved("HelmRelease", "podinfo", namespace))
    with Controller(flux_kube, namespace, {("HelmRelease", "podinfo"): ("False", f"install retries exhausted, token={fx.CANARY}")}):
        result = await _apply(pa)
    assert result["status"] == "reconcile_failed" and "install retries exhausted" in result["verification"]["detail"]


async def test_suspend_then_resume_a_kustomization(flux_kube, namespace):
    await _kustomization(flux_kube, namespace)
    results = _resolved("Kustomization", "apps", namespace)
    pa = await _propose("suspend kustomization apps", "flux_suspend", results)
    assert pa["categories"] == ["patch:Kustomization"]
    assert not (await _get(flux_kube, "Kustomization", namespace, "apps"))["spec"].get("suspend")
    result = await _apply(pa)
    assert result["status"] == "succeeded", result
    assert (await _get(flux_kube, "Kustomization", namespace, "apps"))["spec"]["suspend"] is True

    pa = await _propose("resume kustomization apps", "flux_resume", results)
    with Controller(flux_kube, namespace, {("Kustomization", "apps"): ("True", "Applied revision: main@sha1:1111")}):
        result = await _apply(pa)
    assert result["status"] == "succeeded", result
    raw = await _get(flux_kube, "Kustomization", namespace, "apps")
    assert raw["spec"]["suspend"] is False and raw["metadata"]["annotations"][fluxtools.REQUESTED_AT] == pa["requested_at"]


async def test_the_api_server_refuses_a_uid_bound_patch_of_an_object_made_again(flux_kube, namespace):
    await _kustomization(flux_kube, namespace)
    pa = await _propose("suspend kustomization apps", "flux_suspend", _resolved("Kustomization", "apps", namespace))
    k = await fluxtools.flux_kind(flux_kube, "Kustomization")
    await flux_kube.delete_clean(k, "apps", namespace, False)
    for _ in range(30):
        try:
            await _get(flux_kube, "Kustomization", namespace, "apps")
        except Exception:  # noqa: BLE001 — gone
            break
        await asyncio.sleep(0.5)
    await _create(flux_kube, "Kustomization", namespace, "apps", {"interval": "10m", "path": "./apps", "prune": True, "sourceRef": {"kind": "GitRepository", "name": "fleet"}})
    from common.capabilities_base import StepRefused

    with pytest.raises(StepRefused, match="deleted and created again"):
        await _apply(pa)
    # The binding itself, as the write sends it: the API server refuses a patch whose uid is not the object's.
    with pytest.raises(Exception) as caught:
        await flux_kube.patch_clean(k, "apps", namespace, {"metadata": {"uid": pa["snapshot"]["uid"]}, "spec": {"suspend": True}}, MERGE, False)
    assert getattr(caught.value, "status", None) in (409, 422)
    assert not (await _get(flux_kube, "Kustomization", namespace, "apps"))["spec"].get("suspend")


async def test_a_flux_request_resolves_to_the_flux_object(flux_kube, namespace):
    await _repository(flux_kube, namespace)
    await _helmrelease(flux_kube, namespace, name=f"rel-{uuid.uuid4().hex[:5]}")
    name = next(o["name"] for o in await fluxtools.list_flux_objects(namespace) if o["kind"] == "HelmRelease")
    result = await find_workload.run(_ctx("find_workload", f"suspend helmrelease {name} in namespace {namespace}", llm=ScriptedLLM()))
    assert result["resolution"] == {"scope": "flux", "kind": "HelmRelease", "namespace": namespace, "name": name}
