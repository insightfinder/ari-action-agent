"""The Flux actions (flux_reconcile, flux_suspend, flux_resume) and the resolution of Flux objects, against the fake
cluster: proposals with their guardrail metadata, every refusal, drift at approval, write errors and retries,
the verification outcomes, and a planted canary (a HelmRelease's values, a source's URL, a condition message, an
API error) that appears in no proposal, prompt, result or error.

Flux kinds are served through discovery here (fx.FLUX_API_RESOURCES); the fake's flux_controller plays the
controllers' part: a written reconcile request is handled at once with the Ready condition a test chose.
"""

import json
import re
import sys
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx  # noqa: E402
from test_k8s_change_actions import _apply, _obj, build_cluster  # noqa: E402

from common.capabilities_base import StepRefused  # noqa: E402
from k8s_agent import actions  # noqa: E402
from k8s_agent.actions import flux as flux_actions  # noqa: E402
from k8s_agent.capabilities import check_health, find_workload, propose_change  # noqa: E402
from k8s_agent.tools import discovery, policy, typed_objects  # noqa: E402
from k8s_agent.tools import flux as fluxtools  # noqa: E402

_KS_LABELS = {"kustomize.toolkit.fluxcd.io/name": "apps", "kustomize.toolkit.fluxcd.io/namespace": "flux-system"}
_SECRET_URL = f"https://deploy-bot:{fx.CANARY}@git.example.invalid/acme/fleet.git"


def _inventory(count, namespace="shop"):
    return {"entries": [{"id": f"{namespace}_obj{i}_apps_Deployment", "v": "v1"} for i in range(count)]}


def _podinfo():
    spec = {
        "interval": "10m",
        "chart": {"spec": {"chart": "podinfo", "version": "6.x", "sourceRef": {"kind": "HelmRepository", "name": "charts"}}},
        "values": {"db": {"password": fx.CANARY}},
    }
    status = {"history": [{"chartVersion": "6.5.0"}], "lastAttemptedRevision": "6.5.0", "inventory": _inventory(3)}
    return fx.flux_object("HelmRelease", "podinfo", spec=spec, status=status, labels=_KS_LABELS)


def _apps():
    spec = {"interval": "10m", "path": "./apps", "prune": True, "sourceRef": {"kind": "GitRepository", "name": "fleet"}}
    status = {"lastAppliedRevision": "main@sha1:1111", "lastAttemptedRevision": "main@sha1:1111", "inventory": _inventory(3)}
    return fx.flux_object("Kustomization", "apps", "flux-system", spec=spec, status=status)


@pytest.fixture
def cluster(monkeypatch):
    fake = build_cluster(monkeypatch)
    fake.extra_resources = list(fx.FLUX_API_RESOURCES)
    fake.objects["Deployment"].append(fx.deployment("podinfo"))
    fake.objects["HelmRelease"] = [_podinfo()]
    fake.objects["HelmChart"] = [
        fx.flux_object("HelmChart", "flux-apps-podinfo", spec={"chart": "podinfo", "sourceRef": {"kind": "HelmRepository", "name": "charts"}},
                       status={"artifact": {"revision": "6.5.0"}})
    ]
    fake.objects["HelmRepository"] = [
        fx.flux_object("HelmRepository", "charts", spec={"url": f"https://reader:{fx.CANARY}@charts.example.invalid"}, status={"artifact": {"revision": "sha256:abc"}})
    ]
    fake.objects["Kustomization"] = [_apps()]
    fake.objects["GitRepository"] = [fx.flux_object("GitRepository", "fleet", "flux-system", spec={"url": _SECRET_URL}, status={"artifact": {"revision": "main@sha1:1111"}})]
    fake.objects["OCIRepository"] = []
    fake.objects["Bucket"] = []
    fake.flux_controller = {"*": {"ready": "True"}}
    monkeypatch.setattr(flux_actions, "SOURCE_WAIT_SECONDS", 0)
    monkeypatch.setattr(typed_objects, "get_client", lambda: fake)
    return fake


def _flux(kind, name, namespace="flux-apps"):
    return {"find_workload": {"resolution": {"scope": "flux", "kind": kind, "namespace": namespace, "name": name}}}


_HR = _flux("HelmRelease", "podinfo")
_KS = _flux("Kustomization", "apps", "flux-system")


def _no_canary(*things):
    for thing in things:
        assert fx.CANARY not in json.dumps(thing, default=str), "a planted secret value leaked"


async def _propose(prompt, action, results):
    llm = ScriptedLLM(_change(action=action))
    result = await propose_change.run(_ctx("propose_change", prompt, results=results, llm=llm))
    _no_canary(result, *llm.prompts)
    return result


async def _approved(cluster, prompt, action, results):
    result = await _propose(prompt, action, results)
    assert "pending_action" in result, result
    cluster.patches.clear()
    return fx.a2a_round_trip(result["pending_action"])


async def _applied(pa, attempt=None):
    result = await _apply(pa, attempt=attempt)
    _no_canary(result)
    return result


async def _refused_at_apply(pa, match, attempt=None):
    with pytest.raises(StepRefused, match=match) as caught:
        await _apply(pa, attempt=attempt)
    _no_canary(str(caught.value))


def _real(cluster):
    return [p for p in cluster.patches if not p["dry_run"]]


def _annotations(cluster, kind, name, namespace="flux-apps"):
    return next(o for o in cluster.objects[kind] if o["metadata"]["name"] == name and o["metadata"]["namespace"] == namespace)["metadata"]["annotations"]


# ---------------------------------------------------------------- intent gates


@pytest.mark.parametrize(
    "gate,prompt",
    [
        ("asks_flux_reconcile", "reconcile helmrelease podinfo"),
        ("asks_flux_reconcile", "flux reconcile ks apps --with-source"),
        ("asks_flux_reconcile", "please sync kustomization apps now"),
        ("asks_flux_suspend", "suspend helmrelease podinfo"),
        ("asks_flux_suspend", "stop reconciling kustomization apps"),
        ("asks_flux_resume", "resume kustomization apps"),
        ("asks_flux_resume", "unsuspend hr podinfo"),
    ],
)
def test_a_request_that_asks_passes_its_gate(gate, prompt):
    assert getattr(policy, gate)(prompt)


