"""How a change to a workload is read from the request's own words, and what its proposal says: amounts stated as a change
from the value now, the wording gates, requests for more than one change, and the effects a rollout really has.
"""

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

pytest.importorskip("kubernetes")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import k8s_fixtures as fx  # noqa: E402
from test_k8s_capabilities import ScriptedLLM, _change, _ctx, _resolved  # noqa: E402
from test_k8s_change_actions import _apply, _approved, _obj, _propose, _workload, build_cluster  # noqa: E402

from k8s_agent import actions  # noqa: E402
from k8s_agent.actions import planned  # noqa: E402
from k8s_agent.actions.set_resources import surge_pods  # noqa: E402
from k8s_agent.capabilities import propose_change  # noqa: E402
from k8s_agent.tools import amounts, capacity, kube_read, policy, quantities, rollout, sealing, views  # noqa: E402

GI = 2**30
_STS, _DS, _CRON = _workload("StatefulSet", "db"), _workload("DaemonSet", "agent"), _workload("CronJob", "report")
_NODE = {"find_workload": {"resolution": {"scope": "node", "kind": "Node", "namespace": None, "name": "node-a"}}}


@pytest.fixture
def cluster(monkeypatch):
    fake = build_cluster(monkeypatch)
    monkeypatch.setattr(kube_read, "get_client", lambda: fake)
    monkeypatch.setenv(sealing.KEY_ENV, "test-sealing-key-0123456789-abcdefghij")  # gitleaks:allow
    return fake


def _operations(*ops):
    return "OPERATIONS_JSON: " + json.dumps({"operations": list(ops)})


def _limits(**values):
    return _change(action="set_resources", resources={"limits": {r: {"value": v, "quote": q} for r, (v, q) in values.items()}})


def _messages(pa):
    return " ".join(r["message"] for r in pa["risks"])


# ---------------------------------------------------------------- amounts


@pytest.mark.parametrize(
    "prompt,quote,value,current,total",
    [
        ("Add 2 replicas to checkout", "Add 2 replicas", 2, 3, 5),
        ("Add 2 replicas to checkout", "2 replicas", 5, 3, 5),  # the model answered with the total
        ("Add 2 replicas to checkout", "Add 2 replicas", None, 3, 5),
        ("Scale checkout up by 2 replicas", "by 2 replicas", 2, 3, 5),
        ("scale down checkout by 1", "by 1", 1, 3, 2),
        ("run 2 more pods of checkout", "2 more pods", 2, 3, 5),
        ("run 2 fewer pods of checkout", "2 fewer pods", 2, 3, 1),
        ("add another replica to checkout", "another replica", 4, 3, 4),
        ("remove 2 replicas from checkout", "remove 2 replicas", 2, 3, 1),
        ("double the replicas of checkout", "double the replicas", 6, 3, 6),
        ("double the replicas of checkout", "the replicas of checkout", None, 3, 6),
        ("halve the replicas of checkout", "halve the replicas", 2, 4, 2),
        ("reduce the replicas by 50%", "by 50%", 2, 4, 2),
        ("increase the replicas by 2 to 5", "by 2 to 5", 5, 3, 5),
        ("checkout has 2 replicas; add 2 replicas", "2 replicas", 2, 2, 4),
        # Absolute values stay what they say, whatever the count is now.
        ("scale checkout from 2 to 4", "from 2 to 4", 4, 2, 4),
        ("scale checkout to 4", "to 4", 4, 2, 4),
        ("scale checkout down to zero", "down to zero", 0, 3, 0),
        ("scale checkout to five replicas", "five replicas", 5, 3, 5),
        ("replicas: 4", "replicas: 4", 4, 3, 4),
        ("double-check checkout and scale it to 5", "double-check checkout and scale it to 5", 5, 3, 5),
    ],
)
def test_a_count_is_worked_out_from_the_requests_words(prompt, quote, value, current, total):
    asked, problem = amounts.asked(prompt, quote, value, current, None, "the replica count")
    assert problem is None and asked.units == total
    assert asked.relative == (asked.computed is not None)


@pytest.mark.parametrize(
    "prompt,quote,value,current",
    [
        ("scale checkout by 2", "by 2", 2, 3),  # up or down?
        ("scale checkout up 2 replicas", "2 replicas", 2, 3),  # by or to?
        ("reduce the replicas to 50%", "to 50%", 2, 4),  # of what?
        ("halve the replicas of checkout", "halve", None, 3),  # 1.5 pods
        ("remove 5 replicas", "remove 5 replicas", 5, 3),
        ("increase the replicas by 2 to 9", "by 2 to 9", 9, 3),  # the two do not agree
        ("add 2 replicas", "add 2 replicas", 2, None),
        ("it restarted 3 times, scale it", "3 times", 3, 1),
        ("scale checkout to 4", "to 4", 5, 3),  # not the value written
        ("scale checkout to 4", "to 5", 5, 3),  # not in the request
        ("scale checkout from 5", "from 5", 5, 3),
    ],
)
def test_a_count_that_is_not_certain_is_not_guessed(prompt, quote, value, current):
    assert amounts.asked(prompt, quote, value, current, None, "the replica count")[0] is None


@pytest.mark.parametrize(
    "prompt,quote,value,resource,current,total",
    [
        ("Increase the memory limit by 512Mi", "by 512Mi", "512Mi", "memory", 2 * GI, "2560Mi"),
        ("Increase the memory limit by 512Mi", "by 512Mi", "2560Mi", "memory", 2 * GI, "2560Mi"),
        ("Double the memory limit", "Double the memory limit", "4Gi", "memory", 2 * GI, "4Gi"),
        ("give it 1Gi more memory", "1Gi more memory", "1Gi", "memory", 2 * GI, "3Gi"),
        ("reduce the memory limit by half", "by half", "1Gi", "memory", 2 * GI, "1Gi"),
        ("add 1 CPU and 2Gi", "2Gi", "2Gi", "memory", 2 * GI, "4Gi"),
        ("increase the cpu by 500m", "by 500m", "500m", "cpu", 500, "1"),
        ("add a 512Mi memory limit", "512Mi", "512Mi", "memory", None, "512Mi"),
        ("set the cpu limit to two cores", "two cores", "2", "cpu", 500, "2"),
        ("set the memory limit to 2 gigabytes", "2 gigabytes", "2G", "memory", GI, "2G"),
        # "512 MB" is what Kubernetes calls 512M, never the larger 512Mi the model rounds it to.
        ("set the memory limit to 512 MB", "512 MB", "512Mi", "memory", GI, "512M"),
    ],
)
def test_cpu_and_memory_are_worked_out_from_the_requests_words(prompt, quote, value, resource, current, total):
    asked, problem = amounts.asked(prompt, quote, value, current, resource, f"the {resource} limit")
    assert problem is None and quantities.format_units(resource, asked.units) == total
    assert asked.note or not asked.relative


