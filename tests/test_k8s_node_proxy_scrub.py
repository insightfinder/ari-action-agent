"""A request through a Node's proxy to a kubelet path that serves one pod's output (its log, a command run in it) is
scrubbed of that pod's Secret values like an exec into the pod, and not sent when they cannot all be read; the kubelet's
listing of every pod on the node is scrubbed of every one of those pods' Secret values, likewise."""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from common.capabilities_base import StepRefused  # noqa: E402
import test_k8s_operations as _operations  # noqa: E402
from test_k8s_operations import SECRET_VALUE, _apply, _pod_with_secrets, _proposed, _secret  # noqa: E402

pytestmark = pytest.mark.asyncio
# The generic operations' fixture: a fake cluster with the agent's sealing key and identity set.
cluster = _operations.cluster


def _with_secrets(cluster):
    cluster.objects["Pod"].append(_pod_with_secrets())
    cluster.objects["Secret"] += [_secret("env-secret", {"A": "envfromVALUE1"}), _secret("tls-secret", {"k": "keyMATERIAL22"}),
                                  _secret("proj-secret", {"p": "projVALUE333"})]


@pytest.mark.parametrize("path", ["/containerLogs/shop/vault-0/app", "/logs/pods/shop_vault-0_0d1e2f/app/0.log"])
async def test_a_pods_log_through_the_nodes_proxy_is_scrubbed_of_its_secrets(cluster, path):
    _with_secrets(cluster)
    pa = await _proposed("read the log through the kubelet", {"verb": "proxy", "kind": "Node", "name": "node-a", "path": path})
    cluster.proxy_body = "\n".join([SECRET_VALUE, "envfromVALUE1", "keyMATERIAL22", "projVALUE333"])
    done = (await _apply(pa))["action_result"]
    text = json.dumps(done)
    assert done["status"] == "succeeded" and cluster.proxies
    for value in (SECRET_VALUE, "envfromVALUE1", "keyMATERIAL22", "projVALUE333"):
        assert value not in text, value


async def test_nothing_is_sent_through_the_nodes_proxy_when_the_pods_secrets_cannot_be_read(cluster):
    _with_secrets(cluster)
    pa = await _proposed("run a command through the kubelet", {"verb": "proxy", "kind": "Node", "name": "node-a", "method": "POST",
                                                                "path": "/run/shop/vault-0/app", "query": {"cmd": "env"}})
    cluster.unreadable_secrets = {"tls-secret"}
    with pytest.raises(StepRefused, match="could not all be read.*nothing was sent to the pod"):
        await _apply(pa)
    assert cluster.proxies == []


async def test_the_kubelets_listing_of_every_pod_is_scrubbed_of_all_their_secrets(cluster):
    _with_secrets(cluster)
    cluster.objects["Pod"][-1]["spec"]["nodeName"] = "node-a"
    pa = await _proposed("list pods via kubelet", {"verb": "proxy", "kind": "Node", "name": "node-a", "path": "/pods"})
    cluster.proxy_body = json.dumps({"kind": "PodList", "items": [{"status": {"message": f"{SECRET_VALUE} envfromVALUE1 projVALUE333"}}]})
    done = (await _apply(pa))["action_result"]
    assert done["status"] == "succeeded" and cluster.proxies
    for value in (SECRET_VALUE, "envfromVALUE1", "projVALUE333"):
        assert value not in json.dumps(done), value
    cluster.proxies.clear()
    pa = await _proposed("list pods via kubelet", {"verb": "proxy", "kind": "Node", "name": "node-a", "path": "/pods"})
    cluster.unreadable_secrets = {"tls-secret"}
    with pytest.raises(StepRefused, match="pods on this node could not all be read.*nothing was sent to the node"):
        await _apply(pa)
    assert cluster.proxies == []