@pytest.mark.parametrize(
    "gate,prompt",
    [
        ("asks_flux_reconcile", "why did the reconcile of apps fail?"),
        ("asks_flux_reconcile", "kustomization apps is out of sync"),
        ("asks_flux_reconcile", "the reconciliation of podinfo failed"),
        ("asks_flux_reconcile", "suspend hr sync-worker"),
        ("asks_flux_suspend", "don't suspend hr podinfo"),
        ("asks_flux_suspend", "why is podinfo suspended?"),
        ("asks_flux_resume", "the resume of apps failed yesterday"),
    ],
)
def test_a_request_that_does_not_ask_fails_its_gate(gate, prompt):
    assert not getattr(policy, gate)(prompt)


@pytest.mark.parametrize(
    "prompt,flags",
    [
        ("reconcile hr podinfo", {"with_source": False, "force": False, "reset": False}),
        ("reconcile hr podinfo --with-source --force --reset", {"with_source": True, "force": True, "reset": True}),
        ("reconcile hr podinfo with its source, force an upgrade and reset the failure count", {"with_source": True, "force": True, "reset": True}),
        ("force a reconcile of hr podinfo", {"with_source": False, "force": False, "reset": False}),
        ("reconcile hr podinfo but don't force an upgrade", {"with_source": False, "force": False, "reset": False}),
    ],
)
def test_the_reconcile_flags_are_read_from_the_request(prompt, flags):
    assert policy.flux_reconcile_flags(prompt) == flags


def test_every_example_request_passes_its_own_gate():
    for name in ("flux_reconcile", "flux_suspend", "flux_resume"):
        spec = actions.get(name)
        for kind in spec.workload_kinds:
            for example in re.findall(r'"([^"]+)"', spec.not_asked.format(kind=kind, name="podinfo", namespace="flux-apps")):
                assert spec.accepts(example), (name, example)


@pytest.mark.asyncio
async def test_the_models_choice_alone_proposes_nothing(cluster):
    for prompt, action in (("is podinfo suspended?", "flux_suspend"), ("why did podinfo fail to reconcile?", "flux_reconcile")):
        result = await _propose(prompt, action, _HR)
        assert result["refusal"]["asked_for"] == action
    assert not cluster.patches


@pytest.mark.asyncio
async def test_the_extraction_prompt_offers_a_flux_object_its_own_actions(cluster):
    llm = ScriptedLLM(_change(action="none"))
    await propose_change.run(_ctx("propose_change", "reconcile helmrelease podinfo", results=_HR, llm=llm))
    prompt = llm.prompts[0]
    assert "- flux_reconcile:" in prompt and "- flux_suspend:" in prompt and "- flux_resume:" in prompt
    assert "- scale:" not in prompt and "HelmRelease flux-apps/podinfo" in prompt
    _no_canary(prompt)


# ---------------------------------------------------------------- resolution


@pytest.mark.asyncio
async def test_a_flux_request_resolves_to_the_object_it_names_ahead_of_a_workload_of_that_name(cluster):
    llm = ScriptedLLM()
    result = await find_workload.run(_ctx("find_workload", "reconcile helmrelease podinfo in namespace flux-apps", llm=llm))
    assert result["resolution"] == {"scope": "flux", "kind": "HelmRelease", "namespace": "flux-apps", "name": "podinfo"}
    assert llm.prompts == []
    result = await find_workload.run(_ctx("find_workload", "flux suspend ks/apps", llm=ScriptedLLM()))
    assert result["resolution"] == {"scope": "flux", "kind": "Kustomization", "namespace": "flux-system", "name": "apps"}
    result = await find_workload.run(_ctx("find_workload", "resume the fleet git repository", llm=ScriptedLLM()))
    assert result["resolution"]["kind"] == "GitRepository"


@pytest.mark.asyncio
async def test_a_request_without_a_flux_action_resolves_to_the_workload(cluster):
    for prompt in ("why is podinfo crashing?", "restart podinfo", "the helmrelease podinfo failed, why is podinfo crashing?"):
        result = await find_workload.run(_ctx("find_workload", prompt, llm=ScriptedLLM()))
        assert result["resolution"] == {"scope": "deployment", "namespace": "shop", "name": "podinfo"}, prompt


@pytest.mark.asyncio
async def test_a_workload_request_near_flux_words_resolves_to_the_workload(cluster):
    cluster.objects["HelmRelease"].append(fx.flux_object("HelmRelease", "report", "shop"))
    cluster.objects["CronJob"] = [fx.cronjob("report")]
    for prompt, kind, name in (
        ("pause deployment podinfo for 1 hr", "Deployment", "podinfo"),
        ("pause the rollout of deployment podinfo, flux manages it", "Deployment", "podinfo"),
        ("resume cronjob report for the helmrelease", "CronJob", "report"),
    ):
        llm = ScriptedLLM("RESOLUTION_JSON: " + json.dumps({"scope": "workload" if kind != "Deployment" else "deployment", "kind": kind, "namespace": "shop", "name": name}))
        resolution = (await find_workload.run(_ctx("find_workload", prompt, llm=llm)))["resolution"]
        assert resolution and resolution.get("kind", "Deployment") == kind and resolution["name"] == name, (prompt, resolution)


@pytest.mark.asyncio
async def test_a_flux_word_without_the_kind_on_a_name_a_workload_shares_gives_candidates(cluster):
    result = await find_workload.run(_ctx("find_workload", "flux reconcile podinfo", llm=ScriptedLLM()))
    assert result["resolution"] is None
    assert sorted(result["candidates"]) == ["flux-apps/podinfo (HelmRelease)", "shop/podinfo"]


@pytest.mark.asyncio
async def test_several_flux_objects_of_one_name_come_back_as_candidates(cluster):
    cluster.objects["Kustomization"].append(fx.flux_object("Kustomization", "podinfo"))
    result = await find_workload.run(_ctx("find_workload", "flux reconcile podinfo", llm=ScriptedLLM()))
    assert result["resolution"] is None
    assert sorted(result["candidates"]) == ["flux-apps/podinfo (HelmRelease)", "flux-apps/podinfo (Kustomization)", "shop/podinfo"]
    result = await find_workload.run(_ctx("find_workload", "reconcile hr/podinfo", llm=ScriptedLLM()))
    assert result["resolution"]["kind"] == "HelmRelease"
    result = await find_workload.run(_ctx("find_workload", "flux reconcile kustomization podinfo", llm=ScriptedLLM()))
    assert result["resolution"]["kind"] == "Kustomization"