def test_an_amount_without_by_or_to_after_a_change_verb_is_asked_back():
    asked, problem = amounts.asked("raise the memory of checkout 3Gi", "3Gi", "3Gi", 2 * GI, "memory", "the memory limit")
    assert asked is None and "State the final value" in problem


@pytest.mark.parametrize("prompt,quote,value,total", [
    # "in" says down only where it belongs to "scale", not before the place, wherever that stands.
    ("scale up checkout in shop by 2", "by 2", 2, 5),
    ("scale checkout up in shop by 2", "by 2", 2, 5),
    ("scale out checkout in shop by 2", "by 2", 2, 5),
    ("scale the checkout deployment in shop out by 2", "by 2", 2, 5),
    ("scaling up checkout in the shop cluster by 2", "by 2", 2, 5),
    ("scale up in shop checkout by 2", "by 2", 2, 5),
    ("In shop, scale up checkout by 2", "by 2", 2, 5),
    ("scale up checkout in shop 2x", "2x", 2, 6),
    ("scale down checkout in shop by 1", "by 1", 1, 2),
    ("scale in checkout in shop by 1", "by 1", 1, 2),
    ("scale in the checkout deployment by 1", "by 1", 1, 2),
    ("scale checkout in by 1", "by 1", 1, 2),
    ("scale the checkout deployment in shop in by 1", "by 1", 1, 2),
    # What the request says of the workload is not what it asks for.
    ("scale up checkout, which is down, by 2", "by 2", 2, 5),
    ("scale down checkout, traffic went up, by 1", "by 1", 1, 2),
])
def test_a_place_or_a_state_is_not_a_direction(prompt, quote, value, total):
    got, why = amounts.asked(prompt, quote, value, 3, None, "the replica count")
    assert why is None and got.units == total


def test_an_amount_beside_a_place_only_is_asked_back():
    for prompt in ("scale checkout in shop by 2", "scale checkout in the shop namespace by 2"):
        got, why = amounts.asked(prompt, "by 2", 2, 3, None, "the replica count")
        assert got is None and "can be read as" in why


def test_a_long_request_is_read_without_failing():
    assert amounts.asked("9" * 5000 + " scale checkout to 4", "to 4", 4, 3, None, "the replica count")[0].units == 4
    assert policy.requested_storage("9" * 5000 + "Gi, expand it to 20Gi")[0]["value"] == "20Gi"


@pytest.mark.parametrize(
    "prompt,back",
    [
        ("roll back checkout 2 revisions", 2), ("roll checkout back by 2", 2), ("go back two versions", 2), ("undo the last 2 rollouts of checkout", 2),
        ("roll back checkout", None), ("roll back to revision 2", None), ("we made 3 releases today, roll back checkout", None),
        ("roll back the version 2 deploy", None),
    ],
)
def test_how_many_revisions_back(prompt, back):
    assert amounts.revisions_back(prompt) == back


@pytest.mark.asyncio
async def test_added_replicas_are_proposed_as_the_total_with_the_sum_shown(cluster):
    pa = (await _propose("Add 2 replicas to checkout in namespace shop", _change(action="scale", replicas=2, replicas_quote="Add 2 replicas")))["pending_action"]
    assert pa["before"] == {"replicas": 3} and pa["after"] == {"replicas": 5} and pa["replicas"] == 5
    assert pa["requested"] == {"replicas": "Add 2 replicas", "computed": "3 + 2 = 5"}
    assert any("3 + 2 = 5" in n for n in pa["notes"])
    absolute = (await _propose("scale checkout to 5", _change(action="scale", replicas=5, replicas_quote="to 5")))["pending_action"]
    assert absolute["requested"] is None and absolute["notes"] == []


@pytest.mark.asyncio
async def test_a_scale_up_in_a_place_is_never_a_scale_down(cluster):
    pa = (await _propose("scale up checkout in shop by 2", _change(action="scale", replicas=2, replicas_quote="by 2")))["pending_action"]
    assert pa["before"]["replicas"] == 3 and pa["replicas"] == 5


@pytest.mark.asyncio
async def test_memory_added_to_a_limit_is_proposed_as_the_total(cluster):
    pa = (await _propose("increase the memory limit of checkout by 512Mi", _limits(memory=("512Mi", "by 512Mi"))))["pending_action"]
    assert pa["resources"] == {"limits": {"memory": "2560Mi"}}
    assert pa["requested"] == {"limits.memory": "by 512Mi", "computed": "limits.memory: 2Gi + 512Mi = 2560Mi"}
    doubled = (await _propose("double the memory limit of checkout", _limits(memory=("4Gi", "double the memory limit"))))["pending_action"]
    assert doubled["resources"] == {"limits": {"memory": "4Gi"}} and any("2Gi x 2 = 4Gi" in n for n in doubled["notes"])


@pytest.mark.asyncio
async def test_autoscaler_bounds_raised_by_an_amount(cluster):
    cluster.objects["HorizontalPodAutoscaler"], cluster.objects["ScaledObject"] = [fx.hpa("web", "checkout", min_=2, max_=10)], []
    pa = (await _propose("raise the HPA max of checkout by 5", _change(action="set_autoscaler_bounds", max=5, max_quote="HPA max of checkout by 5")))["pending_action"]
    assert pa["max"] == 15 and "min" not in pa and pa["requested"]["computed"] == "max: 10 + 5 = 15"


def _revisions(cluster, current):
    _obj(cluster, "Deployment", "checkout")["metadata"]["annotations"]["deployment.kubernetes.io/revision"] = str(current)
    hashes = ["6b8d9f5c1", "6b8d9f5c2", "6b8d9f5c3", "6b8d9f5c4", fx.TEMPLATE_HASH]
    cluster.objects["ReplicaSet"] = [
        fx.replicaset("checkout", n, f"registry.example/checkout:1.{n}", h, replicas=3 if n == current else 0) for n, h in enumerate(hashes, 1)
    ]
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["image"] = f"registry.example/checkout:1.{current}"


@pytest.mark.parametrize(
    "prompt,fields,revision",
    [
        ("roll back checkout 2 revisions", {"revision": 2, "revision_quote": "2 revisions"}, 3),
        ("roll back checkout 2 revisions", {}, 3),
        ("roll back checkout to revision 2", {"revision": 2, "revision_quote": "revision 2"}, 2),
        ("roll back checkout to revision 2", {}, 2),
        ("roll checkout back to the previous version", {"revision": 3, "revision_quote": "the previous version"}, 4),
        ("roll back checkout to version 1.1", {}, 1),
    ],
)
@pytest.mark.asyncio
async def test_which_revision_a_rollback_goes_to_is_read_from_the_request(cluster, prompt, fields, revision):
    _revisions(cluster, 5)
    pa = (await _propose(prompt, _change(action="rollout_undo", **fields)))["pending_action"]
    assert pa["to_revision"] == revision


@pytest.mark.parametrize("prompt,reason", [("roll back checkout 7 revisions", "cannot go back 7"), ("roll back checkout to version 2.0", "runs version 2.0")])
@pytest.mark.asyncio
async def test_a_rollback_further_than_what_is_kept_is_refused(cluster, prompt, reason):
    _revisions(cluster, 5)
    assert reason in (await _propose(prompt, _change(action="rollout_undo")))["refusal"]["reason"]


# ---------------------------------------------------------------- wording gates

_NODE_NAME = "ip-10-1-2-3.us-west-2.compute.internal"
_ASKED = {
    "asks_restart": [
        "Go ahead with the restart of checkout in namespace shop.", "checkout needs to be restarted", "checkout needs restarting", "Can you try restarting checkout?",
        "I want checkout restarted", "please do the restart of checkout", "is checkout stuck? then restart it", "Pods are not ready: restart checkout",
        "reboot the checkout deployment", "restart the failed deployment checkout", "restart failed deployment checkout",
    ],
    "asks_delete_pod": [
        "please terminate pod checkout-1", "Delete checkout-7d9f5c6b8-x2k4q", "Pod checkout-1 is stuck. Please delete it.", "get rid of pod checkout-1",
        "Pod checkout-1 is stuck in CrashLoopBackOff on node-a and has been failing for over an hour, please delete it", "recreate pod checkout-1",
        f"the pod checkout-1 on {_NODE_NAME} hangs, remove it",
    ],
    "asks_rollout_undo": [
        "Roll the deployment checkout in namespace shop back to the previous version.", "roll checkout back", "checkout needs to be rolled back",
        "put checkout back on the previous version", "undo the last rollout of checkout", "go ahead with the rollback of checkout",
    ],
    "asks_set_image": [
        "upgrade checkout to v1.4.3", "Set the checkout deployment to registry.example/checkout:1.2", "deploy v1.4.3 to checkout",
        "Use image registry.example/checkout:1.4 for checkout", "the image of checkout should be changed to registry.example/checkout:1.4",
    ],
    "asks_rollout_pause": ["halt the rollout of checkout", "stop the rollout of checkout", "pause checkout"],
    "asks_rollout_resume": ["unfreeze checkout", "continue rolling out checkout"],
    "asks_suspend_cronjob": ["stop the nightly-backup cronjob", "turn off the report cronjob", "turn the report cronjob off", "put the report cronjob on hold"],
    "asks_resume_cronjob": ["turn the report cronjob back on", "re-enable cronjob report", "start the report cronjob again"],
    "asks_create_job_from_cronjob": ["start the report cronjob now", "Execute the report cronjob now", "run the report cronjob", "launch a manual run of cronjob report"],
    "asks_cordon": [
        f"Make node {_NODE_NAME} unschedulable", "disable scheduling on node-a", "stop new pods from being scheduled on node-a",
        "don't schedule new pods on node-a", "keep new pods off node-a",
    ],
    "asks_uncordon": ["enable scheduling on node-a", f"make node {_NODE_NAME} schedulable again", "put node-a back into service"],
    "asks_drain": ["move all pods off node-a", "evict the pods from node-a", "empty node node-a"],
    "asks_replicas": ["scale checkout up by 2 replicas", "add another replica", "double the replicas of checkout", "scale checkout down to zero"],
    "asks_disk_size_change": ["give pvc data-db-0 10Gi more", "add another 10Gi to pvc data-db-0", "double pvc data-db-0"],
}
# A negation is about the state it stands beside, not about the change after it.
_ASKED["asks_restart"] = [
    *_ASKED.get("asks_restart", []),
    "checkout is not ready restart it", "if not healthy restart checkout", "it's not up so restart checkout", "checkout can't start so restart it",
    "checkout is not responding restart it", "we are ready to restart checkout", "checkout is not healthy, I want to restart it", "checkout isn't up and we need to restart it",
    "don't forget to restart checkout", "please do not hesitate to restart checkout", "checkout never became ready; restart checkout", "Isn't it time to restart checkout? please do",
    "no pods are ready, so go ahead and restart checkout", "checkout can't connect to db restart it",
]
_NOT_ASKED = {
    "asks_restart": [
        "please don't restart checkout", "never restart checkout", "no need to restart checkout", "checkout is not ready, but do not restart it",
        "cannot restart checkout", "don't just restart it",
        "We are not ready to restart checkout yet. What would it affect?", "It is not ok to restart checkout right now, tell me what is wrong first",
        "we are not yet ready to restart checkout", "checkout isn't ready for a restart yet", "It's not a good idea to restart checkout now", "It would be unsafe to restart checkout",
        "we are not allowed to restart checkout", "nobody is ready to restart checkout", "we are not ready to go ahead with the restart of checkout", "it is too early to restart checkout",
        "we no longer need to restart checkout",
        "it's not safe to restart checkout", "it is not fine to restart checkout", "do not then restart checkout", "don't live restart checkout",
        "please do not up and restart checkout",
        "the restart of checkout failed", "after restarting it works", "should I restart checkout?", "what happens if I restart checkout?",
        "does checkout need to be restarted?", "checkout does not need to be restarted", "we had to restart it twice", "it was fixed by restarting it",
        "do not go ahead with the restart of checkout", "the container should be restarted by the kubelet", "someone triggered a restart", "the restart failed for deployment checkout",
        "did you do the restart?",
    ],
    "asks_delete_pod": [
        "ConfigMap app uses pod labels. Delete it.", "Pod checkout-1 is stuck. Do not delete it.", "should pod checkout-1 be deleted?", "delete configmap app-config",
        "pod checkout-1 was killed by the OOM killer", "the deletion of pod checkout-1 failed", "do not delete pod db-0",
    ],
    "asks_rollout_undo": [
        "roll out the fix and report back", "checkout was rolled back", "do not roll checkout back", "after the rollback, pods crash", "scale it back to 3",
        "roll the nodes and report back", "should we roll back checkout?",
    ],
    "asks_set_image": [
        "the pods use image registry.example/checkout:1.2", "after the upgrade, pods fail to pull x:1.3", "checkout was upgraded to 1.4.3",
        "we tried to upgrade to checkout:1.3", "which image does checkout use?", "set the memory limit to 3Gi",
    ],
    "asks_rollout_pause": ["the rollout stopped", "is the rollout paused?"],
    "asks_rollout_resume": ["did the rollout resume?"],
    "asks_suspend_cronjob": ["don't suspend cronjob report", "stop the running job of cronjob report", "cronjob report stopped running last week"],
    "asks_resume_cronjob": ["put the report cronjob on hold", "is the cronjob enabled?"],
    "asks_create_job_from_cronjob": ["its last run failed now", "run the report cronjob every hour", "run cronjob report at 3 daily", "when does the report cronjob run again?"],
    "asks_cordon": ["uncordon node-a", "why is node-a unschedulable?", "pods are not scheduled on node-a", "is scheduling disabled on node-a?"],
    "asks_uncordon": ["make node-a unschedulable", "is node-a schedulable?"],
    "asks_drain": ["why did the drain of node-a fail?", "how many pods are on node-a", "should we drain node-a?"],
    "asks_replicas": ["checkout has 3 replicas", "do not scale checkout to 5", "scale the memory to 3Gi", "was it scaled to 5 replicas?"],
    "asks_disk_size_change": ["which pvc uses more than 10Gi?", "does pvc data-db-0 need 10Gi more?", "pvc data-db-0 is 90% full"],
}