@pytest.mark.asyncio
async def test_a_flux_object_in_another_namespace_than_the_one_named_is_not_resolved(cluster):
    result = await find_workload.run(_ctx("find_workload", "reconcile helmrelease podinfo in namespace staging", llm=ScriptedLLM()))
    assert result["resolution"] is None


@pytest.mark.asyncio
async def test_without_flux_served_or_readable_the_request_resolves_to_the_workload(cluster):
    cluster.extra_resources = []
    result = await find_workload.run(_ctx("find_workload", "reconcile helmrelease podinfo", llm=ScriptedLLM()))
    assert result["resolution"] == {"scope": "deployment", "namespace": "shop", "name": "podinfo"}
    cluster.extra_resources = list(fx.FLUX_API_RESOURCES)
    discovery.forget(cluster)
    cluster.forbidden = {"HelmRelease"}
    assert await fluxtools.list_flux_objects() and all(o["kind"] != "HelmRelease" for o in await fluxtools.list_flux_objects())


@pytest.mark.asyncio
async def test_a_health_check_on_a_flux_resolution_reads_its_namespace(cluster):
    report = (await check_health.run(_ctx("check_health", "how is helmrelease podinfo doing", results=_HR)))["report"]
    assert report["scope"]["type"] == "namespace" and report["scope"]["namespace"] == "flux-apps"


# ---------------------------------------------------------------- reconcile


@pytest.mark.asyncio
async def test_reconcile_is_proposed_with_its_guardrail_metadata_and_dry_run(cluster):
    result = await _propose("reconcile helmrelease podinfo", "flux_reconcile", _HR)
    pa = result["pending_action"]
    assert pa["action"] == "flux_reconcile" and pa["target"] == {"kind": "HelmRelease", "namespace": "flux-apps", "name": "podinfo"}
    assert pa["targets"] == [{"apiVersion": "helm.toolkit.fluxcd.io/v2", "kind": "HelmRelease", "namespace": "flux-apps", "name": "podinfo"}]
    assert pa["verbs"] == ["patch"] and pa["categories"] == ["patch:HelmRelease"] and pa["reversible"] is True
    assert pa["risk_tier"] == "low" and pa["touches_secrets"] is False and pa["touches_agent_itself"] is False
    assert pa["after"] == {"requested_at": pa["requested_at"]} and pa["persistence"]["needed"] is False
    # The request token travels as a timestamp, never redacted on the way.
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z", pa["requested_at"])
    dry = [p for p in cluster.patches if p["dry_run"]]
    assert len(dry) == 1 and dry[0]["body"] == {"metadata": {"annotations": {fluxtools.REQUESTED_AT: pa["requested_at"]}}}
    assert dry[0]["content_type"] == "application/merge-patch+json"
    assert "requested_at" not in json.dumps(_annotations(cluster, "HelmRelease", "podinfo"))


@pytest.mark.asyncio
async def test_reconcile_applies_bound_to_the_uid_and_verifies_ready(cluster):
    pa = await _approved(cluster, "reconcile helmrelease podinfo", "flux_reconcile", _HR)
    result = await _applied(pa)
    assert result["status"] == "succeeded", result
    [patch] = _real(cluster)
    assert patch["body"] == {"metadata": {"uid": "uid-helmrelease-podinfo", "annotations": {fluxtools.REQUESTED_AT: pa["requested_at"]}}}
    assert result["verification"]["last_handled_reconcile_at"] == pa["requested_at"]
    # The token reads back unchanged through the sanitized read.
    assert (await fluxtools.get_flux_object("HelmRelease", "flux-apps", "podinfo"))["requested_at"] == pa["requested_at"]


@pytest.mark.asyncio
async def test_force_and_reset_write_the_same_token_and_force_is_high(cluster):
    pa = await _approved(cluster, "reconcile hr podinfo --force --reset", "flux_reconcile", _HR)
    assert pa["risk_tier"] == "high" and pa["reversible"] is False and "--force" in pa["action_name"]
    assert any("--force" in r["message"] for r in pa["risks"]) and any("--reset" in r["message"] for r in pa["risks"])
    await _applied(pa)
    annotations = _real(cluster)[0]["body"]["metadata"]["annotations"]
    assert annotations == {fluxtools.REQUESTED_AT: pa["requested_at"], fluxtools.FORCE_AT: pa["requested_at"], fluxtools.RESET_AT: pa["requested_at"]}


@pytest.mark.parametrize(
    "prompt,results,setup,reason",
    [
        ("reconcile kustomization apps --force", _KS, None, "applies to a HelmRelease only"),
        ("reconcile kustomization apps --reset", _KS, None, "--reset applies to a HelmRelease only"),
        ("reconcile hr podinfo --with-source", _HR, lambda c: _obj(c, "HelmRelease", "podinfo")["spec"].pop("chart"), "names no source"),
        ("reconcile gitrepository fleet --with-source", _flux("GitRepository", "fleet", "flux-system"), None, "is a source itself"),
        ("reconcile helmrelease podinfo", _HR, lambda c: _obj(c, "HelmRelease", "podinfo")["spec"].update(suspend=True), "is suspended"),
        ("reconcile helmrepository charts", _flux("HelmRepository", "charts"), lambda c: _obj(c, "HelmRepository", "charts")["spec"].update(type="oci"), "of type oci"),
        ("reconcile hr podinfo --with-source", _HR, lambda c: c.objects["HelmChart"].clear(), "does not exist"),
        ("reconcile hr podinfo --with-source", _HR, lambda c: _obj(c, "HelmRepository", "charts")["spec"].update(suspend=True), "is suspended"),
        ("reconcile hr podinfo --with-source", _HR, lambda c: _obj(c, "HelmRelease", "podinfo")["spec"].update(chartRef={"kind": "ExternalArtifact", "name": "x"}), "does not reconcile"),
    ],
)
@pytest.mark.asyncio
async def test_reconcile_refuses_what_cannot_take_effect(cluster, prompt, results, setup, reason):
    if setup:
        setup(cluster)
    result = await _propose(prompt, "flux_reconcile", results)
    assert reason in result["refusal"]["reason"], result
    assert not cluster.patches