@pytest.mark.parametrize("gate,prompt", [(gate, p) for gate, prompts in _ASKED.items() for p in prompts])
def test_ordinary_wordings_ask_for_the_change(gate, prompt):
    assert getattr(policy, gate)(prompt)


@pytest.mark.parametrize("gate,prompt", [(gate, p) for gate, prompts in _NOT_ASKED.items() for p in prompts])
def test_reports_questions_and_negations_ask_for_nothing(gate, prompt):
    assert not getattr(policy, gate)(prompt)


@pytest.mark.parametrize("gate,prompt", [
    ("asks_rollout_pause", "set the image of deployment web to registry.k8s.io/pause:3.9"), ("asks_rollout_pause", "use image pause:3.9 for web"),
    ("asks_rollout_pause", "restart deployment pause-controller"), ("asks_rollout_pause", "unpause the rollout of checkout, then un-pause web"),
    ("asks_restart", "set the image of web to registry.example/restart:2"), ("asks_rollout_pause", "restart deployment my-team-pause"), ("asks_drain", "restart daemonset node-drain"),
    ("asks_set_image", "scale deployment update-tag to 3"), ("asks_suspend_cronjob", "run cronjob team/suspend now"),
])
def test_a_verb_inside_a_name_asks_for_nothing(gate, prompt):
    assert not getattr(policy, gate)(prompt)


@pytest.mark.parametrize("gate,prompt", [
    ("asks_rollout_pause", "pause the rollout of deployment pause-controller"), ("asks_replicas", "scale-up checkout to 5 replicas"),
    ("asks_restart", "restart registry.example/restart"), ("asks_restart", "Fix:restart checkout"), ("asks_rollout_resume", "un-pause checkout"),
])
def test_a_verb_beside_a_name_still_asks(gate, prompt):
    assert getattr(policy, gate)(prompt)


@pytest.mark.asyncio
async def test_an_image_named_like_a_change_is_one_change(cluster):
    image = "registry.k8s.io/pause:3.9"
    pa = await _approved(cluster, f"set the image of deployment checkout to {image}", _change(action="set_image", image=image))
    assert (pa["action"], pa["image"]) == ("set_image", image)


@pytest.mark.parametrize(
    "prompt,tag,stated",
    [
        ("upgrade checkout to v1.4.3", "v1.4.3", True), ("deploy v1.4.3 to checkout", "v1.4.3", True), ("move checkout to release 7", "7", True),
        ("scale checkout to 3 replicas", "3", False), ("set the cpu to 1.5 cores", "1.5", False), ("upgrade checkout to v1.4.3-rc1", "v1.4.3", False),
        ("checkout v1.4.3 is broken", "v1.4.3", False),
    ],
)
def test_a_version_an_upgrade_goes_to_is_a_tag(prompt, tag, stated):
    assert policy.states_tag(prompt, tag) is stated


# ---------------------------------------------------------------- routing


@pytest.mark.asyncio
async def test_a_second_change_in_one_request_is_not_dropped(cluster):
    ops = [
        {"verb": "patch", "kind": "Deployment", "namespace": "shop", "name": "checkout",
         "body": {"spec": {"replicas": 5, "template": {"spec": {"containers": [{"name": "app", "image": "registry.example/checkout:1.3"}]}}}}},
    ]
    prompt = "set the image of checkout to registry.example/checkout:1.3 and scale it to 5 replicas"
    llm = ScriptedLLM(_change(action="set_image", image="registry.example/checkout:1.3"), _operations(*ops))
    pa = (await propose_change.run(_ctx("propose_change", prompt, results=_resolved("checkout"), llm=llm)))["pending_action"]
    assert pa["action"] == "kube_operations" and "5" in json.dumps(pa["operations_display"])


@pytest.mark.parametrize(
    "prompt,change,action",
    [
        # What the change brings with it, and what the request only tells, is no second change.
        ("set the image of checkout to registry.example/checkout:1.3 and restart it", {"action": "set_image", "image": "registry.example/checkout:1.3"}, "set_image"),
        ("checkout has 3 replicas and was restarted twice; scale it to 5", {"action": "scale", "replicas": 5, "replicas_quote": "to 5"}, "scale"),
    ],
)
@pytest.mark.asyncio
async def test_one_change_stays_a_typed_one(cluster, prompt, change, action):
    assert (await _propose(prompt, _change(**change)))["pending_action"]["action"] == action


@pytest.mark.asyncio
async def test_a_change_with_a_generic_equivalent_goes_there_when_its_gate_fails(cluster):
    op = {"verb": "patch", "kind": "Deployment", "namespace": "shop", "name": "checkout", "body": {"metadata": {"labels": {"team": "payments"}}}}
    # set_env's own words are not in the request: the model named the wrong action for a label.
    llm = ScriptedLLM(_change(action="set_env"), _operations(op))
    prompt = "Give deployment checkout in namespace shop the marker team=payments"
    result = await propose_change.run(_ctx("propose_change", prompt, results=_resolved("checkout"), llm=llm))
    assert result["pending_action"]["action"] == "kube_operations", result


@pytest.mark.asyncio
async def test_a_typed_action_that_cannot_hold_the_request_hands_it_to_the_generic_path(cluster, monkeypatch):
    async def not_covered(self, ctx, target, params):
        raise planned.NotCovered("a field this action does not have")

    prompt = "Add the team=payments label to deployment checkout in namespace shop"
    monkeypatch.setattr(type(actions.REGISTRY["label"]), "plan_request", not_covered)
    op = {"verb": "patch", "kind": "Deployment", "namespace": "shop", "name": "checkout", "body": {"metadata": {"labels": {"team": "payments"}}}}
    llm = ScriptedLLM(_change(action="label"), _operations(op))
    result = await propose_change.run(_ctx("propose_change", prompt, results=_resolved("checkout"), llm=llm))
    assert result["pending_action"]["action"] == "kube_operations", result


@pytest.mark.asyncio
async def test_an_in_place_change_of_a_statefulset_pod_never_becomes_a_template_change(cluster):
    prompt = "resize pod db-0 in place without a restart: memory limit 2Gi"
    change = _change(action="set_resources", container="db", resources={"limits": {"memory": {"value": "2Gi", "quote": "memory limit 2Gi"}}})
    resources = {"containers": [{"name": "db", "resources": {"limits": {"memory": "2Gi"}}}]}
    template = {"verb": "patch", "kind": "StatefulSet", "namespace": "shop", "name": "db", "body": {"spec": {"template": {"spec": resources}}}}
    result = await propose_change.run(_ctx("propose_change", prompt, results=_STS, llm=ScriptedLLM(change, _operations(template))))
    assert "pod template, which replaces its pods" in result["refusal"]["reason"], result


# ---------------------------------------------------------------- scale and its autoscaler


@pytest.mark.parametrize("live,asked,tier", [(3, 0, "critical"), (0, 3, None)])
@pytest.mark.asyncio
async def test_an_hpa_is_off_at_zero_so_scaling_to_or_from_it_is_proposed(cluster, live, asked, tier):
    cluster.objects["HorizontalPodAutoscaler"], cluster.objects["ScaledObject"] = [fx.hpa("web", "checkout")], []
    _obj(cluster, "Deployment", "checkout")["spec"]["replicas"] = live
    pa = (await _propose(f"scale checkout to {asked}", _change(action="scale", replicas=asked, replicas_quote=f"to {asked}")))["pending_action"]
    assert pa["after"] == {"replicas": asked} and any("HorizontalPodAutoscaler web" in n for n in pa["notes"])
    assert tier is None or pa["risk_tier"] == tier
    assert ("autoscaler" in pa) is (asked > 0)


@pytest.mark.parametrize("kind,live,asked", [("HorizontalPodAutoscaler", 3, 5), ("ScaledObject", 3, 0), ("HPA from 0", 3, 0)])
@pytest.mark.asyncio
async def test_a_count_an_autoscaler_would_overwrite_is_still_refused(cluster, kind, live, asked):
    cluster.objects["HorizontalPodAutoscaler"] = [] if kind == "ScaledObject" else [fx.hpa("web", "checkout", min_=0 if kind == "HPA from 0" else 2)]
    cluster.objects["ScaledObject"] = [fx.scaledobject("web", "checkout")] if kind == "ScaledObject" else []
    _obj(cluster, "Deployment", "checkout")["spec"]["replicas"] = live
    result = await _propose(f"scale checkout to {asked}", _change(action="scale", replicas=asked, replicas_quote=f"to {asked}"))
    assert "overwritten by the autoscaler" in result["refusal"]["reason"]


def test_a_count_the_hpa_moves_after_a_scale_up_from_zero_is_not_a_revert():
    target = {"kind": "replicas", "replicas": 3, "autoscaler": {"min": 2, "max": 6}}
    assert rollout.moved_away({"replicas": 5}, target) is None
    assert rollout.moved_away({"replicas": 0}, target) and rollout.moved_away({"replicas": 9}, target)
    assert rollout.moved_away({"replicas": 5}, {"kind": "replicas", "replicas": 3})


@pytest.mark.asyncio
async def test_a_scale_up_from_zero_under_an_hpa_is_applied_with_its_bounds(cluster):
    cluster.objects["HorizontalPodAutoscaler"], cluster.objects["ScaledObject"] = [fx.hpa("web", "checkout")], []
    dep = _obj(cluster, "Deployment", "checkout")
    dep["spec"]["replicas"] = 0
    pa = await _approved(cluster, "scale checkout to 3", _change(action="scale", replicas=3, replicas_quote="to 3"))
    cluster.auto_rollout = True
    result = await _apply(pa)
    assert dep["spec"]["replicas"] == 3 and result["verification"]["status"] == "succeeded", result


@pytest.mark.asyncio
async def test_scaling_a_statefulset_to_zero_is_critical(cluster):
    pa = (await _propose("scale statefulset db to 0", _change(action="scale", replicas=0, replicas_quote="to 0"), _STS))["pending_action"]
    assert pa["risk_tier"] == "critical" and "stops every pod of this StatefulSet" in _messages(pa)
    lower = (await _propose("scale statefulset db to 1", _change(action="scale", replicas=1, replicas_quote="to 1"), _STS))["pending_action"]
    assert lower["risk_tier"] == "high"


# ---------------------------------------------------------------- what a rollout replaces


def _partition(cluster, partition, replicas=3):
    sts = _obj(cluster, "StatefulSet", "db")
    sts["spec"].update(replicas=replicas, updateStrategy={"type": "RollingUpdate", "rollingUpdate": {"partition": partition}})
    sts["status"].update(replicas=replicas, readyReplicas=replicas)


@pytest.mark.parametrize(
    "prompt,change",
    [
        ("restart statefulset db", {"action": "rollout_restart"}),
        ("set the image of statefulset db to registry.example/db:17", {"action": "set_image", "image": "registry.example/db:17"}),
    ],
)
@pytest.mark.asyncio
async def test_an_update_partition_decides_how_many_pods_a_change_replaces(cluster, prompt, change):
    _partition(cluster, 1)
    pa = (await _propose(prompt, _change(**change), _STS))["pending_action"]
    assert "2 of the 3 pods of this StatefulSet" in _messages(pa) and "every pod of this" not in _messages(pa)
    _partition(cluster, 3)
    refused = (await _propose(prompt, _change(**change), _STS))["refusal"]["reason"]
    assert "update partition of 3" in refused and "replace no pod" in refused


def _broken_pod(cluster):
    _obj(cluster, "StatefulSet", "db")["status"].update(readyReplicas=1, availableReplicas=1)
    pod = _obj(cluster, "Pod", "db-1")
    pod["metadata"]["creationTimestamp"] = fx.iso(60)
    pod["status"].update(phase="Pending", containerStatuses=[{"name": "app", "ready": False, "restartCount": 0, "state": {"waiting": {"reason": "ImagePullBackOff"}}}])