@pytest.mark.asyncio
async def test_reconcile_with_a_pending_revision_and_prune_is_high(cluster):
    _obj(cluster, "GitRepository", "fleet")["status"]["artifact"]["revision"] = "main@sha1:2222"
    pa = (await _propose("reconcile kustomization apps", "flux_reconcile", _KS))["pending_action"]
    assert pa["risk_tier"] == "high" and pa["reversible"] is False
    messages = " ".join(r["message"] for r in pa["risks"])
    assert "main@sha1:2222" in messages and "main@sha1:1111" in messages and "prune" in messages
    assert pa["targets"][0]["apiVersion"] == "kustomize.toolkit.fluxcd.io/v1"


@pytest.mark.asyncio
async def test_reconcile_with_source_runs_the_chain_in_the_clis_order(cluster):
    pa = await _approved(cluster, "reconcile helmrelease podinfo --with-source", "flux_reconcile", _HR)
    assert [t["kind"] for t in pa["targets"]] == ["HelmRepository", "HelmChart", "HelmRelease"]
    assert pa["risk_tier"] == "medium" and any("unseen at approval" in r["message"] for r in pa["risks"])
    assert pa["categories"] == ["patch:HelmChart", "patch:HelmRelease", "patch:HelmRepository"]
    result = await _applied(pa)
    assert result["status"] == "succeeded", result
    assert [(p["kind"], p["name"]) for p in _real(cluster)] == [("HelmRepository", "charts"), ("HelmChart", "flux-apps-podinfo"), ("HelmRelease", "podinfo")]
    assert all(p["body"]["metadata"]["annotations"] == {fluxtools.REQUESTED_AT: pa["requested_at"]} for p in _real(cluster))
    assert all(p["body"]["metadata"]["uid"].startswith("uid-") for p in _real(cluster))


@pytest.mark.asyncio
async def test_a_source_that_fails_stops_the_chain_and_the_result_is_partial(cluster):
    cluster.flux_controller[("HelmChart", "flux-apps-podinfo")] = {"ready": "False", "message": f"chart pull failed: https://bot:{fx.CANARY}@charts.example.invalid"}
    pa = await _approved(cluster, "reconcile helmrelease podinfo --with-source", "flux_reconcile", _HR)
    result = await _applied(pa)
    assert result["status"] == "partially_applied" and result["verification"]["stopped_at"] == "HelmChart flux-apps/flux-apps-podinfo"
    assert ("HelmRelease", "podinfo") not in [(p["kind"], p["name"]) for p in _real(cluster)]
    assert "UNTRUSTED CLUSTER MESSAGE" in result["verification"]["detail"]


@pytest.mark.asyncio
async def test_a_source_no_controller_handles_stops_the_chain_within_its_bound(cluster):
    cluster.flux_controller[("HelmRepository", "charts")] = None
    pa = await _approved(cluster, "reconcile helmrelease podinfo --with-source", "flux_reconcile", _HR)
    result = await _applied(pa)
    assert result["status"] == "partially_applied" and "not handled" in result["verification"]["detail"]
    assert [(p["kind"], p["name"]) for p in _real(cluster)] == [("HelmRepository", "charts")]


@pytest.mark.asyncio
async def test_a_failed_reconcile_is_reported_with_the_fenced_message_and_no_secret(cluster):
    cluster.flux_controller = {"*": {"ready": "False", "message": f"install failed: token={fx.CANARY}"}}
    pa = await _approved(cluster, "reconcile helmrelease podinfo", "flux_reconcile", _HR)
    result = await _applied(pa)
    assert result["status"] == "reconcile_failed" and "UNTRUSTED CLUSTER MESSAGE" in result["verification"]["detail"]


@pytest.mark.parametrize(
    "change,match",
    [
        (lambda o: o["metadata"].update(uid="uid-other"), "deleted and created again"),
        (lambda o: o["metadata"].update(generation=7), "spec changed since the proposal"),
        (lambda o: o["spec"].update(suspend=True), "suspended now"),
    ],
)
@pytest.mark.asyncio
async def test_reconcile_after_the_object_moved_is_refused(cluster, change, match):
    pa = await _approved(cluster, "reconcile helmrelease podinfo", "flux_reconcile", _HR)
    change(_obj(cluster, "HelmRelease", "podinfo"))
    await _refused_at_apply(pa, match)
    assert not _real(cluster)


@pytest.mark.asyncio
async def test_reconcile_after_its_source_moved_on_is_refused(cluster):
    pa = await _approved(cluster, "reconcile kustomization apps", "flux_reconcile", _KS)
    _obj(cluster, "GitRepository", "fleet")["status"]["artifact"]["revision"] = "main@sha1:3333"
    await _refused_at_apply(pa, "source's revision changed")


@pytest.mark.asyncio
async def test_a_reconcile_write_that_failed_without_landing_fails_the_step_for_a_retry(cluster):
    pa = await _approved(cluster, "reconcile helmrelease podinfo", "flux_reconcile", _HR)
    cluster.fail_on[("patch", "HelmRelease", "podinfo")] = fx.api_error(500, f"etcd timeout, token={fx.CANARY}")
    with pytest.raises(RuntimeError) as caught:
        await _apply(pa)
    assert not isinstance(caught.value, StepRefused)
    _no_canary(str(caught.value))
    result = await _applied(pa, attempt=2)
    assert result["status"] == "succeeded"


@pytest.mark.asyncio
async def test_a_uid_bound_patch_of_an_object_made_again_meanwhile_is_rejected_by_the_api(cluster, monkeypatch):
    pa = await _approved(cluster, "reconcile helmrelease podinfo", "flux_reconcile", _HR)
    spec = actions.get("flux_reconcile")
    real_load = spec.load_apply_state

    async def remade_after_check(ctx, target, proposal):
        state = await real_load(ctx, target, proposal)
        _obj(cluster, "HelmRelease", "podinfo")["metadata"]["uid"] = "uid-remade"
        return state

    monkeypatch.setattr(spec, "load_apply_state", remade_after_check)
    with pytest.raises(Exception, match="field is immutable|uid"):
        await _apply(pa)
    assert fluxtools.REQUESTED_AT not in _obj(cluster, "HelmRelease", "podinfo")["metadata"]["annotations"]