@pytest.mark.asyncio
async def test_a_pod_that_holds_an_ordered_rollout_is_named(cluster):
    prompt, change = "set the image of statefulset db to registry.example/db:17", _change(action="set_image", image="registry.example/db:17")
    assert "delete them" not in _messages((await _propose(prompt, change, _STS))["pending_action"])
    _broken_pod(cluster)
    pa = (await _propose(prompt, change, _STS))["pending_action"]
    [risk] = [r for r in pa["risks"] if "db-1" in r["message"]]
    assert risk["level"] == "high" and "OrderedReady" in risk["message"] and "delete them" in risk["message"]
    _obj(cluster, "StatefulSet", "db")["spec"]["podManagementPolicy"] = "Parallel"
    assert "db-1" not in _messages((await _propose(prompt, change, _STS))["pending_action"])


@pytest.mark.asyncio
async def test_a_rollout_held_by_an_old_pod_says_which_one_to_delete(cluster):
    _broken_pod(cluster)
    sts = _obj(cluster, "StatefulSet", "db")
    sts["status"].update(updateRevision="rev-2", updatedReplicas=0)
    now = datetime.now(timezone.utc).isoformat()
    result = await rollout.wait_workload_rollout("StatefulSet", "shop", "db", now, 0)
    assert result["status"] == "in_progress" and result["held_by"] == ["db-1"] and "delete them" in result["note"]
    sts["spec"]["podManagementPolicy"] = "Parallel"
    assert "held_by" not in await rollout.wait_workload_rollout("StatefulSet", "shop", "db", now, 0)


# ---------------------------------------------------------------- verification


def _init_failure(restarts=6, state=None):
    return {
        "name": "checkout-1", "created_at": datetime.now(timezone.utc).isoformat(), "phase": "Pending", "conditions": [],
        "init_containers": [{"name": "migrate", "restart_count": restarts, "state": state or {"state": "waiting", "reason": "CrashLoopBackOff"},
                             "last_state": {"state": "terminated", "reason": "Error", "exit_code": 1}}],
        "containers": [{"name": "app", "ready": False, "restart_count": 0, "state": {"state": "waiting", "reason": "PodInitializing"}}],
    }


def test_a_new_pod_whose_init_container_crashes_fails_the_rollout():
    dep = {"replicas": 1, "generation": 2, "observed_generation": 2, "status": {}, "conditions": []}
    verdict = rollout.assess(dep, {"kind": "restart"}, [_init_failure()], [], {}, datetime.now(timezone.utc) - timedelta(minutes=5))
    assert verdict["status"] == "new_pods_failing" and verdict["failing"][0]["container"] == "migrate"
    running = {"state": "running"}
    assert rollout._restarted_since({("checkout-1", "migrate"): 0}, [_init_failure(1, running)])
    assert not rollout._restarted_since(rollout._restart_counts([_init_failure(1, running)]), [_init_failure(1, running)])


def _settled(replicas, reason, **extra):
    return {
        "replicas": replicas, "generation": 2, "observed_generation": 2, "conditions": [{"type": "Progressing", "reason": reason}],
        "status": {"updated": replicas, "ready": replicas, "available": replicas}, **extra,
    }


def test_a_paused_deployment_that_reached_its_count_is_scaled():
    target = {"kind": "replicas", "replicas": 5}
    paused = _settled(5, "DeploymentPaused", paused=True)
    paused["status"]["updated"] = 2  # the rollout it was paused in
    assert rollout.assess(paused, target, [], [], {}, None)["status"] == "succeeded"
    assert rollout.assess({**paused, "status": {"ready": 4, "available": 4}}, target, [], [], {}, None)["status"] == "in_progress"
    # A template change on a paused Deployment is not done.
    assert rollout.assess(paused, {"kind": "restart"}, [], [], {}, None)["status"] == "in_progress"


def test_resources_at_zero_replicas_need_no_pod_as_proof():
    target = {"kind": "resources", "container": "app", "resources": {"limits": {"memory": "2Gi"}}}
    assert rollout.assess(_settled(0, "NewReplicaSetAvailable"), target, [], [], {}, None)["status"] == "succeeded"
    assert rollout.assess(_settled(1, "NewReplicaSetAvailable"), target, [], [], {}, None)["status"] == "in_progress"


# ---------------------------------------------------------------- capacity and disruption budgets


def test_a_request_left_out_counts_as_its_limit():
    assert capacity.effective_requests({"limits": {"cpu": "2", "memory": "4Gi"}, "requests": {"cpu": "1"}}) == {"cpu": "1", "memory": "4Gi"}
    assert capacity.effective_requests({}) == {}
    template = {"containers": [{"name": "app", "resources": {"limits": {"cpu": "2"}}}]}
    assert propose_change._per_pod_requests(template) == {"cpu": 2000, "memory": 0}


@pytest.mark.parametrize("resources", [{"requests": {"cpu": "2", "memory": "4Gi"}, "limits": {"cpu": "2", "memory": "4Gi"}}, {"limits": {"cpu": "2", "memory": "4Gi"}}])
@pytest.mark.asyncio
async def test_the_capacity_outlook_counts_containers_that_state_only_limits(cluster, resources):
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["resources"] = resources
    pa = (await _propose("scale checkout to 20 replicas", _change(action="scale", replicas=20, replicas_quote="to 20 replicas")))["pending_action"]
    assert pa["capacity_outlook"]["unplaced"] > 0


@pytest.mark.asyncio
async def test_raising_only_the_limit_of_such_a_container_has_a_capacity_outlook(cluster):
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["resources"] = {"limits": {"memory": "1Gi"}}
    pa = (await _propose("set the memory limit of checkout to 2Gi", _limits(memory=("2Gi", "memory limit of checkout to 2Gi"))))["pending_action"]
    assert pa["capacity_outlook"] is not None
    # With a request of its own, a higher limit reserves nothing more.
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]["containers"][0]["resources"] = {"requests": {"memory": "1Gi"}, "limits": {"memory": "1Gi"}}
    pa = (await _propose("set the memory limit of checkout to 2Gi", _limits(memory=("2Gi", "memory limit of checkout to 2Gi"))))["pending_action"]
    assert pa["capacity_outlook"] is None


@pytest.mark.parametrize(
    "strategy,replicas,pods",
    [
        ({"type": "RollingUpdate", "max_surge": "25%"}, 3, 1), ({"type": "RollingUpdate", "max_surge": 2}, 3, 2),
        ({"type": "Recreate"}, 3, 3), ({"type": "Recreate"}, 0, 0), ({"type": "RollingUpdate", "max_surge": "25%"}, 0, 0),
    ],
)
def test_how_many_pods_a_rollout_needs_room_for(strategy, replicas, pods):
    assert surge_pods({"kind": "Deployment", "replicas": replicas, "strategy": strategy}) == pods


@pytest.mark.parametrize(
    "selector,covered",
    [
        ({"matchLabels": {"app": "web"}}, True),
        ({"matchExpressions": [{"key": "app", "operator": "In", "values": ["web"]}]}, True),
        ({}, True),
        ({"matchLabels": {"app": "db"}}, False),
        ({"matchLabels": {"app": "web"}, "matchExpressions": [{"key": "tier", "operator": "Exists"}]}, False),
        (None, False),
    ],
)
def test_a_budget_is_named_when_its_whole_selector_covers_the_pods(selector, covered):
    budget = {"name": "b", "selector": (selector or {}).get("matchLabels") or {}, "label_selector": selector, "min_available": 1}
    assert bool(propose_change._pdb_risks([budget], {"app": "web"}, "x")) is covered


def test_a_new_pod_takes_its_native_sidecars_requests_too():
    spec = {
        "containers": [{"name": "app", "resources": {"requests": {"cpu": "1", "memory": "1Gi"}}}],
        "initContainers": [
            {"name": "proxy", "restartPolicy": "Always", "resources": {"requests": {"cpu": "500m", "memory": "512Mi"}}},
            {"name": "migrate", "resources": {"requests": {"cpu": "4", "memory": "4Gi"}}},  # done before the app starts
        ],
    }
    template = views.pod_template_view({"spec": spec})
    assert propose_change._per_pod_requests(template) == {"cpu": 1500, "memory": 1536 * 2**20}
    node = {"name": "n", "allocatable": {"cpu": "4", "memory": "8Gi"}, "labels": {}, "taints": [], "ready": True}
    cap = capacity.resource_cap([node], [], template, 0.0, container="app", wanted={"cpu": 1000})
    assert cap["cpu"]["other_containers_requests"] == "500m"


# ---------------------------------------------------------------- several changes, and the container a change is of


@pytest.mark.parametrize("action,prompt,change,left", [
    ("set_env", "set env LOG_LEVEL=debug on checkout and scale it to 5 replicas", {"env": [{"name": "LOG_LEVEL", "value": "debug"}]}, ["replicas"]),
    ("label", "label deployment checkout team=a and restart it", {"labels": [{"key": "team", "value": "a"}]}, ["restart"]),
    ("expose", "expose checkout on port 80 and scale it to 5 replicas", {}, ["replicas"]),
    ("set_service_account", "set the service account of checkout to robot and scale it to 5 replicas", {}, ["replicas"]),
    # What the change brings with it, and what is only its data, is no second change.
    ("set_env", "set env LOG_LEVEL=debug on checkout and restart it", {"env": [{"name": "LOG_LEVEL", "value": "debug"}]}, []),
    ("set_env", "set env REPLICAS=3 on checkout", {"env": [{"name": "REPLICAS", "value": "3"}]}, []),
    ("set_env", "set env REPLICAS to 3 on checkout and scale it to 3 replicas", {"env": [{"name": "REPLICAS", "value": "3"}]}, ["replicas"]),
    ("label", "add the label restart=true to checkout", {"labels": [{"key": "restart", "value": "true"}]}, []),
    ("annotate", 'annotate deployment checkout kubernetes.io/change-cause="set image to 1.4"',
     {"annotations": [{"key": "kubernetes.io/change-cause", "value": "set image to 1.4"}]}, []),
    ("autoscale", "autoscale checkout between 2 and 5 replicas at 70% cpu", {}, []),
])
def test_what_an_action_leaves_out_of_a_request(action, prompt, change, left):
    assert propose_change._left_out(action, prompt, change) == left


@pytest.mark.parametrize("prompt,change", [
    ("set env LOG_LEVEL=debug on checkout and scale it to 5 replicas", {"action": "set_env", "env": [{"name": "LOG_LEVEL", "value": "debug"}]}),
    ("label deployment checkout team=a and scale it to 5 replicas", {"action": "label", "labels": [{"key": "team", "value": "a"}]}),
])
@pytest.mark.asyncio
async def test_a_scale_beside_a_change_that_states_its_values_is_not_dropped(cluster, prompt, change):
    op = {"verb": "patch", "kind": "Deployment", "namespace": "shop", "name": "checkout", "body": {"spec": {"replicas": 5}, "metadata": {"labels": {"team": "a"}}}}
    llm = ScriptedLLM(_change(**change), _operations(op))
    result = await propose_change.run(_ctx("propose_change", prompt, results=_resolved("checkout"), llm=llm))
    assert len(llm.prompts) == 2 and "OPERATIONS_JSON" in llm.prompts[1]
    assert "pending_action" not in result or result["pending_action"]["action"] == "kube_operations"


def _containers(cluster, *names, init=()):
    spec = _obj(cluster, "Deployment", "checkout")["spec"]["template"]["spec"]
    first = spec["containers"][0]
    spec["containers"] = [{**first, "name": name} for name in names]
    if init:
        spec["initContainers"] = [{"name": name, "image": "registry.example/tool:1", "resources": {"limits": {"memory": "128Mi"}}} for name in init]


@pytest.mark.parametrize("change,words", [
    ({"action": "set_resources", "resources": {"limits": {"memory": {"value": "3Gi", "quote": "memory limit to 3Gi"}}}}, "set the memory limit to 3Gi on {}checkout"),
    ({"action": "set_startup_probe", "startup_seconds": 1200, "startup_seconds_quote": "20 minutes", "startup_time": {"value": "20m", "quote": "20 minutes"}},
     "give {}checkout 20 minutes to start, add a startup probe"),
])
@pytest.mark.asyncio
async def test_one_of_several_containers_is_the_one_the_request_names(cluster, change, words):
    _containers(cluster, "app", "proxy")
    asked = _change(**change, container="proxy")
    refused = (await _propose(words.format(""), asked))["refusal"]
    assert refused["containers"] == ["app", "proxy"] and "name one of: app, proxy" in refused["reason"]
    named = await _propose(words.format("container proxy of "), asked)
    assert "name one of" not in (named.get("refusal") or {}).get("reason", "")


def _default_container(cluster, name):
    _obj(cluster, "Deployment", "checkout")["spec"]["template"]["metadata"]["annotations"] = {"kubectl.kubernetes.io/default-container": name}


_MEMORY = {"action": "set_resources", "resources": {"limits": {"memory": {"value": "3Gi", "quote": "to 3Gi"}}}}