# ---------------------------------------------------------------- suspend


@pytest.mark.asyncio
async def test_suspend_is_medium_applies_and_holds(cluster):
    pa = await _approved(cluster, "suspend helmrelease podinfo", "flux_suspend", _HR)
    assert pa["risk_tier"] == "medium" and pa["categories"] == ["patch:HelmRelease"] and pa["reversible"] is True
    assert any("It manages 3 object(s)." == n for n in pa["notes"])
    assert pa["persistence"]["changes"] == [{"object": "HelmRelease flux-apps/podinfo", "field": "spec.suspend", "from": False, "to": True}]
    result = await _applied(pa)
    assert result["status"] == "succeeded"
    [patch] = _real(cluster)
    assert patch["body"] == {"metadata": {"uid": "uid-helmrelease-podinfo"}, "spec": {"suspend": True}}


@pytest.mark.asyncio
async def test_suspending_one_that_manages_many_objects_is_high(cluster):
    _obj(cluster, "Kustomization", "apps")["status"]["inventory"] = _inventory(flux_actions.MANY_OBJECTS + 5)
    pa = (await _propose("suspend kustomization apps", "flux_suspend", _KS))["pending_action"]
    assert pa["risk_tier"] == "high" and any(f"manages {flux_actions.MANY_OBJECTS + 5} objects" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_suspending_one_that_manages_the_agent_is_high_not_critical(cluster, monkeypatch):
    monkeypatch.setenv("K8S_AGENT_SELF_NAMESPACE", "shop")
    monkeypatch.setenv("K8S_AGENT_SELF_NAMES", "obj1")
    pa = (await _propose("suspend kustomization apps", "flux_suspend", _KS))["pending_action"]
    assert pa["risk_tier"] == "high" and pa["touches_agent_itself"] is False
    assert any("manages the agent itself" in r["message"] and "Deployment shop/obj1" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_reconciling_or_resuming_one_that_manages_the_agent_says_so(cluster, monkeypatch):
    monkeypatch.setenv("K8S_AGENT_SELF_NAMESPACE", "shop")
    monkeypatch.setenv("K8S_AGENT_SELF_NAMES", "obj1")
    _obj(cluster, "Kustomization", "apps")["spec"]["prune"] = False
    plain = (await _propose("reconcile kustomization apps", "flux_reconcile", _KS))["pending_action"]
    assert plain["risk_tier"] == "medium" and any(r["level"] == "medium" and "manages the agent itself" in r["message"] for r in plain["risks"])
    _obj(cluster, "GitRepository", "fleet")["status"]["artifact"]["revision"] = "main@sha1:2222"
    pending = (await _propose("reconcile kustomization apps", "flux_reconcile", _KS))["pending_action"]
    assert pending["risk_tier"] == "high" and pending["touches_agent_itself"] is False
    assert any(r["level"] == "high" and "manages the agent itself" in r["message"] and "Deployment shop/obj1" in r["message"] for r in pending["risks"])
    _obj(cluster, "Kustomization", "apps")["spec"]["suspend"] = True
    resumed = (await _propose("resume kustomization apps", "flux_resume", _KS))["pending_action"]
    assert resumed["risk_tier"] == "high" and any(r["level"] == "high" and "manages the agent itself" in r["message"] for r in resumed["risks"])
    monkeypatch.setenv("K8S_AGENT_SELF_NAMES", "someone-else")
    elsewhere = (await _propose("resume kustomization apps", "flux_resume", _KS))["pending_action"]
    assert not any("manages the agent itself" in r["message"] for r in elsewhere["risks"])


@pytest.mark.asyncio
async def test_suspending_a_helmrelease_without_an_inventory_in_the_agents_namespace_is_high(cluster, monkeypatch):
    monkeypatch.setenv("K8S_AGENT_SELF_NAMESPACE", "flux-apps")
    monkeypatch.setenv("K8S_AGENT_SELF_NAMES", "ari-k8s-agent")
    del _obj(cluster, "HelmRelease", "podinfo")["status"]["inventory"]
    pa = (await _propose("suspend helmrelease podinfo", "flux_suspend", _HR))["pending_action"]
    assert pa["risk_tier"] == "high" and "How many objects it manages cannot be read: its status has no inventory." in pa["notes"]


@pytest.mark.asyncio
async def test_suspend_of_a_suspended_object_is_refused(cluster):
    _obj(cluster, "HelmRelease", "podinfo")["spec"]["suspend"] = True
    assert "already suspended" in (await _propose("suspend helmrelease podinfo", "flux_suspend", _HR))["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_suspend_someone_else_made_is_refused_and_a_retry_after_a_lost_worker_verifies(cluster):
    pa = await _approved(cluster, "suspend helmrelease podinfo", "flux_suspend", _HR)
    _obj(cluster, "HelmRelease", "podinfo")["spec"]["suspend"] = True
    await _refused_at_apply(pa, "done by someone else", attempt=1)
    result = await _applied(pa, attempt=2)
    assert result["applied"]["already_at_target"] is True and result["status"] == "succeeded"


@pytest.mark.asyncio
async def test_a_suspend_write_that_fails_is_not_retried(cluster):
    pa = await _approved(cluster, "suspend helmrelease podinfo", "flux_suspend", _HR)
    cluster.fail_on[("patch", "HelmRelease", "podinfo")] = fx.api_error(500, "etcd timeout")
    await _refused_at_apply(pa, "not retried")


# ---------------------------------------------------------------- resume


@pytest.mark.asyncio
async def test_resume_shows_what_is_pending_and_requests_a_reconcile(cluster):
    _obj(cluster, "Kustomization", "apps")["spec"]["suspend"] = True
    _obj(cluster, "GitRepository", "fleet")["status"]["artifact"]["revision"] = "main@sha1:2222"
    pa = await _approved(cluster, "resume kustomization apps", "flux_resume", _KS)
    assert pa["risk_tier"] == "high" and any("main@sha1:2222" in r["message"] and r["level"] == "medium" for r in pa["risks"])
    result = await _applied(pa)
    assert result["status"] == "succeeded", result
    [patch] = _real(cluster)
    assert patch["body"] == {"metadata": {"uid": "uid-kustomization-apps", "annotations": {fluxtools.REQUESTED_AT: pa["requested_at"]}}, "spec": {"suspend": False}}


@pytest.mark.asyncio
async def test_resume_without_anything_pending_is_medium(cluster):
    _obj(cluster, "HelmRelease", "podinfo")["spec"]["suspend"] = True
    pa = (await _propose("resume helmrelease podinfo", "flux_resume", _HR))["pending_action"]
    assert pa["risk_tier"] == "medium" and "cannot be read from its status" in pa["risks"][0]["message"]


@pytest.mark.asyncio
async def test_resume_of_an_object_that_is_not_suspended_is_refused(cluster):
    assert "not suspended" in (await _propose("resume helmrelease podinfo", "flux_resume", _HR))["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_resume_someone_else_made_is_refused_and_a_retry_of_our_own_verifies(cluster):
    _obj(cluster, "HelmRelease", "podinfo")["spec"]["suspend"] = True
    pa = await _approved(cluster, "resume helmrelease podinfo", "flux_resume", _HR)
    _obj(cluster, "HelmRelease", "podinfo")["spec"]["suspend"] = False
    await _refused_at_apply(pa, "not suspended now", attempt=2)
    # This agent's own write landed and the worker was lost: the token proves it.
    _obj(cluster, "HelmRelease", "podinfo")["metadata"]["annotations"][fluxtools.REQUESTED_AT] = pa["requested_at"]
    _obj(cluster, "HelmRelease", "podinfo")["status"]["lastHandledReconcileAt"] = pa["requested_at"]
    result = await _applied(pa, attempt=2)
    assert result["applied"]["already_at_target"] is True and result["status"] == "succeeded"


# ---------------------------------------------------------------- verification


async def _wait(token, suspend=None, uid="uid-helmrelease-podinfo"):
    return await fluxtools.wait_flux("HelmRelease", "flux-apps", "podinfo", uid, token, suspend, 0, poll_seconds=0)


def _status(cluster, **fields):
    _obj(cluster, "HelmRelease", "podinfo")["status"].update(fields)


@pytest.mark.asyncio
async def test_verification_reads_how_the_request_ended(cluster):
    hr = _obj(cluster, "HelmRelease", "podinfo")
    hr["metadata"]["annotations"][fluxtools.REQUESTED_AT] = "t1"
    assert (await _wait("t1"))["status"] == "not_handled"
    _status(cluster, lastHandledReconcileAt="t1", conditions=[fx.flux_condition("Ready", "Unknown", "reconciliation in progress")])
    assert (await _wait("t1"))["status"] == "in_progress"
    _status(cluster, conditions=[fx.flux_condition("Ready", "True", "ok", observed_generation=1)])
    hr["metadata"]["generation"] = 2
    assert (await _wait("t1"))["status"] == "in_progress"
    hr["metadata"]["generation"] = 1
    assert (await _wait("t1"))["status"] == "succeeded"
    _status(cluster, conditions=[fx.flux_condition("Ready", "False", "x"), fx.flux_condition("Stalled", "True", "invalid chart")])
    stalled = await _wait("t1")
    assert stalled["status"] == "reconcile_failed" and "invalid chart" in stalled["detail"]
    _status(cluster, conditions=[])
    assert (await _wait("t1"))["status"] == "no_ready_condition"


@pytest.mark.asyncio
async def test_verification_reports_a_later_request_a_suspend_a_replacement_and_a_revert(cluster):
    hr = _obj(cluster, "HelmRelease", "podinfo")
    hr["metadata"]["annotations"][fluxtools.REQUESTED_AT] = "t2"
    _status(cluster, lastHandledReconcileAt="t2")
    later = await _wait("t1")
    assert later["status"] == "succeeded" and "later reconcile request" in later["note"]
    hr["spec"]["suspend"] = True
    assert (await _wait("t2"))["status"] == "suspended"
    assert (await _wait(None, suspend=False))["status"] == "reverted"
    assert (await _wait(None, suspend=True))["status"] == "succeeded"
    assert (await _wait("t2", uid="uid-gone"))["status"] == "object_missing"
    cluster.objects["HelmRelease"].clear()
    assert (await _wait("t2"))["status"] == "object_missing"


@pytest.mark.asyncio
async def test_a_kind_served_only_at_an_older_version_is_used_at_that_version(cluster):
    cluster.extra_resources = [r for r in fx.FLUX_API_RESOURCES if r["kind"] != "HelmRelease"] + [
        fx.api_resource("helm.toolkit.fluxcd.io", "v2beta2", "helmreleases", "HelmRelease", subresources=("status",), short_names=("hr",))
    ]
    pa = await _approved(cluster, "suspend helmrelease podinfo", "flux_suspend", _HR)
    assert pa["targets"][0]["apiVersion"] == "helm.toolkit.fluxcd.io/v2beta2" and pa["api_version"] == "helm.toolkit.fluxcd.io/v2beta2"
    assert (await _applied(pa))["status"] == "succeeded"


@pytest.mark.parametrize(
    "prompt,action,results,categories",
    [
        ("reconcile kustomization apps --with-source", "flux_reconcile", _KS, ["patch:GitRepository", "patch:Kustomization"]),
        ("suspend gitrepository fleet", "flux_suspend", _flux("GitRepository", "fleet", "flux-system"), ["patch:GitRepository"]),
    ],
)
@pytest.mark.asyncio
async def test_every_flux_proposal_names_the_categories_of_its_writes(cluster, prompt, action, results, categories):
    pa = (await _propose(prompt, action, results))["pending_action"]
    assert pa["categories"] == categories


# ---------------------------------------------------------------- more approval re-checks, write errors, dry runs


@pytest.mark.asyncio
async def test_a_chain_source_or_the_object_gone_at_approval_is_refused(cluster):
    pa = await _approved(cluster, "reconcile helmrelease podinfo --with-source", "flux_reconcile", _HR)
    cluster.objects["HelmChart"].clear()
    await _refused_at_apply(pa, "its source HelmChart flux-apps/flux-apps-podinfo is gone")
    pa = await _approved(cluster, "reconcile kustomization apps", "flux_reconcile", _KS)
    cluster.objects["Kustomization"].clear()
    await _refused_at_apply(pa, "no longer exists")
    assert not _real(cluster)


@pytest.mark.asyncio
async def test_a_resume_after_the_spec_or_the_source_moved_is_refused(cluster):
    _obj(cluster, "HelmRelease", "podinfo")["spec"]["suspend"] = True
    pa = await _approved(cluster, "resume helmrelease podinfo", "flux_resume", _HR)
    _obj(cluster, "HelmRelease", "podinfo")["metadata"]["generation"] = 4
    await _refused_at_apply(pa, "spec changed since the proposal")
    _obj(cluster, "Kustomization", "apps")["spec"]["suspend"] = True
    pa = await _approved(cluster, "resume kustomization apps", "flux_resume", _KS)
    _obj(cluster, "GitRepository", "fleet")["status"]["artifact"]["revision"] = "main@sha1:4444"
    await _refused_at_apply(pa, "source's revision changed")
    assert not _real(cluster)


@pytest.mark.asyncio
async def test_a_dry_run_the_api_forbids_is_refused(cluster):
    cluster.fail_on[("patch", "HelmRelease", "podinfo")] = fx.api_error(403, "helmreleases is forbidden", "Forbidden")
    result = await _propose("reconcile helmrelease podinfo", "flux_reconcile", _HR)
    assert "not allowed" in result["refusal"]["reason"] and "HTTP 403" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_kind_whose_server_may_not_honour_a_dry_run_is_not_sent_one(cluster):
    cluster.no_dry_run_groups = {"helm.toolkit.fluxcd.io"}
    pa = (await _propose("reconcile helmrelease podinfo", "flux_reconcile", _HR))["pending_action"]
    assert "dry_run_skipped" in pa["dry_run"] and "dryRun" in pa["dry_run"]["dry_run_skipped"]
    assert not cluster.patches


@pytest.mark.asyncio
async def test_a_chain_write_that_fails_fails_the_step_for_a_retry_that_finishes_it(cluster):
    pa = await _approved(cluster, "reconcile helmrelease podinfo --with-source", "flux_reconcile", _HR)
    cluster.fail_on[("patch", "HelmChart", "flux-apps-podinfo")] = fx.api_error(500, "etcd timeout")
    with pytest.raises(RuntimeError) as caught:
        await _apply(pa)
    assert not isinstance(caught.value, StepRefused)
    assert [(p["kind"], p["name"]) for p in _real(cluster)] == [("HelmRepository", "charts"), ("HelmChart", "flux-apps-podinfo")]
    result = await _applied(pa, attempt=2)
    assert result["status"] == "succeeded", result


@pytest.mark.asyncio
async def test_a_retry_after_a_partial_chain_is_not_refused_for_the_revision_its_own_request_fetched(cluster):
    cluster.flux_controller[("HelmChart", "flux-apps-podinfo")] = {"ready": "False", "message": "chart pull failed"}
    pa = await _approved(cluster, "reconcile helmrelease podinfo --with-source", "flux_reconcile", _HR)
    assert (await _applied(pa))["status"] == "partially_applied"
    # The chart's controller later fetched a new version for this very request.
    chart = _obj(cluster, "HelmChart", "flux-apps-podinfo")
    chart["status"]["artifact"]["revision"] = "6.6.0"
    cluster.flux_controller[("HelmChart", "flux-apps-podinfo")] = {"ready": "True"}
    chart["status"]["lastHandledReconcileAt"] = "earlier"
    result = await _applied(pa, attempt=2)
    assert result["status"] == "succeeded", result



@pytest.mark.asyncio
async def test_a_flux_listing_past_its_cap_is_not_taken_for_all_of_them(cluster, monkeypatch):
    # Two HelmReleases (podinfo and another) with a cap of one: the second is not silently left out.
    hrs = [o for o in cluster.objects.get("HelmRelease", [])]
    cluster.objects["HelmRelease"] = hrs + [{**hrs[0], "metadata": {**hrs[0]["metadata"], "name": "other", "uid": "uid-hr-other"}}]
    monkeypatch.setattr(fluxtools, "MAX_LISTED", 1)
    with pytest.raises(RuntimeError, match="more than 1 HelmRelease"):
        await fluxtools.list_flux_objects()


# ---------------------------------------------------------------- plain wording


@pytest.mark.parametrize("gate,prompt", [
    ("asks_flux_reconcile", "Trigger a reconciliation of helmrelease podinfo"),
    ("asks_flux_reconcile", "Force reconciliation of helmrelease podinfo"),
    ("asks_flux_reconcile", "Please request an immediate reconciliation of kustomization apps"),
    ("asks_flux_reconcile", "Force a Helm upgrade of helmrelease podinfo"),
    ("asks_flux_suspend", "Disable reconciliation of helmrelease podinfo"),
    ("asks_flux_suspend", "Stop Flux from reconciling the kustomization apps in namespace flux-system"),
    ("asks_flux_resume", "Re-enable reconciliation of helmrelease podinfo"),
    ("asks_flux_resume", "Turn reconciliation of podinfo back on"),
    ("asks_flux_resume", "Enable kustomization apps again"),
    ("asks_flux_resume", "Let Flux reconcile helmrelease podinfo again"),
    ("asks_flux_resume", "Restart reconciliation of kustomization apps"),
    ("asks_flux_resume", "Start reconciling helmrelease podinfo again"),
])
def test_plain_words_that_ask_pass_their_gate(gate, prompt):
    assert getattr(policy, gate)(prompt)


@pytest.mark.parametrize("gate,prompt", [
    ("asks_flux_reconcile", "Do not trigger a reconciliation of helmrelease podinfo"),
    ("asks_flux_reconcile", "Why did it trigger a reconciliation?"),
    ("asks_flux_reconcile", "Disable reconciliation of helmrelease podinfo"),
    ("asks_flux_reconcile", "the last reconciliation of podinfo failed"),
    ("asks_flux_suspend", "Re-enable reconciliation of helmrelease podinfo"),
    ("asks_flux_suspend", "Don't disable reconciliation of helmrelease podinfo"),
    ("asks_flux_resume", "Never enable reconciliation of helmrelease podinfo"),
    ("asks_flux_resume", "Disable reconciliation of helmrelease podinfo"),
    ("asks_flux_resume", "Trigger a reconciliation of helmrelease podinfo"),
    ("asks_flux_resume", "Restart the reconciliation controller"),
    ("asks_flux_resume", "Don't enable kustomization apps again"),
    ("asks_flux_resume", "Turn off reconciliation of kustomization apps"),
])
def test_plain_words_that_do_not_ask_fail_their_gate(gate, prompt):
    assert not getattr(policy, gate)(prompt)


# ---------------------------------------------------------------- a source is rated by what uses it


_GIT = _flux("GitRepository", "fleet", "flux-system")


@pytest.mark.asyncio
async def test_reconciling_a_source_is_rated_by_the_kustomization_that_prunes(cluster):
    pa = (await _propose("Reconcile gitrepository fleet", "flux_reconcile", _GIT))["pending_action"]
    assert pa["risk_tier"] == "high" and pa["reversible"] is False
    text = " ".join(r["message"] for r in pa["risks"])
    assert "applied at once by what uses it" in text and "Kustomization flux-system/apps" in text and "spec.prune is on" in text
    cluster.objects["Kustomization"][0]["spec"]["prune"] = False
    pa = (await _propose("Reconcile gitrepository fleet", "flux_reconcile", _GIT))["pending_action"]
    assert pa["risk_tier"] == "medium" and pa["reversible"] is True
    # What is suspended, or uses another source, applies nothing.
    cluster.objects["Kustomization"][0]["spec"]["suspend"] = True
    other = _apps()
    other["metadata"]["name"] = "other"
    other["spec"]["sourceRef"]["name"] = "another"
    cluster.objects["Kustomization"].append(other)
    pa = (await _propose("Reconcile gitrepository fleet", "flux_reconcile", _GIT))["pending_action"]
    assert pa["risk_tier"] == "low" and pa["risks"] == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind, name", [("HelmRepository", "charts"), ("HelmChart", "flux-apps-podinfo")])
async def test_reconciling_a_helm_source_names_the_release_behind_its_chart(cluster, kind, name):
    pa = (await _propose(f"Reconcile {kind.lower()} {name} in namespace flux-apps", "flux_reconcile", _flux(kind, name)))["pending_action"]
    assert pa["risk_tier"] == "medium" and any("HelmRelease flux-apps/podinfo" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_a_source_whose_users_cannot_be_read_is_not_rated_low(cluster):
    cluster.forbidden = {*getattr(cluster, "forbidden", ()), "Kustomization"}
    pa = (await _propose("Reconcile gitrepository fleet", "flux_reconcile", _GIT))["pending_action"]
    assert pa["risk_tier"] == "medium" and "could not be read in full" in pa["risks"][0]["message"]


@pytest.mark.asyncio
async def test_a_source_the_agents_own_kustomization_uses_is_high(cluster, monkeypatch):
    monkeypatch.setenv("K8S_AGENT_NAMESPACE", "shop")
    ks = cluster.objects["Kustomization"][0]
    ks["spec"]["prune"] = False
    monkeypatch.setattr(flux_actions.operations, "self_identity", lambda: {"namespace": "shop", "names": ["obj1"]})
    pa = (await _propose("Reconcile gitrepository fleet", "flux_reconcile", _GIT))["pending_action"]
    assert pa["risk_tier"] == "high" and any("Kustomization flux-system/apps manages the agent itself" in r["message"] for r in pa["risks"])


@pytest.mark.asyncio
async def test_resuming_a_source_is_rated_by_what_uses_it(cluster):
    cluster.objects["GitRepository"][0]["spec"]["suspend"] = True
    pa = (await _propose("Resume gitrepository fleet", "flux_resume", _GIT))["pending_action"]
    assert pa["risk_tier"] == "high" and pa["reversible"] is False and any("spec.prune is on" in r["message"] for r in pa["risks"])


# ---------------------------------------------------------------- a chart from an OCIRepository


_DIGEST = "0123456789abcdef" * 4


@pytest.mark.parametrize("artifact, revisions, same", [
    (f"6.5.0@sha256:{_DIGEST}", {"applied": "6.5.0+0123456789ab"}, True),
    (f"latest@sha256:{_DIGEST}", {"applied": "6.5.0+build.0123456789ab"}, True),
    (f"6.5.0@sha256:{_DIGEST}", {"applied": "6.5.0", "applied_digest": f"sha256:{_DIGEST}"}, True),
    (f"6.5.0@sha256:{_DIGEST}", {"applied": "6.5.0+ba9876543210"}, False),
    (f"6.5.0@sha256:{_DIGEST}", {"applied": "6.5.0+0123"}, False),
    (f"6.5.0@sha256:{_DIGEST}", {"applied": "6.5.0"}, False),
    (f"6.5.0@sha256:{_DIGEST}", {"applied": None}, False),
    ("6.5.1", {"applied": "6.5.0"}, False),
    ("6.5.0", {"applied": "6.5.0"}, True),
])
def test_the_applied_revision_of_an_oci_chart(artifact, revisions, same):
    assert flux_actions._same_revision(artifact, revisions) is same


@pytest.mark.asyncio
@pytest.mark.parametrize("digest, pending", [(_DIGEST, False), ("f" * 64, True)])
async def test_an_up_to_date_oci_release_has_nothing_pending(cluster, digest, pending):
    cluster.objects["OCIRepository"] = [fx.flux_object("OCIRepository", "podinfo", spec={"url": "oci://charts.example.invalid/podinfo"}, status={"artifact": {"revision": f"6.5.0@sha256:{digest}"}})]
    release = cluster.objects["HelmRelease"][0]
    del release["spec"]["chart"]
    release["spec"]["chartRef"] = {"kind": "OCIRepository", "name": "podinfo"}
    release["status"]["history"] = [{"chartVersion": "6.5.0+0123456789ab", "ociDigest": f"sha256:{_DIGEST}"}]
    pa = (await _propose("reconcile helmrelease podinfo", "flux_reconcile", _HR))["pending_action"]
    assert (pa["risk_tier"] == "medium") is pending and any("pending now" in r["message"] for r in pa["risks"]) is pending