@pytest.mark.parametrize("names,default,said,chosen,container", [
    # The annotation, whatever word the model reported; a container of that very name comes first.
    (("server", "proxy"), "server", "main container", "server", "server"), (("server", "proxy"), "server", "primary container", None, "server"),
    (("server", "proxy"), "server", "app container", "app", "server"), (("main", "server"), "server", "main container", "main", "main"),
    (("app", "server"), "server", "app container", "app", "app"),
    # No annotation: the only one called so.
    (("app", "proxy"), None, "main container", "app", "app"),
    # Not clear, or not what the model chose.
    (("server", "proxy"), None, "main container", "server", None), (("app", "main", "proxy"), None, "primary container", "app", None),
    (("server", "proxy"), "gone", "main container", "server", None), (("server", "proxy"), "server", "main container", "proxy", None),
])
@pytest.mark.asyncio
async def test_the_main_container_is_the_one_the_workload_says(cluster, names, default, said, chosen, container):
    _containers(cluster, *names)
    if default:
        _default_container(cluster, default)
    result = await _propose(f"set the memory limit of checkout's {said} to 3Gi", _change(**_MEMORY, container=chosen))
    if container:
        assert result["pending_action"]["container"] == container
    else:
        assert "Which container to change is not clear" in result["refusal"]["reason"]


@pytest.mark.asyncio
async def test_a_main_container_left_alone_is_not_the_one_changed(cluster):
    _containers(cluster, "server", "proxy")
    _default_container(cluster, "server")
    result = await _propose("set the memory limit of checkout to 3Gi but leave the main container as it is", _change(**_MEMORY))
    assert "Which container to change is not clear" in result["refusal"]["reason"]


@pytest.mark.parametrize("change,prompt", [
    ({"action": "set_image", "tag": "1.5"}, "set the image of checkout's main container to tag 1.5"),
    ({"action": "set_env", "env": [{"name": "LOG_LEVEL", "value": "debug"}]}, "set env LOG_LEVEL=debug on the main container of deployment checkout"),
    ({"action": "set_startup_probe", "startup_time_quote": "20 minutes to start"}, "give checkout's main container 20 minutes to start, add a startup probe"),
])
@pytest.mark.parametrize("chosen", ["server", "main", None])
@pytest.mark.asyncio
async def test_the_main_container_is_read_alike_for_every_change_of_one_container(cluster, change, prompt, chosen):
    _containers(cluster, "server", "proxy")
    _default_container(cluster, "server")
    pa = (await _propose(prompt, _change(**change, container=chosen)))["pending_action"]
    assert "server" in json.dumps(pa["after"]) + str(pa.get("container")) and "proxy" not in json.dumps(pa["after"])


@pytest.mark.parametrize("prompt,container", [
    ("set the memory limit of init container migrate in deployment checkout to 256Mi", "migrate"),
    ("set the memory limit of the migrate container in deployment checkout to 256Mi", None),
    ("set the memory limit of the init container of deployment checkout to 256Mi", None),
])
@pytest.mark.asyncio
async def test_an_init_containers_change_is_written_out(cluster, prompt, container):
    _containers(cluster, "app", init=("migrate",))
    body = {"spec": {"template": {"spec": {"initContainers": [{"name": "migrate", "resources": {"limits": {"memory": "256Mi"}}}]}}}}
    op = {"verb": "patch", "kind": "Deployment", "namespace": "shop", "name": "checkout", "patch_type": "strategic", "body": body}
    change = _change(action="set_resources", container=container, resources={"limits": {"memory": {"value": "256Mi", "quote": "256Mi"}}})
    llm = ScriptedLLM(change, _operations(op))
    pa = (await propose_change.run(_ctx("propose_change", prompt, results=_resolved("checkout"), llm=llm)))["pending_action"]
    assert pa["action"] == "kube_operations" and "initContainers" in json.dumps(pa["dry_run"])


@pytest.mark.parametrize("prompt", [
    "set the memory limit of container app in deployment checkout to 3Gi",
    "the init container of checkout is fine; set the memory limit of checkout to 3Gi",
])
@pytest.mark.asyncio
async def test_a_regular_container_beside_an_init_container_stays_a_typed_change(cluster, prompt):
    _containers(cluster, "app", init=("migrate",))
    change = _change(action="set_resources", container="app" if "container app" in prompt else None, resources={"limits": {"memory": {"value": "3Gi", "quote": "to 3Gi"}}})
    pa = (await _propose(prompt, change))["pending_action"]
    assert (pa["action"], pa["container"]) == ("set_resources", "app")


@pytest.mark.parametrize("prompt,chosen,container", [
    # Left alone: never the one, and with one other that one is meant.
    ("Set the memory limit to 3Gi on checkout, not on the proxy container", "proxy", "app"), ("Set the memory limit to 3Gi on checkout, not on the proxy container", None, "app"),
    ("Set the memory limit of checkout to 3Gi but leave the proxy as it is", "proxy", "app"), ("Set the memory limit of checkout to 3Gi, except for proxy", None, "app"),
    ("Set the memory limit of checkout to 3Gi. The proxy must not be changed.", "proxy", "app"), ("Set the memory limit to 3Gi for proxy in checkout, not for app", "app", "proxy"),
    # Asked for, whatever else stands beside its name.
    ("Set the memory limit to 3Gi for the proxy container of checkout, not for app", "proxy", "proxy"), ("When proxy in checkout runs out of memory it can't start, set its memory limit to 3Gi", "proxy", "proxy"),
    # Said to be fine, or not said at all: not clear.
    ("Set the memory limit of checkout to 3Gi. Its proxy container is healthy.", "proxy", None), ("Set the memory limit of checkout to 3Gi", "proxy", None),
    ("Set the memory limit of checkout to 3Gi, not on app and not on proxy", "proxy", None),
])
@pytest.mark.asyncio
async def test_a_container_the_request_leaves_alone_is_not_the_one_changed(cluster, prompt, chosen, container):
    _containers(cluster, "app", "proxy")
    result = await _propose(prompt, _change(**_MEMORY, container=chosen))
    if container:
        assert result["pending_action"]["container"] == container
    else:
        assert "Which container to change is not clear" in result["refusal"]["reason"]


@pytest.mark.parametrize("change,prompt", [
    ({"action": "set_image", "tag": "1.5"}, "set the image of checkout to tag 1.5, not on the proxy container"),
    ({"action": "set_env", "env": [{"name": "LOG_LEVEL", "value": "debug"}]}, "set env LOG_LEVEL=debug on deployment checkout, not on the proxy container"),
])
@pytest.mark.parametrize("chosen", ["proxy", None])
@pytest.mark.asyncio
async def test_a_container_left_alone_is_read_alike_for_every_change(cluster, change, prompt, chosen):
    _containers(cluster, "app", "proxy")
    after = json.dumps((await _propose(prompt, _change(**change, container=chosen)))["pending_action"]["after"])
    assert "app" in after and "proxy" not in after
